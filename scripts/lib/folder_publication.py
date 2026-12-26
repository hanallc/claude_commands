"""Select publication names and hold them in their shared lock namespace."""
from __future__ import annotations

from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto
import fcntl
from functools import cache, cached_property
from hashlib import sha256
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import sys
import time
import traceback
from typing import cast, final
from unicodedata import normalize

from scripts.lib import atomic_file, build_folder_lock, conf, file_lock
from scripts.lib.boot_identity import boot_identity
from scripts.lib.build_folder_names import InvalidFolderForm, build_folder_component as _form_name
from scripts.lib.conf import ConfigRead, Unusable, UseConfiguredValue
from scripts.lib.path_within import path_within
from scripts.lib.python_startup import runtime_test_proof
from scripts.lib.testing_marker import TEST_RUN_FOLDER_ENV, active_test_run_folder


TEST_LIVE_BUILD_ROOT_ENV = "DEVTOOLS_TEST_LIVE_BUILD_ROOT"


# The runner consumes the lease before the module starts. The temporary folder stays in the environment.
GATE_MODULE_FOLDER_ENV = "MERGE_GATE_MODULE_DIR"


GATE_MODULE_TEMP_DIR = "GATE_MODULE_TEMP_DIR"


FIXTURE_PUBLICATION_DIR = ".build-publication"


gate_publication_root: ContextVar[Path | None] = ContextVar("gate_publication_root", default=None)


@contextmanager
def use_gate_publication_root(root: Path) -> Generator[None]:
    """Use the selected gate boundary for all operations below it."""
    token = gate_publication_root.set(root)
    try:
        yield
    finally:
        gate_publication_root.reset(token)


def gate_root_for(path: Path) -> Path | None:
    root = gate_publication_root.get()
    if root is None or path == root or not path.is_relative_to(root):
        return None
    module = os.environ.get(GATE_MODULE_TEMP_DIR)
    if module and Path(module).is_relative_to(root) and path != Path(module) and path.is_relative_to(module):
        return None
    return root


ARCHIVE_ROOT_KEY = "roots.archive"


def archive_root() -> Path:
    """Read the archive for this host without opening the folder."""
    settings = conf.read_or_repository("build_folders", missing_keys_from_repository=True)
    return Path(settings.text(ARCHIVE_ROOT_KEY)).expanduser()


def archive_path(path: Path, build: Path, archive: Path | UseConfiguredValue = UseConfiguredValue.CURRENT) -> bool:
    """Protect the archive under the selected build root and its configured path."""
    if isinstance(archive, UseConfiguredValue):
        archive = archive_root()
    if path.is_relative_to(archive):
        return True
    if not path.is_relative_to(build):
        return False
    parts = path.relative_to(build).parts
    return bool(parts) and parts[0].casefold() == archive.name.casefold()


def folder_settings() -> ConfigRead:
    return conf.read_or_repository("build_folders")


@final
@dataclass(frozen=True)
class WorktreeOutput:
    """The build output of a named worktree."""

    repo: str
    unit: str
    short_name: str


@final
@dataclass(frozen=True)
class BuildCopy:
    """A numbered test checkout and its build output."""

    repo: str
    unit: str
    number: int


@final
@dataclass(frozen=True)
class MainOutput:
    """The build output of a main checkout."""

    repo: str


@final
@dataclass(frozen=True)
class CiOutput:
    """The folder of a numbered CI runner."""

    repo: str
    number: int


FolderForm = WorktreeOutput | BuildCopy | MainOutput | CiOutput


@final
@dataclass(frozen=True)
class OutsideFolderLayout:
    """The resolved path is outside the build root."""


@final
@dataclass(frozen=True)
class InvalidFolderComponents:
    """The path has no valid form in the build layout."""

    reason: str


@final
@dataclass(frozen=True)
class UnverifiedFolderPath:
    """The operating system could not verify the path."""

    error: OSError


ParsedFolder = FolderForm | OutsideFolderLayout | InvalidFolderComponents | UnverifiedFolderPath


DECIMAL_FOLDER_NAME = re.compile(r"[0-9]+")


def unit_component(unit: str) -> str:
    if unit in ("main", "ci"):
        raise InvalidFolderForm(f"{unit!r} is a reserved unit name")
    return _form_name(unit)


def short_component(name: str) -> str:
    if DECIMAL_FOLDER_NAME.fullmatch(name):
        raise InvalidFolderForm("a short name must contain a character other than a digit")
    return _form_name(name)


def parse_folder_number(name: str) -> int:
    if not DECIMAL_FOLDER_NAME.fullmatch(name) or name.startswith("0"):
        raise InvalidFolderForm("a folder number must use decimal digits without a leading zero")
    return int(name)


selected_build_root: ContextVar[Path | UseConfiguredValue] = ContextVar(
    "selected_build_root", default=UseConfiguredValue.CURRENT)


# Gate fixtures can replace the environment after the module starts.
_publication_inherited_run = os.environ.get(GATE_MODULE_TEMP_DIR) or os.environ.get(TEST_RUN_FOLDER_ENV)


class LiveBuildRootInTest(AssertionError):
    """A test fixture configuration gives the live build root."""


def _template_build_root() -> str:
    """Read the repository build root for this host."""
    return conf.read(conf.repository_root() / "config" / "build_folders.conf").text("roots.build")


def live_build_root() -> Path:
    """Use the parent run's live build root or resolve it from the repository configuration."""
    if inherited := os.environ.get(TEST_LIVE_BUILD_ROOT_ENV):
        return Path(inherited).resolve()
    try:
        configured = _template_build_root()
    except Unusable as error:
        raise LiveBuildRootInTest(f"Cannot determine the host build root for the test run: {error}") from error
    if configured == "~" or configured.startswith("~/"):
        configured = pwd.getpwuid(os.getuid()).pw_dir + configured[1:]
    return Path(configured).expanduser().resolve()


