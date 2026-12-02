"""Give test runs maker folders and recover free folders before the next run."""
from __future__ import annotations

import atexit
from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from typing import NewType

from scripts.lib import build_folders
from scripts.lib.gate_state_paths import GATE_CONTROLLER_REGISTRY_DIR, GATE_CONTROLLER_REGISTRY_ENV
from scripts.lib.session_folder import ROOT_ENV as SESSION_ROOT_ENV
from scripts.lib.showrunner_state import STATE_ROOT_ENV


RUN_FOLDER_ENV = build_folders.TEST_RUN_FOLDER_ENV
BUILDLOG_ENV = "BUILDLOG_DIR"


class SelectParentFromCheckout:
    """Select the parent when the test starts."""


SELECT_PARENT_FROM_CHECKOUT = SelectParentFromCheckout()
# Create this value after the caller prepares its parent.
PreparedTestRunsParent = NewType("PreparedTestRunsParent", Path)
_prepared_parent: PreparedTestRunsParent | SelectParentFromCheckout = SELECT_PARENT_FROM_CHECKOUT


def prepare_test_runs_parent(checkout: Path) -> PreparedTestRunsParent:
    """Prepare the selected checkout's parent for private test folders."""
    parent = build_folders.test_runs_parent(checkout)
    build_folders.make_test_runs_parent(parent)
    build_folders.sweep_temporary_build_folders(parent, wait=False)
    return PreparedTestRunsParent(parent)


def use_test_runs_parent(parent: PreparedTestRunsParent) -> None:
    """Use the timed runner's prepared parent at the unittest boundary."""
    global _prepared_parent
    _prepared_parent = parent


def private_roots(folder: Path) -> dict[str, str]:
    """Give a test run a session root and a showrunner state root in its own folder.

    Both roots are absent folders, so no test makes a live session folder or reads the live List.
    The gate and the direct test start both use this default.
    """
    return {SESSION_ROOT_ENV: str(folder / "session"), STATE_ROOT_ENV: str(folder / "showrunner-state")}


def gate_controller_test_environment(folder: Path) -> dict[str, str]:
    """Give test processes a private gate controller registry."""
    return {GATE_CONTROLLER_REGISTRY_ENV: str(folder / GATE_CONTROLLER_REGISTRY_DIR)}


@contextmanager
def test_run_folder(
    parent: PreparedTestRunsParent | SelectParentFromCheckout = SELECT_PARENT_FROM_CHECKOUT,
) -> Generator[Path]:
    """Give a test command a private folder under its selected parent."""
    if isinstance(parent, SelectParentFromCheckout):
        parent = prepare_test_runs_parent(Path(__file__).resolve().parents[2])
    with _test_run_folder(parent) as folder:
        yield folder


@contextmanager
def _test_run_folder(parent: PreparedTestRunsParent) -> Generator[Path]:
    """Set TMPDIR and the private roots for one run, and restore the caller's values afterward."""
    previous = {name: os.environ.get(name) for name in ("TMPDIR", RUN_FOLDER_ENV, SESSION_ROOT_ENV, STATE_ROOT_ENV)}
    old_tempdir = tempfile.tempdir
    request = build_folders.UniqueBuildFolder("r", build_folders.ExplicitBuildParent(parent))
    with build_folders.temporary_build_folder(request) as path, build_folders.mark_test_run_folder(path):
        os.environ["TMPDIR"] = str(path)
        os.environ[RUN_FOLDER_ENV] = str(path)
        os.environ.update(private_roots(path))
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
    caller_registry = os.environ.get(GATE_CONTROLLER_REGISTRY_ENV)
    parent = _prepared_parent
    lifetime = test_run_folder() if isinstance(parent, SelectParentFromCheckout) else _test_run_folder(parent)
    path = lifetime.__enter__()
    os.environ.update(gate_controller_test_environment(path))
    if not caller_log:
        os.environ[BUILDLOG_ENV] = str(path / "buildlog")

    def finish() -> None:
        if os.getpid() == owner:
            if caller_log is None:
                _ = os.environ.pop(BUILDLOG_ENV, None)
            else:
                os.environ[BUILDLOG_ENV] = caller_log
            if caller_registry is None:
                _ = os.environ.pop(GATE_CONTROLLER_REGISTRY_ENV, None)
            else:
                os.environ[GATE_CONTROLLER_REGISTRY_ENV] = caller_registry
            _ = lifetime.__exit__(None, None, None)

    _ = atexit.register(finish)
