"""Give test runs maker folders and recover free folders before the next run."""
from __future__ import annotations

import atexit
from collections.abc import Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
import contextvars
import os
from pathlib import Path
import sys
import tempfile
from types import TracebackType
from typing import NewType

from scripts.lib import build_folders, git_files
from scripts.lib.session_folder import FORMER_ROOT_ENV as SESSION_FORMER_ROOT_ENV
from scripts.lib.session_folder import ROOT_ENV as SESSION_ROOT_ENV
from scripts.lib.showrunner_state import STATE_ROOT_ENV


RUN_FOLDER_ENV = build_folders.TEST_RUN_FOLDER_ENV
BUILDLOG_ENV = "BUILDLOG_DIR"
# A copies.py run command gets the descriptors of its copy hold in this variable.
COPY_COMMAND_LEASE_ENV = "COPIES_COMMAND_LEASE_FDS"


class SelectParentFromCheckout:
    """Select the parent when the test starts."""


SELECT_PARENT_FROM_CHECKOUT = SelectParentFromCheckout()
# Create this value after the caller prepares its parent.
PreparedTestRunsParent = NewType("PreparedTestRunsParent", Path)
# A multiprocessing child clears its exit callbacks. This reference keeps the run folder and its environment there.
run_lifetimes: list[AbstractContextManager[Path]] = []
_prepared_parent: PreparedTestRunsParent | SelectParentFromCheckout = SELECT_PARENT_FROM_CHECKOUT


def prepare_test_runs_parent(checkout: Path, *, inside_copy: bool = True) -> PreparedTestRunsParent:
    """Prepare the selected checkout's parent for private test folders.

    A caller that cannot see if a copy run holds its copy sets `inside_copy` to False.
    """
    outside = _copy_command_holds(checkout) or (
        not inside_copy and isinstance(build_folders.parse_form(checkout), build_folders.BuildCopy))
    placement = build_folders.TestRunPlacement.GATE if outside else build_folders.TestRunPlacement.DIRECT
    parent = build_folders.test_runs_parent(checkout, placement=placement)
    build_folders.make_test_runs_parent(parent)
    with build_folders.test_run_publications(parent, build_folders.active_test_run_folder()):
        build_folders.sweep_temporary_build_folders(parent, wait=False)
    return PreparedTestRunsParent(parent)


def _copy_command_holds(checkout: Path) -> bool:
    """Tell if this process runs under the copy run that holds this checkout.

    The copy run holds the copy name, so a test folder inside the copy cannot get its own hold.
    Such a test uses the build disk outside the copy, as a gate does.
    """
    try:
        lease = os.stat(checkout.parent / f"{checkout.name}.lock", follow_symlinks=False)
        descriptors = [int(value) for value in os.environ.get(COPY_COMMAND_LEASE_ENV, "").split(",") if value]
    except (OSError, ValueError):
        return False
    for descriptor in descriptors:
        try:
            if os.path.samestat(os.fstat(descriptor), lease):
                return True
        except OSError:
            continue
    return False


def use_test_runs_parent(parent: PreparedTestRunsParent) -> None:
    """Use the timed runner's prepared parent at the unittest boundary."""
    global _prepared_parent
    _prepared_parent = parent


def private_roots(folder: Path) -> dict[str, str]:
    """Set the run folder and isolate test state below it.

    The run marker stays in the environment after a gate module consumes its lease.
    Tests create the state folders when they need them.
    """
    return {
        "TMPDIR": str(folder),
        RUN_FOLDER_ENV: str(folder.resolve()),
        build_folders.TEST_LIVE_BUILD_ROOT_ENV: str(build_folders.live_build_root()),
        SESSION_ROOT_ENV: str(folder / "session"),
        SESSION_FORMER_ROOT_ENV: str(folder / "former-session"),
        STATE_ROOT_ENV: str(folder / "showrunner-state"),
        "XDG_STATE_HOME": str(folder / "state"),
    }