def started_test_run_folder() -> Path | None:
    """The test run folder that this process got at its start; a test that clears its environment keeps it."""
    return Path(_publication_inherited_run) if _publication_inherited_run else None


def fixed_path_is_within(path: Path, parent: Path) -> bool:
    """Compare canonical paths using the parent volume's case rule."""
    if path.is_relative_to(parent):
        return True
    if sys.platform != "darwin":
        return False
    folded_path = Path(normalize("NFC", str(path)).casefold())
    folded_parent = Path(normalize("NFC", str(parent)).casefold())
    if not folded_path.is_relative_to(folded_parent):
        return False
    for ancestor in (parent, *parent.parents):
        try:
            # Darwin defines _PC_CASE_SENSITIVE as 11.
            return os.pathconf(ancestor, os.pathconf_names.get("PC_CASE_SENSITIVE", 11)) == 0
        except (FileNotFoundError, NotADirectoryError):
            continue
    return False


@dataclass(frozen=True, order=True)
class PublicationName:
    """A name below a configured root on this host."""

    root: Path
    path: Path


@dataclass(frozen=True, order=True)
class PublicationKey:
    root: Path
    components: tuple[str, ...]

    def contains(self, other: PublicationKey) -> bool:
        return self.root == other.root and other.components[:len(self.components)] == self.components


@dataclass(frozen=True)
class VerifiedPublicationName:
    key: PublicationKey
    root_device: int
    root_inode: int
    mount: str
    ancestor: Path
    device: int
    inode: int


def cleanup_workspace() -> Path | None:
    workspace = folder_settings().value("roots.workspace", str, default="")
    return Path(workspace).expanduser().resolve() if workspace else None


def path_change_names(paths: Iterable[Path], *, build: Path | None = None,
                      gate: Path | None = None) -> tuple[PublicationName, ...]:
    """Select the prefix for each changed name without following its leaf."""
    absolute = (path.absolute() for path in paths)
    candidates = (candidate for path in absolute for candidate in (path, path.parent.resolve() / path.name))
    return canonical_path_change_names(candidates, build=build, gate=gate)


def canonical_path_change_names(paths: Iterable[Path], *, build: Path | None,
                       gate: Path | None) -> tuple[PublicationName, ...]:
    checked_build = (build_root_for_run(configured_build_root(UseConfiguredValue.CURRENT)).resolve()
                     if build is None else build)
    configured = build_root_for_run(configured_build_root(UseConfiguredValue.CURRENT)).resolve()
    if path_within(checked_build, configured):
        checked_build = configured
    managed = tuple(root for root in dict.fromkeys((
        checked_build, cleanup_workspace(),
    )) if root is not None)
    extra = configured_change_roots()
    run = publication_test_run()
    names: dict[PublicationName, None] = {}
    for path in paths:
        gate_root = gate_root_for(path) or gate
        if gate_root is not None and gate_publication_home.get() is not None and path_within(path, gate_root):
            matches = [gate_root] if path != gate_root else []
        else:
            matches = [root for root in managed if path != root and path_within(path, root)]
        inside_run = run if run is not None and path_within(path, run) else None
        if inside_run is not None:
            # A live root above the test run is not a root of the test.
            matches = [root for root in matches if not path_within(inside_run, root)]
        if not matches:
            roots = extra if gate_root is None else (gate_root, *extra)
            if path not in (*managed, *roots):
                matches = [root for root in roots if path_within(path, root)][:1]
            if inside_run is not None:
                matches = [root for root in matches if not path_within(inside_run, root)]
        names.update((PublicationName(root, path), None) for root in matches)
    return tuple(names)


def publication_case_sensitive(directory: int) -> bool:
    kernel = os.uname().sysname
    if kernel == "Linux":
        return True
    if kernel == "Darwin":
        result = os.fpathconf(directory, os.pathconf_names.get("PC_CASE_SENSITIVE", 11))
        if result in (0, 1):
            return result == 1
    raise ValueError("cannot verify the publication volume's naming rules")


def verify_publication_name(name: PublicationName, *, allow_leaf_mount: bool = False) -> VerifiedPublicationName:
    root, path = name.root, name.path
    if (not root.is_absolute() or path == root or not path_within(path, root)
            or ".." in path.parts or root.resolve() != root):
        raise ValueError(f"{path}: the publication path does not identify a name under {root}")
    with ExitStack() as opened:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        existing_root = root
        while not existing_root.exists():
            existing_root = existing_root.parent
        directory = os.open(existing_root, flags)
        _ = opened.callback(os.close, directory)
        root_info = os.fstat(directory)
        device = root_info.st_dev
        mount = removal_mount(directory)
        guest = guest_removal_root.get()
        if not os.path.samestat(existing_root.stat(), root_info):
            raise ValueError(f"{root}: the publication root changed")
        relative = path.relative_to(root).parts
        ancestor = existing_root
        info = root_info
        for index, component in enumerate(relative, start=1):
            if existing_root != root:
                break
            try:
                child = os.open(component, flags, dir_fd=directory)
            except FileNotFoundError:
                break
            except NotADirectoryError:
                if index != len(relative):
                    raise
                # Hold the name of an occupied leaf without following it.
                info = os.stat(component, dir_fd=directory, follow_symlinks=False)
                ancestor /= component
                break
            _ = opened.callback(os.close, child)
            info = os.fstat(child)
            child_mount = removal_mount(child)
            if isinstance(guest, GuestRemovalRoot) and ancestor / component == guest.path:
                if (info.st_dev, info.st_ino) != guest.identity or child_mount != guest.mount:
                    raise RemovalTreeChanged(f"{guest.path}: the guest gate parent changed")
                device, mount = info.st_dev, child_mount
            elif allow_leaf_mount and index == len(relative):
                mount = child_mount
            elif info.st_dev != device or child_mount != mount:
                raise ValueError(f"{path}: the publication path crosses a mount")
            directory = child
            ancestor /= component
        components = relative if publication_case_sensitive(directory) else tuple(
            normalize("NFC", component).casefold() for component in relative)
        root_identity = (root_info.st_dev, root_info.st_ino if existing_root == root else 0)
        if isinstance(guest, GuestRemovalRoot) and existing_root == root:
            root_identity = guest.publication_root_identity(root, root_info)
        return VerifiedPublicationName(PublicationKey(root, components), *root_identity,
                                       mount, ancestor, info.st_dev, info.st_ino)


host_publication_state: ContextVar[bool] = ContextVar("host_publication_state", default=False)


fixture_publication_root: ContextVar[Path | None] = ContextVar("fixture_publication_root", default=None)


gate_publication_home: ContextVar[Path | None] = ContextVar("gate_publication_home", default=None)


box_publication_home: ContextVar[Path | None] = ContextVar("box_publication_home", default=None)


def private_publication_tree(fixture: Path) -> Path | None:
    """Find the outer private directory of a temporary fixture."""
    temporary = {Path(path).resolve() for path in ("/tmp", "/var/tmp")}
    parents = tuple(fixture.parents)
    temporary.update(parent for parent in parents if parent.name in (TEST_RUNS_NAME, GATE_TEST_RUNS_NAME))
    # Read the host kernel: a test that mocks sys.platform still runs on this host.
    kernel = os.uname().sysname
    points: tuple[Path, ...] = ()
    if kernel == "Linux":
        with suppress(OSError, ValueError):
            points = linux_mount_points()
    if kernel == "Linux" and temporary.isdisjoint(parents):
        with suppress(OSError, ValueError):
            temporary.update(mount.point for mount in linux_mounts() if mount.filesystem == b"tmpfs")
    # The outermost temporary parent ends the search, even when temporary roots nest.
    boundary = next((parent for parent in reversed(parents) if parent in temporary), None)
    if boundary is None:
        return None
    tree = None
    for parent in (fixture, *parents):
        if parent == boundary:
            break
        with suppress(FileNotFoundError):
            info = parent.stat()
            if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077:
                tree = parent
        if parent in points:
            # A private tree ends at its mount, so its names never cross one.
            break
    return tree


def _tree_anchor(tree: Path) -> Path:
    """Check a private tree from its parent, or from the tree when a sandbox mounts it."""
    if os.uname().sysname == "Linux":
        with suppress(OSError, ValueError):
            if tree in linux_mount_points():
                return tree
    return tree.parent


def _publication_root_in_fixture(root: Path, tree: Path, run: Path | None) -> bool:
    if path_within(root, tree):
        if root != tree:
            # A sandbox can bind a fixture folder at its own path; a bind of another tree is refused.
            _ = verify_publication_name(PublicationName(tree, root), allow_leaf_mount=bound_at_own_path(root))
            if os.uname().sysname == "Darwin" and any(point != tree and fixed_path_is_within(point, tree)
                                               and fixed_path_is_within(root, point) for point in mac_mount_points()):
                raise ValueError(f"{root}: the publication root crosses a fixture mount")
        return True
    if os.uname().sysname != "Linux" or run != tree or root == Path("/"):
        return False
    # The removal sandbox mounts fixture directories at absolute system paths.
    projected = tree / root.relative_to("/")
    try:
        name = verify_publication_name(PublicationName(tree, projected))
        identity = root.stat()
    except (OSError, ValueError):
        return False
    return name.ancestor == projected and (name.device, name.inode) == (identity.st_dev, identity.st_ino)


def bound_at_own_path(path: Path) -> bool:
    """Tell if the mount at a Linux path shows the same folder of its parent mount."""
    if os.uname().sysname != "Linux":
        return False
    try:
        mounts = linux_mounts()
    except (OSError, ValueError):
        return False
    leaf = next((mount for mount in reversed(mounts) if mount.point == path), None)
    if leaf is None:
        return False
    parent = max((mount for mount in mounts if mount.point != path and path_within(path, mount.point)),
                 key=lambda mount: (len(mount.point.parts), mount.mount_id), default=None)
    if parent is None:
        return False
    return leaf.device == parent.device and leaf.root == parent.root / path.relative_to(parent.point)


def publication_test_run() -> Path | None:
    marker = os.environ.get(GATE_MODULE_TEMP_DIR)
    run = Path(marker) if marker else active_test_run_folder()
    run = run or (Path(_publication_inherited_run) if _publication_inherited_run else None)
    return run.resolve() if run is not None else None


_active_gate_suites: ContextVar[tuple[Path, ...]] = ContextVar("active_gate_suites", default=())


@contextmanager
def use_gate_suite_publications(suite: Path) -> Generator[None]:
    """Keep direct module names in the account namespace for the suite's lifetime."""
    token = _active_gate_suites.set((*_active_gate_suites.get(), suite))
    try:
        yield
    finally:
        _active_gate_suites.reset(token)


def paths_are_live_test_runs(paths: Collection[Path]) -> bool:
    """Check if each name belongs to the shared test runs or an active suite."""
    if not paths:
        return False
    live = live_build_root()

    def gate_level(parts: tuple[str, ...]) -> bool:
        # A gate keeps its folders in test-runs/<checkout identity> at the live root (test_runs_parent).
        for length in (2, 3):
            identity = parts[1:1 + length]
            if (len(identity) == length and len(parts) - length <= 2
                    and isinstance(parse_resolved_form(live.joinpath(*identity), live),
                                   (BuildCopy, WorktreeOutput, MainOutput))):
                return True
        return False

    def run_level(path: Path) -> bool:
        if not path.is_relative_to(live):
            return False
        parts = path.relative_to(live).parts
        marks = [index for index, part in enumerate(parts) if part in (TEST_RUNS_NAME, GATE_TEST_RUNS_NAME)]
        # Only the folder, a run folder or a removal stage; a fixture inside a run keeps the strict rule.
        return bool(marks) and (len(parts) - marks[-1] <= 2 or (marks[-1] == 0 and gate_level(parts)))

    suites = _active_gate_suites.get()
    return all(run_level(path) or (path.parent in suites and run_level(path.parent)) for path in paths)