def run_environment() -> dict[str, str]:
    """Give a child with a new environment the run marker and private roots of this test run."""
    names = (RUN_FOLDER_ENV, build_folders.GATE_MODULE_TEMP_DIR, build_folders.TEST_LIVE_BUILD_ROOT_ENV,
             SESSION_ROOT_ENV, SESSION_FORMER_ROOT_ENV, STATE_ROOT_ENV)
    kept = {name: os.environ[name] for name in names if name in os.environ}
    # A test that cleared its environment still runs in this process's run folder.
    run = build_folders.active_test_run_folder() or build_folders.started_test_run_folder()
    if run is not None:
        derived = private_roots(run)
        kept.update({name: derived[name] for name in names if name in derived and name not in kept})
    return kept


def checkout_of_test() -> Path:
    """Return the checkout that holds the test script, or else the one that holds the working folder.

    A test of another repository can run with this module. A test outside a Git checkout uses this module's checkout.
    """
    selected = Path(__file__).resolve().parents[2]
    script = Path(sys.argv[0]) if sys.argv else Path()
    # A test program such as pytest is a script outside each checkout.
    for place in (script.resolve().parent if script.is_file() else Path(), Path()):
        with suppress(OSError, git_files.GitFilesError):
            folder = place.resolve()
            checkout = git_files.locate(folder).toplevel
            # A fixture can be in the build output of a checkout, or be a tree without Git inside one.
            fixture = (folder.is_relative_to(checkout / "target")
                       or folder.is_relative_to(selected) and selected.is_relative_to(checkout))
            return selected if fixture else checkout
    return selected


@contextmanager
def test_run_folder(
    parent: PreparedTestRunsParent | SelectParentFromCheckout = SELECT_PARENT_FROM_CHECKOUT,
) -> Generator[Path]:
    """Give a test command a private folder under its selected parent."""
    if isinstance(parent, SelectParentFromCheckout):
        parent = prepare_test_runs_parent(checkout_of_test())
    with _test_run_folder(parent) as folder:
        yield folder


@contextmanager
def _test_run_folder(parent: PreparedTestRunsParent) -> Generator[Path]:
    """Set the private roots and restore the caller's environment at exit."""
    old_tempdir = tempfile.tempdir
    request = build_folders.TestRunFolder(parent=build_folders.ExplicitBuildParent(parent))
    allocation = build_folders.temporary_build_folder(request)
    # The run mark stays during removal, so read the outer run before the mark.
    outer = build_folders.active_test_run_folder()

    # The allocation's hold stays out of the tests' context, so a test starts with no outer hold.
    lifetime = contextvars.copy_context()

    def enter() -> Path:
        with build_folders.test_run_publications(parent, outer):
            return allocation.__enter__()

    def exit_allocation(kind: type[BaseException] | None, error: BaseException | None,
                        trace: TracebackType | None) -> bool:
        with build_folders.test_run_publications(parent, outer):
            return bool(allocation.__exit__(kind, error, trace))

    def leave(kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> bool:
        return lifetime.run(exit_allocation, kind, error, trace)

    with ExitStack() as marker, ExitStack() as folder:
        # Create and remove the run folder in the host namespace. The run keeps its own namespace.
        path = lifetime.run(enter)
        _ = folder.push(leave)
        # Keep the mark until the folder's removal scan finishes.
        marker.enter_context(build_folders.mark_test_run_folder(path))
        roots = private_roots(path)
        previous = {name: os.environ.get(name) for name in roots}
        os.environ.update(roots)
        tempfile.tempdir = None
        try:
            yield path
        finally:
            for name, value in previous.items():
                if value is None:
                    _ = os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            tempfile.tempdir = old_tempdir


def start_test_run() -> None:
    """Keep the bootstrap allocation until normal interpreter exit.

    A direct run with no BUILDLOG_DIR keeps its build log in the run folder, so no test writes the caller's log.
    """
    owner = os.getpid()
    caller_log = os.environ.get(BUILDLOG_ENV)
    parent = _prepared_parent
    lifetime = test_run_folder() if isinstance(parent, SelectParentFromCheckout) else _test_run_folder(parent)
    path = lifetime.__enter__()
    run_lifetimes.append(lifetime)
    if not caller_log:
        os.environ[BUILDLOG_ENV] = str(path / "buildlog")

    def finish() -> None:
        if os.getpid() == owner:
            if caller_log is None:
                _ = os.environ.pop(BUILDLOG_ENV, None)
            else:
                os.environ[BUILDLOG_ENV] = caller_log
            _ = lifetime.__exit__(None, None, None)

    _ = atexit.register(finish)