def publication_state(roots: Collection[Path], *, paths: Collection[Path] = ()) -> Path:
    """Select the lock namespace for the roots.

    Names in the shared test-runs folders use the account state, as the sweep that removes them does.
    """
    host = publication_digest((socket.gethostname(),))
    if host_publication_state.get():
        # Gate folders that host cleanup can move share the host namespace.
        host_home = gate_publication_home.get() or box_publication_home.get()
        if host_home is None:
            host_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        return host_home / ".local/state/build-publication" / host
    run = publication_test_run()
    if (fixture_root := fixture_publication_root.get()) is not None:
        if run is None or not path_within(fixture_root, run):
            raise ValueError(f"{fixture_root}: the fixture is outside the test run")
        return run / "build-publication" / host / publication_digest(("fixture", str(fixture_root)))
    config = os.environ.get("CONF_DIR")
    fixture = Path(config).resolve() if config else None
    config_tree = private_publication_tree(fixture) if fixture is not None and fixture.is_dir() else None
    run_tree = private_publication_tree(run) if run is not None else None
    if config_tree is None and run_tree is None:
        return account_publication_state(host, roots, test_runs=paths_are_live_test_runs(paths))
    distinct_roots = set(roots)
    if config_tree is not None and fixture is not None and all(
            _publication_root_in_fixture(root, config_tree, run) for root in distinct_roots):
        _ = _publication_root_in_fixture(fixture, _tree_anchor(config_tree), None)
        # Use the same case state when a child loses its run marker.
        identity = fixture.stat()
        scope = publication_digest((str(fixture), str(identity.st_dev), str(identity.st_ino)))
        return fixture / FIXTURE_PUBLICATION_DIR / host / scope
    # Roots outside the case but inside the run use the run state.
    if run is not None and run_tree is not None and all(
            _publication_root_in_fixture(root, run_tree, run) for root in distinct_roots):
        if any(path_within(root, run_tree) for root in distinct_roots):
            _ = _publication_root_in_fixture(run, _tree_anchor(run_tree), None)
        scope = fixture if fixture is not None else Path.home().resolve()
        return run / FIXTURE_PUBLICATION_DIR / host / publication_digest((str(scope),))
    trees = [tree for tree in (config_tree, run_tree) if tree is not None]
    if any(_publication_root_in_fixture(root, tree, run) for root in distinct_roots for tree in trees):
        raise LiveBuildRootInTest("publication cannot mix private fixture roots and account roots")
    return account_publication_state(host, roots, test_runs=paths_are_live_test_runs(paths))


def account_publication_state(host: str, roots: Collection[Path] = (), *, test_runs: bool = False) -> Path:
    """Refuse the account state in a test, except for names in the shared test-runs folders."""
    if test_runs:
        # The sweep that removes these names uses the account state, whatever HOME a fixture sets.
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve() / ".local/state/build-publication" / host
    home = os.environ.get("HOME")
    if not home or (active_test_run_folder() is not None or _publication_inherited_run
            or os.environ.get(GATE_MODULE_TEMP_DIR) or os.environ.get(TEST_LIVE_BUILD_ROOT_ENV)
            or os.environ.get(GATE_MODULE_FOLDER_ENV)
            or runtime_test_proof.within_test_limit()):
        named = ", ".join(sorted({str(root) for root in roots}))
        raise LiveBuildRootInTest(f"publication requires a private test run or fixture configuration: {named}")
    account_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if Path(home).resolve() != account_home:
        raise LiveBuildRootInTest("publication requires private state when HOME differs from the process account home")
    return account_home / ".local/state/build-publication" / host


def publication_digest(parts: Sequence[str]) -> str:
    return sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


@final
class PublicationNameHeld(BlockingIOError):
    def __init__(self, key: PublicationKey, *, reason: str = "the staff publication name is held") -> None:
        super().__init__(f"{key.root.joinpath(*key.components)}: {reason}")
        self.key = key
        self.reason = reason


# Each frame of these files is part of the lock code, so the asking call is the first frame outside them.
_LOCK_CODE_FILES = frozenset(("folder_publication.py", "build_folders.py", "build_folder_lock.py", "contextlib.py"))
_PROC = Path("/proc")


def _holder_text(descriptor: int, locks: str = file_lock.PROC_LOCKS, proc: Path = _PROC) -> str:
    """Name each process that holds the lock file of the descriptor, from the kernel lock table (List 2887)."""
    status = os.fstat(descriptor)
    key = f"{os.major(status.st_dev):02x}:{os.minor(status.st_dev):02x}:{status.st_ino}"
    try:
        holders = file_lock.flock_holders(key, locks)
    except OSError as error:
        return f"the lock table is unreadable: {error.strerror}"
    if not holders:
        return "no holder in the lock table"
    words: list[str] = []
    for pid, mode in holders:
        try:
            command = " ".join((proc / str(pid) / "cmdline").read_bytes().decode(errors="replace").split("\0")).strip()
        except OSError:
            command = "command unreadable"
        words.append(f"pid {pid} ({'exclusive' if mode == 'WRITE' else 'shared'}): {command}")
    return "held by " + "; ".join(words)


def _asking_call() -> str:
    """The first caller outside the lock code, as file:line function."""
    for frame in reversed(traceback.extract_stack()):
        if Path(frame.filename).name not in _LOCK_CODE_FILES:
            return f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
    return "caller not found"


def _named_holder(busy: BlockingIOError, descriptor: int, *, exclusive: bool) -> BlockingIOError:
    """A held publication name says who holds it and which call asked (List 2887); other refusals stay as they are."""
    if not isinstance(busy, PublicationNameHeld):
        return busy
    wanted = "exclusive" if exclusive else "shared"
    reason = f"{busy.reason}; {_holder_text(descriptor)}; {wanted} use asked by {_asking_call()}"
    return PublicationNameHeld(busy.key, reason=reason)


@final
class PublicationLockWait:
    """The time limit of one lock request. The limit starts at the first refused try or changed lock file.

    A shared request always waits up to the probe limit, because a release locks a free file for a moment.
    An exclusive request without wait is refused at once.
    """

    def __init__(self, *, exclusive: bool, wait: bool) -> None:
        self._refuse_at_once = exclusive and not wait

    @cached_property
    def _limit(self) -> build_folder_lock.ProbeTiming:
        return probe_timing()

    @cached_property
    def _deadline(self) -> float:
        return time.monotonic() + self._limit.wait_seconds

    def timing(self) -> build_folder_lock.ProbeTiming:
        """Give the time that remains."""
        if self._refuse_at_once:
            return build_folder_lock.NO_WAIT
        return build_folder_lock.ProbeTiming(max(0, self._deadline - time.monotonic()), self._limit.retry_seconds)

    def ended(self) -> bool:
        """Tell if a request must stop after its lock file changed. An exclusive request without wait has no limit here."""
        return not self._refuse_at_once and self.timing().wait_seconds <= 0


@contextmanager
def publication_lock(state: Path, path: Path, *, exclusive: bool, wait: bool,
                      busy: BlockingIOError) -> Generator[int]:
    """Hold the lock file of one name, and remove the file at release when no process holds it."""
    with build_folder_lock.open_folder_parent(path, state, create=True) as directory:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        limit = PublicationLockWait(exclusive=exclusive, wait=wait)
        # A release can remove the lock file between the open and the lock.
        while True:
            descriptor = build_folder_lock.open_lock(path, directory, create=True)
            try:
                if not build_folder_lock.take_lock(descriptor, mode, limit.timing):
                    raise _named_holder(busy, descriptor, exclusive=exclusive)
                if _lock_file_current(path.name + ".lock", directory, descriptor):
                    break
            except BaseException:
                os.close(descriptor)
                raise
            os.close(descriptor)
            if limit.ended():
                raise busy
        try:
            yield descriptor
        finally:
            os.close(descriptor)
            # A lock file stays only while a process holds it. Each name made one file that no route removed.
            with suppress(OSError):
                _ = remove_unheld_lock(path.name + ".lock", directory)


def _lock_file_current(name: str, directory: int, descriptor: int) -> bool:
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return os.path.samestat(os.fstat(descriptor), current)


def remove_unheld_lock(name: str, directory: int) -> bool:
    """Remove a lock file that no process holds. An open descriptor of another process sees the change."""
    try:
        descriptor = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not os.path.samestat(os.fstat(descriptor), current):
            return False
        os.unlink(name, dir_fd=directory)
        return True
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class PrunedLocks:
    """The prefix lock files of one state that a prune removes or keeps."""
    state: Path
    unheld: int
    held: int


def prune_unheld_locks(state: Path, *, apply: bool, limit: int | None = None) -> PrunedLocks:
    """Count the unheld empty prefix lock files. With apply, remove at most limit of them under the release rule."""
    unheld = held = 0
    try:
        directory = os.open(state / "prefixes", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return PrunedLocks(state, 0, 0)
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".lock") or not entry.is_file(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_size:
                    continue
                if limit is not None and unheld >= limit:
                    break
                if apply:
                    if remove_unheld_lock(entry.name, directory):
                        unheld += 1
                    else:
                        held += 1
                    continue
                if _lock_is_free(entry.name, directory):
                    unheld += 1
                else:
                    held += 1
    finally:
        os.close(directory)
    return PrunedLocks(state, unheld, held)


def prune_account_locks(*, apply: bool, limit: int | None = None) -> list[PrunedLocks]:
    """Prune the lock files of each host state in the account publication folder."""
    states = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/build-publication"
    if not states.is_dir():
        return []
    return [prune_unheld_locks(state, apply=apply, limit=limit) for state in sorted(states.iterdir()) if state.is_dir()]


def _lock_is_free(name: str, directory: int) -> bool:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(descriptor)


type _RootRecord = list[int | str]


def _recorded_root_exists(root: Path, fields: Mapping[str, _RootRecord]) -> bool:
    """A removed root, or one whose inode another folder now uses, no longer holds its record."""
    try:
        info = os.stat(root, follow_symlinks=False)
    except OSError:
        return False
    return [info.st_dev, info.st_ino] == fields[str(root)][:2] and not _record_from_an_earlier_boot(fields[str(root)])


def _memory_root_boot(root: Path) -> str | None:
    """The boot identity for a root on a Linux tmpfs, which the next boot makes new."""
    if sys.platform != "linux":
        return None
    with suppress(OSError, ValueError):
        mount = max((item for item in linux_mounts() if path_within(root, item.point)),
                    key=lambda item: (len(item.point.parts), item.mount_id), default=None)
        if mount is not None and mount.filesystem == b"tmpfs":
            return _current_boot()
    return None


@cache
def _current_boot() -> str:
    return boot_identity()


def _record_from_an_earlier_boot(recorded: _RootRecord) -> bool:
    """A tmpfs root record names its boot. After a restart, no holder or name of that root remains."""
    return len(recorded) == 3 and recorded[2] != _current_boot()


def check_publication_roots(state: Path, names: Collection[VerifiedPublicationName], *, bind: bool) -> None:
    roots = {name.key.root: (name.root_device, name.root_inode) for name in names}
    path = state / "roots.json"
    lock = (publication_lock(state, state / "roots", exclusive=True, wait=True,
                             busy=BlockingIOError("the staff publication root record is held"))
            if bind else nullcontext())
    with lock:
        try:
            fields = cast(dict[str, _RootRecord], json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            fields = {}
        changed = False
        for root, identity in roots.items():
            recorded = fields.get(str(root))
            if recorded is not None and _record_from_an_earlier_boot(recorded):
                recorded = None
                if bind:
                    del fields[str(root)]
                    changed = True
            if recorded is not None and recorded[:2] == list(identity):
                if bind and len(recorded) == 2 and (boot := _memory_root_boot(root)) is not None:
                    # Name the boot in a tmpfs root record that an earlier version wrote.
                    fields[str(root)] = [*recorded, boot]
                    changed = True
                continue
            if recorded is not None:
                raise ValueError(
                    f"{root}: the publication root identity changed. Restore the original root. "
                    + "For a planned replacement, stop publication and removal. "
                    + "Drain holders and settle pending publications. "
                    + f"Verify the replacement before updating {path}.",
                )
            if not bind:
                if identity[1]:
                    raise ValueError(f"{root}: the publication root identity is unrecorded")
                continue
            conflict = next((other for other in map(Path, fields)
                             if (root.is_relative_to(other) or other.is_relative_to(root)
                                 or list(identity) == fields[str(other)][:2]) and _recorded_root_exists(other, fields)),
                            None)
            if conflict is not None:
                raise ValueError(f"{root}: the publication root overlaps a recorded root {conflict}")
            if identity[1]:
                boot = _memory_root_boot(root)
                fields[str(root)] = [*identity] if boot is None else [*identity, boot]
                changed = True
        if changed:
            atomic_file.write_locked_atomic(path, json.dumps(fields, sort_keys=True), mode=0o600)


@dataclass(frozen=True)
class PrunedRoot:
    """A root record that prune_missing_roots drops or keeps, and why."""

    root: str
    dropped: bool
    reason: str


def prune_missing_roots(state: Path, *, apply: bool) -> list[PrunedRoot]:
    """Drop the record of each missing root that has no held name. A dry run writes nothing (List 2635)."""
    path = state / "roots.json"
    with publication_lock(state, state / "roots", exclusive=True, wait=True,
                          busy=BlockingIOError("the staff publication root record is held")):
        try:
            fields = cast(dict[str, _RootRecord], json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return []
        verdicts = [_prune_verdict(state, Path(root)) for root in sorted(fields)]
        dropped = [verdict.root for verdict in verdicts if verdict.dropped]
        if apply and dropped:
            for root in dropped:
                del fields[root]
            atomic_file.write_locked_atomic(path, json.dumps(fields, sort_keys=True), mode=0o600)
    return verdicts


def _prune_verdict(state: Path, root: Path) -> PrunedRoot:
    try:
        _ = os.lstat(root)
    except FileNotFoundError:
        pass
    except OSError as error:
        return PrunedRoot(str(root), False, f"unreadable ({error.strerror})")
    else:
        return PrunedRoot(str(root), False, "present")
    if _root_name_held(state, root):
        return PrunedRoot(str(root), False, "missing; a name under it is held")
    return PrunedRoot(str(root), True, "missing; no held name")


def _root_name_held(state: Path, root: Path) -> bool:
    """Each hold takes its root lock shared, so a free exclusive test proves that no name is held."""
    try:
        lock = publication_lock_path(state, PublicationKey(root, ()))
        descriptor = os.open(lock.with_name(lock.name + ".lock"), os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


@dataclass(frozen=True)
class EmptyPublicationHold:
    """A publication request without protected names."""

    @property
    def keys(self) -> frozenset[PublicationKey]:
        return frozenset()

    @property
    def descriptors(self) -> tuple[int, ...]:
        return ()

    def covers(self, key: PublicationKey) -> bool:
        del key
        return False


@dataclass(frozen=True)
class LockedPublicationHold:
    keys: frozenset[PublicationKey]
    state: Path
    descriptors: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        # A hold of shared names only keeps their lock descriptors.
        if not self.keys and not self.descriptors:
            raise ValueError("a publication lock requires protected names")

    def covers(self, key: PublicationKey) -> bool:
        return any(parent.contains(key) for parent in self.keys)


type PublicationHold = EmptyPublicationHold | LockedPublicationHold


publication_hold: ContextVar[PublicationHold | None] = ContextVar("publication_hold", default=None)


def publication_lock_path(state: Path, key: PublicationKey) -> Path:
    return state / "prefixes" / publication_digest((str(key.root), *key.components))


def changed_publication_name(names: Mapping[PublicationName, VerifiedPublicationName]) -> PublicationName | None:
    return next((name for name, previous in names.items() if verify_publication_name(name) != previous), None)


def recheck_publication_names(names: Mapping[PublicationName, VerifiedPublicationName]) -> None:
    if (name := changed_publication_name(names)) is not None:
        raise ValueError(f"{name.path}: the publication name changed during lock acquisition")


def refuse_changed_names(names: Mapping[PublicationName, VerifiedPublicationName]) -> None:
    """Another run made or removed a name after the check: the name is taken, as a held name is."""
    if (changed := changed_publication_name(names)) is not None:
        raise PublicationNameHeld(names[changed].key, reason="the publication name changed during lock acquisition")


@contextmanager
def hold_publication_names(names: Collection[PublicationName], *, wait: bool = False,
                           borrow: bool = True, extend: bool = False,
                           shared: Collection[PublicationName] = ()) -> Generator[PublicationHold]:
    """Hold changed names exclusively. Hold shared names and ancestors shared.

    A shared request waits up to the probe limit also without wait.
    """
    requested = (*names, *shared)
    state = (publication_state(tuple(name.root for name in requested), paths=tuple(name.path for name in requested))
             if requested else None)
    if state is not None:
        # Create the namespace before checking ancestors it can create.
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state.resolve(strict=True) != state:
            raise ValueError(f"{state}: the publication state must identify a private directory")
    verified = {name: verify_publication_name(name) for name in requested}
    keys = frozenset(name.key for name in verified.values())
    exclusive = frozenset(verified[name].key for name in names)
    outer = publication_hold.get()
    if borrow and outer is not None:
        missing = keys.difference(key for key in keys if outer.covers(key))
        if missing and not extend:
            raise ValueError("the publication needs names outside its outer hold")
        if not missing:
            yield outer
            return
        # While a caller holds a prefix, an exclusive request for another name never waits.
        # A shared request tries only up to the probe limit. Then it is refused, so no deadlock stays.
        wait = False
        verified = {name: proof for name, proof in verified.items() if proof.key in missing}
        keys = missing
    if not keys:
        hold = EmptyPublicationHold()
        token = publication_hold.set(hold)
        try:
            yield hold
        finally:
            publication_hold.reset(token)
        return
    assert state is not None
    retained = outer if borrow and isinstance(outer, LockedPublicationHold) else None
    prefixes = {PublicationKey(key.root, key.components[:length]) for key in keys
                for length in range(1, len(key.components) + 1)}
    # Each hold takes its root lock shared before it binds the root, so prune_missing_roots sees a held name.
    roots = sorted({PublicationKey(key.root, ()) for key in keys}, key=lambda root: root.root)
    with ExitStack() as held:
        descriptors = list(retained.descriptors) if retained is not None else []
        for key in roots:
            descriptors.append(held.enter_context(publication_lock(
                state, publication_lock_path(state, key), exclusive=False, wait=wait, busy=PublicationNameHeld(key))))
        check_publication_roots(state, verified.values(), bind=True)
        for key in sorted(prefixes, key=lambda prefix: (prefix.root, len(prefix.components), prefix.components)):
            lock = publication_lock_path(state, key)
            descriptors.append(held.enter_context(publication_lock(
                state, lock, exclusive=key in exclusive, wait=wait, busy=PublicationNameHeld(key))))
        refuse_changed_names(verified)
        held_keys = exclusive | retained.keys if retained is not None else exclusive
        locked = LockedPublicationHold(held_keys, state, tuple(descriptors))
        token = publication_hold.set(locked)
        try:
            yield locked
        finally:
            publication_hold.reset(token)


def configured_build_root(settings: ConfigRead | UseConfiguredValue) -> Path:
    """Read the build root before test isolation."""
    if isinstance(settings, UseConfiguredValue):
        root = selected_build_root.get()
        if isinstance(root, Path):
            return root
        settings = folder_settings()
    return Path(settings.text("roots.build")).expanduser()


def build_root_for_run(configured_root: Path) -> Path:
    """Use the private build root when the test configuration resolves to the live root."""
    if ("CONF_DIR" in os.environ and (run := active_test_run_folder()) is not None
            and configured_root.resolve() == (live := live_build_root())):
        private = run / "build"
        resolved = private.resolve()
        if resolved == live or not path_within(resolved, run):
            raise LiveBuildRootInTest(f"{private}: cannot use {resolved} as the private build root")
        return private
    return configured_root


def parse_resolved_form(path: Path, build_root: Path) -> ParsedFolder:
    """Read the folder form from a resolved path and build root."""
    if not path.is_relative_to(build_root):
        return OutsideFolderLayout()
    try:
        match path.relative_to(build_root).parts:
            case (repo, "main"):
                return MainOutput(_form_name(repo))
            case (repo, "ci", number):
                return CiOutput(_form_name(repo), parse_folder_number(number))
            case (repo, unit, name):
                _ = _form_name(repo)
                _ = unit_component(unit)
                if DECIMAL_FOLDER_NAME.fullmatch(name):
                    return BuildCopy(repo, unit, parse_folder_number(name))
                return WorktreeOutput(repo, unit, short_component(name))
            case _:
                return InvalidFolderComponents("the path has the wrong number of components")
    except ValueError as error:
        return InvalidFolderComponents(str(error))


# The parents that hold test runs, as folder names.
TEST_RUNS_NAME = "test-runs"


GATE_TEST_RUNS_NAME = "gate-test-runs"


def probe_timing(*, wait: bool = True, settings: ConfigRead | None = None) -> build_folder_lock.ProbeTiming:
    settings = folder_settings() if settings is None else settings
    return build_folder_lock.ProbeTiming(settings.number("locks.probe_wait_seconds") if wait else 0.0,
                                        settings.number("locks.probe_retry_seconds"))


def mac_mount_points() -> tuple[Path, ...]:
    import ctypes

    @final
    class _MacMount(ctypes.Structure):
        """The 64-bit macOS statfs structure."""

        _fields_ = [
            ("block_size", ctypes.c_uint32),
            ("io_size", ctypes.c_int32),
            ("blocks", ctypes.c_uint64),
            ("blocks_free", ctypes.c_uint64),
            ("blocks_available", ctypes.c_uint64),
            ("files", ctypes.c_uint64),
            ("files_free", ctypes.c_uint64),
            ("filesystem_id", ctypes.c_int32 * 2),
            ("owner", ctypes.c_uint32),
            ("filesystem_type", ctypes.c_uint32),
            ("flags", ctypes.c_uint32),
            ("subtype", ctypes.c_uint32),
            ("type_name", ctypes.c_char * 16),
            ("mount_point", ctypes.c_char * 1024),
            ("source", ctypes.c_char * 1024),
            ("reserved", ctypes.c_uint32 * 8),
        ]

    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    symbol = "getmntinfo_r_np$INODE64" if os.uname().machine == "x86_64" else "getmntinfo_r_np"
    try:
        read = system[symbol]
    except AttributeError as error:
        raise OSError("the macOS mount table reader is unavailable") from error
    mounts = ctypes.POINTER(_MacMount)()
    read.argtypes = [ctypes.POINTER(type(mounts)), ctypes.c_int]
    read.restype = ctypes.c_int
    count = cast(int, read(ctypes.byref(mounts), 2))  # MNT_NOWAIT
    if count <= 0:
        raise OSError(ctypes.get_errno(), "cannot read the macOS mount table")
    free = system["free"]
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    try:
        return tuple(Path(os.fsdecode(cast(bytes, mounts[index].mount_point))) for index in range(count))
    finally:
        _ = cast(None, free(mounts))


@dataclass(frozen=True)
class LinuxMount:
    mount_id: int
    device: bytes
    root: Path
    point: Path
    filesystem: bytes


def _decode_mount_path(value: bytes) -> Path:
    # The kernel writes each special byte as a backslash and three octal digits.
    if b"\\" not in value:
        return Path(os.fsdecode(value))
    return Path(os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), value)))


# The last mount table text and its parse. A removal reads the table three times, and the text rarely changes.
_last_mount_table: tuple[bytes, tuple[LinuxMount, ...]] = (b"", ())


def linux_mounts() -> tuple[LinuxMount, ...]:
    global _last_mount_table
    table = Path("/proc/self/mountinfo").read_bytes()
    if table and table == _last_mount_table[0]:
        return _last_mount_table[1]
    parsed = parse_linux_mounts(table)
    _last_mount_table = (table, parsed)
    return parsed


def parse_linux_mounts(table: bytes) -> tuple[LinuxMount, ...]:
    mounts: list[LinuxMount] = []
    for line in table.splitlines():
        fields = line.split()
        if len(fields) < 10 or b"-" not in fields[6:]:
            raise ValueError("invalid Linux mount table entry")
        separator = fields.index(b"-", 6)
        if separator + 1 == len(fields):
            raise ValueError("invalid Linux mount table entry")
        root, point = map(_decode_mount_path, fields[3:5])
        filesystem = fields[separator + 1]
        if not point.is_absolute() or (filesystem != b"nsfs" and not root.is_absolute()):
            raise ValueError("invalid Linux mount path")
        mounts.append(LinuxMount(int(fields[0]), fields[2], root, point, filesystem))
    return tuple(mounts)


def linux_mount_points() -> tuple[Path, ...]:
    return tuple(mount.point for mount in linux_mounts())


class RemovalTreeChanged(OSError):
    """The removal name no longer identifies the checked folder."""


def removal_mount(descriptor: int) -> str:
    from scripts.lib.removal_guard import Refused, mount_id

    try:
        return mount_id(descriptor)
    except (OSError, Refused) as error:
        raise RemovalTreeChanged("cannot verify the removal mount") from error


@dataclass(frozen=True)
class HostGateRoot:
    """The host gate root above the guest bind, with the identity that the host process saw."""

    path: Path
    identity: tuple[int, int]

    def text(self) -> str:
        device, inode = self.identity
        return f"{device}:{inode}:{self.path}"

    @classmethod
    def parse(cls, text: str) -> HostGateRoot:
        device, inode, path = text.split(":", 2)
        return cls(Path(path), (int(device), int(inode)))


@dataclass(frozen=True)
class GuestRemovalRoot:
    path: Path
    identity: tuple[int, int]
    mount: str
    host_root: HostGateRoot | None = None

    def environment(self) -> dict[str, str]:
        device, inode = self.identity
        fields = {"GUEST_REMOVAL_ROOT": str(self.path), "GUEST_REMOVAL_IDENTITY": f"{device}:{inode}:{self.mount}"}
        if self.host_root is not None:
            fields["GUEST_REMOVAL_HOST_ROOT"] = self.host_root.text()
        return fields

    @classmethod
    def from_environment(cls) -> GuestRemovalRoot | NoGuestRemovalRoot:
        path = os.environ.get("GUEST_REMOVAL_ROOT")
        if path is None:
            return NoGuestRemovalRoot.UNSET
        device, inode, mount = os.environ["GUEST_REMOVAL_IDENTITY"].split(":")
        host = os.environ.get("GUEST_REMOVAL_HOST_ROOT")
        return cls(Path(path), (int(device), int(inode)), mount, HostGateRoot.parse(host) if host else None)

    def publication_root_identity(self, root: Path, seen: os.stat_result) -> tuple[int, int]:
        """The suite sandbox can mount its own file system at the host gate root; use the host identity there."""
        host = self.host_root
        if host is not None and root == host.path and self.path.is_relative_to(root) and seen.st_dev != self.identity[0]:
            return host.identity
        return seen.st_dev, seen.st_ino


class NoGuestRemovalRoot(Enum):
    UNSET = auto()


guest_removal_root: ContextVar[GuestRemovalRoot | NoGuestRemovalRoot] = ContextVar(
    "guest_removal_root", default=NoGuestRemovalRoot.UNSET)


@contextmanager
def use_guest_removal_root(root: GuestRemovalRoot) -> Generator[None]:
    """Allow the gate parent whose identity the guest launcher saved."""
    token = guest_removal_root.set(root)
    try:
        yield
    finally:
        guest_removal_root.reset(token)


def configured_removal_roots(*keys: str) -> tuple[Path, ...]:
    settings = folder_settings()
    values = (settings.value(f"roots.{key}", str, default="") for key in keys)
    return tuple(Path(value).expanduser().absolute() for value in values if value)


def configured_change_roots() -> tuple[Path, ...]:
    configured = {root.resolve() for root in configured_removal_roots("scratch", "session", "copies")}
    overrides = {Path(value).expanduser().resolve()
                 for key in ("SCRATCH_ROOT", "SESSION_TEMP_ROOT", "SCRATCH_COPIES_ROOT")
                 if (value := os.environ.get(key))}
    return tuple(sorted(configured | overrides, key=lambda root: (root not in configured, -len(root.parts), root)))
