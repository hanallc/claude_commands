#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Name build folders and preserve the caller's use of temporary folders."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections import OrderedDict
from collections.abc import Callable, Collection, Container, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import fcntl
import os
import errno
import pwd
import re
import shlex
import signal
import socket
import stat
import struct
import subprocess
from enum import Enum, auto
from functools import cache
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import sys
from threading import Lock, Thread, current_thread
import time
from typing import TYPE_CHECKING, Literal, Protocol, cast, final, overload, override
from unicodedata import normalize
from uuid import UUID

from scripts.buildlog.repository import (
    BUILD_FOLDER_SIDECAR as _METADATA,
    CLAIM_LOCKS as _CLAIM_LOCKS,
    UNIT_LOCKS as _UNIT_LOCKS,
    InvalidFolderForm as InvalidFolderForm,
    build_folder_component as _form_name,
    build_repository_name as build_repository_name,
    check_build_folder_component as _check_name,
    checkout_git_environment,
    metadata_folder_name as metadata_folder_name,
    repository_git_timeout as repository_git_timeout,
    word_from_checkout,
)
from scripts.lib import atomic_file, build_folder_lock, cargo_target_config, git_files, process_start
from scripts.lib.boot_identity import boot_identity
from scripts.lib.conf import HostOverride, Unusable, UseConfiguredValue
from scripts.lib.gate_state_paths import DEFAULT_GATE_STATE_DIR
from scripts.lib.path_within import path_within
from scripts.lib.testing_marker import (
    TEST_RUN_FOLDER_ENV as TEST_RUN_FOLDER_ENV,
    active_test_run_folder as active_test_run_folder,
    mark_test_run_folder as mark_test_run_folder,
)

if TYPE_CHECKING:
    from scripts.lib.conf import ConfigRead

TEST_LIVE_BUILD_ROOT_ENV = "DEVTOOLS_TEST_LIVE_BUILD_ROOT"
# The runner consumes the lease before the module starts. The temporary folder stays in the environment.
GATE_MODULE_FOLDER_ENV = "MERGE_GATE_MODULE_DIR"
GATE_MODULE_TEMP_DIR = "GATE_MODULE_TEMP_DIR"
FIXTURE_PUBLICATION_DIR = ".build-publication"

# Python's mkdtemp allocator uses this suffix.
MKDTEMP_SUFFIX_PATTERN = r"[a-z0-9_]{8}"
# Read old shell mktemp folders until 2026-12-03.
LEGACY_MKTEMP_SUFFIX_PATTERN = r"[A-Za-z0-9]{6}"
_TEMPORARY_BUILD_NAME = re.compile(rf"p-(?:{MKDTEMP_SUFFIX_PATTERN}|{LEGACY_MKTEMP_SUFFIX_PATTERN})")
BUSY = ".claude-busy"
REMOVAL_RECORD_PREFIX = ".scratch-removing-"
REMOVAL_RECORD_SUFFIX = ".json"


def removal_mark(path: Path) -> Path:
    """Locate the deletion intent beside the source."""
    return path.parent / f"{REMOVAL_RECORD_PREFIX}{path.name}{REMOVAL_RECORD_SUFFIX}"


def open_busy_mark(mark: Path, *, create: bool, exclusive: bool = False, dir_fd: int | None = None) -> int:
    """Return a descriptor for a regular busy mark. The caller closes it."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT | (os.O_EXCL if exclusive else 0)
    descriptor = os.open(mark, flags, 0o600) if dir_fd is None else os.open(mark, flags, 0o600, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "busy mark must be a regular file", str(mark))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def hidden_removal_path(path: Path) -> bool:
    """Return whether the path is inside a tree staged for removal."""
    return any(_HIDDEN_REMOVAL.fullmatch(part) is not None for part in path.parts)


def _reject_staged_allocation(path: Path) -> None:
    if hidden_removal_path(path):
        raise ValueError(f"{path}: the build folder is staged for removal")


def allocation_parent_current(path: Path, directory: int) -> bool:
    """Check the parent after marking the child lock that a removal scan sees."""
    try:
        parent = path.parent.resolve(strict=True)
    except FileNotFoundError:
        return False
    _reject_staged_allocation(parent / path.name)
    return build_folder_lock.parent_current(parent / path.name, directory)


def require_no_removal_mark(path: Path) -> None:
    """Refuse to use a source with a deletion intent on it or an ancestor."""
    for folder in (path, *path.parents):
        try:
            _ = removal_mark(folder).lstat()
        except FileNotFoundError:
            continue
        raise BlockingIOError(errno.EWOULDBLOCK, "source removal has already started", str(folder))


class _SourceObjectCache(dict[Path, git_files.AlternateEvidence]):
    """Identify callbacks that occur while the scan reads an alternates file."""

    last_lookup: Path | None = None

    @overload
    def get(self, key: Path, default: None = None, /) -> git_files.AlternateEvidence | None: ...

    @overload
    def get(self, key: Path, default: git_files.AlternateEvidence, /) -> git_files.AlternateEvidence: ...

    @overload
    def get[Default](self, key: Path, default: Default, /) -> git_files.AlternateEvidence | Default: ...

    @override
    def get[Default](self, key: Path, default: Default | None = None, /) -> git_files.AlternateEvidence | Default | None:
        self.last_lookup = key
        return super().get(key, default)


def _hold_git_source_claims(source: Path, stack: ExitStack, *,
                            hold_git_directory: Callable[[Path], None] | None = None) -> set[int]:
    descriptors = set(stack.enter_context(build_folder_use(source)))
    root = build_root().resolve()
    checked: set[Path] = set()

    def hold(path: Path) -> None:
        absolute = Path(os.path.abspath(path))
        if absolute.is_relative_to(root) and absolute not in checked:
            descriptors.update(stack.enter_context(build_folder_use(absolute)))
            checked.add(absolute)

    if (source / "HEAD").is_file() and (source / "objects").is_dir():
        folders = (git_files.objects_in_git_directory(source, on_link=hold).parent, source)
    else:
        try:
            checkout = git_files.locate(source, on_link=hold)
        except git_files.NotACheckout:
            return descriptors
        folders = checkout.common_dir, checkout.git_dir
    descriptors.update(stack.enter_context(build_folder_use(*folders)))
    cache = _SourceObjectCache()
    if hold_git_directory is not None:
        for folder in folders:
            hold_git_directory(folder)

    checked_object_paths: set[Path] = set()

    def hold_object_marks(path: Path, hold_mark: Callable[[Path], None]) -> None:
        resolved = path.resolve()
        require_no_removal_mark(resolved)
        _reject_staged_allocation(resolved)
        for folder in (resolved, *resolved.parents):
            if folder in checked_object_paths:
                break
            if (folder.parent.name == "worktrees" and (folder.parent.parent / "HEAD").is_file()
                    or (folder / "HEAD").is_file() and ((folder / "objects").is_dir()
                                                       or (folder / "commondir").is_file())):
                hold_mark(folder)
            checked_object_paths.add(folder)

    def hold_object_path(path: Path) -> None:
        if hold_git_directory is not None:
            hold_object_marks(path, hold_git_directory)
        # The scan caches each store after it reads the alternates file.
        if cache:
            try:
                mode = path.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                mode = None
            if mode is None or (cache.last_lookup in cache and not stat.S_ISDIR(mode)):
                _ = cache.setdefault(path, git_files.AlternateEvidence((), frozenset(), ""))
                return
        hold(path)

    _, _, unreadable = git_files.object_stores(folders[0] / "objects", cache,
        time.monotonic() + repository_git_timeout(), hold=hold_object_path)
    if unreadable:
        raise OSError(errno.EIO, f"cannot verify Git object storage: {unreadable}", str(source))
    return descriptors


@contextmanager
def git_source_claims(source: Path) -> Generator[tuple[int, ...]]:
    """Hold the build folders that a Git source uses."""
    with ExitStack() as stack:
        descriptors = _hold_git_source_claims(source.expanduser().absolute(), stack)
        yield tuple(sorted(descriptors))


@contextmanager
def checkout_snapshot_lock(git_dir: Path, *, moving: bool = False, wait: bool = False) -> Generator[bool]:
    """Exclude a checkout move while a run copies its source."""
    with (git_dir / "claude-source-snapshot.lock").open("a") as lock:
        mode = fcntl.LOCK_EX if moving else fcntl.LOCK_SH
        try:
            fcntl.flock(lock, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


@contextmanager
def git_directory_lock(folder: Path, *, exclusive: bool,
                       checked: AuthorizedRemovalParent | None = None) -> Generator[int]:
    """Hold the busy mark in this Git directory."""
    mark = folder / BUSY
    descriptor = (open_busy_mark(mark, create=True) if checked is None else
                  open_busy_mark(Path(BUSY), create=True, dir_fd=checked.directory))
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        status = mark.lstat() if checked is None else checked.check_entry(BUSY)
        if not os.path.samestat(os.fstat(descriptor), status):
            raise BlockingIOError(errno.EWOULDBLOCK, "source busy mark changed", str(mark))
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def linked_source_locks(source: Path) -> Generator[tuple[int, ...]]:
    """Hold the Git source while Git creates a worktree or shared clone."""
    source = source.expanduser().absolute()
    require_no_removal_mark(source.resolve())
    _reject_staged_allocation(source.resolve())
    with ExitStack() as stack:
        marks: dict[Path, int] = {}

        def hold(folder: Path) -> None:
            if folder not in marks:
                _reject_staged_allocation(folder)
                marks[folder] = stack.enter_context(git_directory_lock(folder, exclusive=False))
                require_no_removal_mark(folder)

        descriptors = _hold_git_source_claims(source, stack, hold_git_directory=hold)
        require_no_removal_mark(source.resolve())
        yield tuple(sorted(descriptors.union(marks.values())))


class FolderPrefixes(Mapping[str, str]):
    """Read legacy caller prefixes from the current configuration."""

    @override
    def __getitem__(self, key: str) -> str:
        return _settings().text(f"prefixes.{key}")

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(key.removeprefix("prefixes.") for key in _settings().values() if key.startswith("prefixes."))

    @override
    def __len__(self) -> int:
        return len([key for key in _settings().values() if key.startswith("prefixes.")])


FOLDER_PREFIXES: Mapping[str, str] = FolderPrefixes()


@dataclass(frozen=True)
class InheritedTemporaryParent:
    """Use the caller's temporary parent."""


@dataclass(frozen=True)
class ExplicitBuildParent:
    """The path specifies the parent for a build folder."""
    path: Path


@dataclass(frozen=True)
class SystemTemporaryParent:
    """Use the short system temporary parent."""


@dataclass(frozen=True)
class UnitRunParent:
    """Use the director's session run root, else the unit root (unit_runs.new_run_root)."""


BuildFolderParent = InheritedTemporaryParent | ExplicitBuildParent | SystemTemporaryParent | UnitRunParent


@dataclass(frozen=True)
class UniqueBuildFolder:
    """The request holds the prefix and parent for a unique build folder."""
    prefix: str
    parent: BuildFolderParent = InheritedTemporaryParent()


@dataclass(frozen=True)
class _NoGateBootIdentity:
    """The gate has no boot identity to publish."""


@dataclass(frozen=True)
class _GateSuiteOwner:
    """Identify the process that requests a gate suite folder."""

    pid: int
    start: process_start.ProcessStart
    boot: str | _NoGateBootIdentity

    @classmethod
    def current(cls) -> _GateSuiteOwner:
        pid = os.getpid()
        start = process_start.process_start(pid)
        if sys.platform == "darwin":
            return cls(pid, start, _NoGateBootIdentity())
        try:
            return cls(pid, start, boot_identity())
        except (OSError, ValueError):
            return cls(pid, start, _NoGateBootIdentity())

    def publish(self, path: Path, directory: int, folder: os.stat_result) -> None:
        fields = _read_folder_lease(path, directory)
        fields.update(pid=self.pid, device=folder.st_dev, inode=folder.st_ino)
        if isinstance(self.start, process_start.Started):
            fields["process_start"] = self.start.start
        if isinstance(self.boot, str):
            fields["boot_id"] = self.boot
        _publish_lease(path, directory, fields)


@final
@dataclass(frozen=True)
class GateSuiteFolder(UniqueBuildFolder):
    """Read the owner identity before allocating a gate suite folder."""

    owner: _GateSuiteOwner = field(default_factory=_GateSuiteOwner.current, init=False)


@final
@dataclass(frozen=True)
class TestRunFolder(UniqueBuildFolder):
    """Allocate the private folder for a direct test run."""

    prefix: str = field(default="r", init=False)


@dataclass(frozen=True)
class StableOwnerFolder:
    """The request holds the name, parent, and mode for an owner folder."""
    name: str
    parent: BuildFolderParent
    mode: int = 0o777


@dataclass(frozen=True)
class NewWorktreeBranch:
    """Create the named branch from its start point."""
    name: str
    start_point: str


@dataclass(frozen=True)
class ExistingWorktreeBranch:
    """Use an existing branch without resetting it."""
    name: str


@dataclass(frozen=True)
class DetachedWorktreeCommit:
    """Create a detached worktree with a Git lock from the start."""
    commit: str
    lock_reason: str


@dataclass(frozen=True)
class LinkedEditableRepository:
    """Create a persistent linked worktree at the exact caller path."""
    path: Path
    source: Path
    branch: NewWorktreeBranch | ExistingWorktreeBranch | DetachedWorktreeCommit
    allow_empty: bool = False


@dataclass(frozen=True)
class RemoteEditableRepository:
    """Clone a remote ref at the exact caller path with the requested depth."""
    path: Path
    url: str
    ref: str
    depth: int


EditableRepositoryRequest = LinkedEditableRepository | RemoteEditableRepository


def inherited_temporary_parent() -> Path:
    """Read the caller's current temporary parent."""
    if inherited := os.environ.get("TMPDIR"):
        return Path(inherited)
    import tempfile

    return Path(tempfile.gettempdir())


def configured_gate_root() -> Path:
    """Return the configured root for gate temporary folders."""
    return Path(_settings().text("roots.gate"))


_gate_publication_root: ContextVar[Path | None] = ContextVar("gate_publication_root", default=None)


@contextmanager
def use_gate_publication_root(root: Path) -> Generator[None]:
    """Use the selected gate boundary for all operations below it."""
    token = _gate_publication_root.set(root)
    try:
        yield
    finally:
        _gate_publication_root.reset(token)


def gate_root_for(path: Path) -> Path | None:
    root = _gate_publication_root.get()
    if root is None or path == root or not path.is_relative_to(root):
        return None
    module = os.environ.get(GATE_MODULE_TEMP_DIR)
    if module and Path(module).is_relative_to(root) and path != Path(module) and path.is_relative_to(module):
        return None
    return root


def configured_target_gate_root(target: str, *, settings: ConfigRead | None = None) -> Path:
    """Read the gate root for the build target by its exact key."""
    from scripts.lib import conf

    return (settings or _settings()).value(
        f"roots.gate.{target}", Path, recover_invalid=False, host_override=conf.HostOverride.IGNORED)


def _mac_gate_test_runs_root(path: Path) -> Path | None:
    """Select the separate Mac Linux root for a test-runs path."""
    if TEST_RUNS_NAME not in path.parts or path.is_relative_to(build_root().resolve()):
        return None
    with suppress(Unusable):
        settings = _settings()
        if "roots.gate.mac-linux" not in settings.keys():
            return None
        root = configured_target_gate_root("mac-linux", settings=settings).resolve()
        if path.is_relative_to(root / TEST_RUNS_NAME):
            return root
    return None


def _standalone_gate_root(path: Path, *, configured: bool = False) -> Path | None:
    """Select a gate boundary for a suite or its recovery folder."""
    if path.name.startswith(("g-", "t-", "gate-recovery-")):
        return gate_module_boundary(path, configured=configured)
    return None


def _parent(parent: BuildFolderParent) -> Path:
    if isinstance(parent, InheritedTemporaryParent):
        return inherited_temporary_parent()
    if isinstance(parent, SystemTemporaryParent):
        return Path(_settings().text("roots.system"))
    if isinstance(parent, UnitRunParent):
        from scripts.lib import unit_runs

        return unit_runs.new_run_root()
    return parent.path


BuildFolderKind = Literal["temporary", "gate", "standing", "editable", "main", "mirror", "target",
                          "scratch", "legacy-unique", "legacy-stable", "tool", "copy", "fixed-repository"]


@dataclass(frozen=True)
class CopyCheckout:
    """The checkout holds the source repository and required commit for a numbered copy."""
    source: Path
    commit: str


class CopySourceBusy(BlockingIOError):
    """The source lock prevents creation of a numbered copy checkout."""


@dataclass(frozen=True)
class NoCopyCheckout:
    """The folder does not contain a numbered copy checkout."""


@dataclass(frozen=True, kw_only=True)
class BuildFolderSpec:
    """The specification holds the folder kind, parent, name parts, and checkout source."""
    kind: BuildFolderKind
    parent: Path
    suffix_length: int
    repository: str = ""
    owner: str = ""
    purpose: str = ""
    number: int = 0
    suffix: str = ""
    showrunner: str = ""
    unit: str = ""
    work: str = ""
    # The process the lease names; 0 names the allocating process.
    owner_pid: int = 0
    copy_checkout: CopyCheckout | NoCopyCheckout = NoCopyCheckout()
    machine: str = ""


_host_folder_settings: ContextVar[tuple[ConfigRead, str | None] | None] = ContextVar(
    "host_folder_settings", default=None)


def _settings() -> ConfigRead:
    from scripts.lib import conf

    host = _host_folder_settings.get()
    return host[0] if host is not None else conf.read_or_repository("build_folders")


@contextmanager
def keep_host_folder_settings() -> Generator[None]:
    """Keep the host folder policy while the queue reads command settings."""
    token = _host_folder_settings.set((_settings(), os.environ.get("CONF_DIR")))
    try:
        yield
    finally:
        _host_folder_settings.reset(token)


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
BuildFolderRequest = UniqueBuildFolder | StableOwnerFolder | EditableRepositoryRequest | MainOutput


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
_DECIMAL_NAME = re.compile(r"[0-9]+")
_HIDDEN_REMOVAL = re.compile(r"\.removing-[0-9]+-[0-9a-f]{16}")
_RENAME_NOREPLACE = 1
_RENAME_EXCL = 4
_unit_lock_claims: set[tuple[int, Path]] = set()
_unit_lock_claims_guard = Lock()
_shared_folder_claims: ContextVar[Mapping[Path, int]] = ContextVar("shared_folder_claims", default={})


def _unit_name(unit: str) -> str:
    if unit in ("main", "ci"):
        raise InvalidFolderForm(f"{unit!r} is a reserved unit name")
    return _form_name(unit)


def _short_name(name: str) -> str:
    if _DECIMAL_NAME.fullmatch(name):
        raise InvalidFolderForm("a short name must contain a character other than a digit")
    return _form_name(name)


def _folder_number(number: int) -> str:
    if isinstance(number, bool) or number < 1:
        raise InvalidFolderForm("a folder number must be a positive integer")
    try:
        return f"{number:d}"
    except ValueError as error:
        raise InvalidFolderForm("the folder number is too large") from error


def _parse_number(name: str) -> int:
    if not _DECIMAL_NAME.fullmatch(name) or name.startswith("0"):
        raise InvalidFolderForm("a folder number must use decimal digits without a leading zero")
    return int(name)


_selected_build_root: ContextVar[Path | UseConfiguredValue] = ContextVar(
    "selected_build_root", default=UseConfiguredValue.CURRENT)
# Gate fixtures can replace the environment after the module starts.
_publication_inherited_run = os.environ.get(GATE_MODULE_TEMP_DIR) or os.environ.get(TEST_RUN_FOLDER_ENV)


class LiveBuildRootInTest(AssertionError):
    """A test fixture configuration gives the live build root."""


def _template_build_root() -> str:
    """Read the repository build root for this host."""
    from scripts.lib import conf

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


def _private_test_folders(root: Path) -> list[Path]:
    """The folders in the root that only this test run uses: its run folders and its gate module folder."""
    run = active_test_run_folder()
    module = os.environ.get(GATE_MODULE_TEMP_DIR)
    folders = [run, Path(module) if module else None, started_test_run_folder()]
    return [folder for folder in folders if folder is not None and folder != root and folder.is_relative_to(root)]


def _owns_test_run_folder(folder: Path, root: Path, running_starts: Callable[[], dict[int, str]]) -> bool:
    try:
        with build_folder_lock.open_folder_parent(folder, root, create=False) as directory:
            lease = _read_folder_lease(folder, directory)
            pid = lease.get("pid")
            start = lease.get("process_start")
            if not (lease.get("test_run") is True and lease.get("released") is False
                    and type(pid) is int and isinstance(start, str) and bool(start)
                    and stat.S_ISDIR(os.stat(folder.name, dir_fd=directory, follow_symlinks=False).st_mode)
                    and running_starts().get(pid) == start):
                return False
            descriptor = build_folder_lock.open_lock(folder, directory, create=False)
            try:
                return (not build_folder_lock.take_lock(descriptor, fcntl.LOCK_EX, build_folder_lock.NO_WAIT)
                        and build_folder_lock.lock_current(folder, directory, descriptor))
            finally:
                os.close(descriptor)
    except (OSError, ValueError):
        return False


@contextmanager
def use_build_root(root: Path) -> Generator[None]:
    """Use the same build root for the allocation and its consumer."""
    token = _selected_build_root.set(root)
    try:
        yield
    finally:
        _selected_build_root.reset(token)


_held_build_root: ContextVar[tuple[Path, int] | None] = ContextVar("held_build_root", default=None)


@contextmanager
def hold_checked_build_root(root: Path, descriptor: int) -> Generator[None]:
    """Use the checked descriptor for claims and output allocation."""
    token = _held_build_root.set((root, descriptor))
    try:
        yield
    finally:
        _held_build_root.reset(token)


@final
@dataclass(frozen=True)
class PerUnitBuildFolders:
    """Use numbered build copies for each unit."""


@final
@dataclass(frozen=True)
class FixedRepositoryBuildFolders:
    """Use one build folder for each repository on this machine."""

    machine: str


_PER_UNIT_BUILD_FOLDERS = PerUnitBuildFolders()


class InvalidFixedBuildRoot(InvalidFolderForm):
    """The configured root cannot hold fixed checkouts."""


_CI_ADMISSION_DIRECTORY = re.compile(r"build-admission-ci-[0-9]+-")


def _entry_exists(path: Path) -> bool:
    try:
        _ = path.lstat()
    except FileNotFoundError:
        return False
    return True


def _fixed_path_is_within(path: Path, parent: Path) -> bool:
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


def publication_keys(names: Iterable[PublicationName]) -> frozenset[PublicationKey]:
    """Return keys with the volume's naming rules."""
    return frozenset(_publication_name(name).key for name in names)


def _publication_workspace() -> Path:
    return Path(_settings().text("roots.workspace")).expanduser().resolve()


def _cleanup_workspace() -> Path | None:
    workspace = _settings().value("roots.workspace", str, default="")
    return Path(workspace).expanduser().resolve() if workspace else None


def publication_names(paths: Iterable[Path], *, build: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
                      workspace: Path | UseConfiguredValue | None = UseConfiguredValue.CURRENT
                      ) -> tuple[PublicationName, ...]:
    """Select names in the configured workspace and build roots."""
    output_root = (build_root() if isinstance(build, UseConfiguredValue) else build).resolve()
    source_root = _publication_workspace() if isinstance(workspace, UseConfiguredValue) else workspace
    roots = (output_root,) if source_root is None else (output_root, source_root.resolve())
    run = _publication_test_run()
    names: dict[PublicationName, None] = {}
    for path in paths:
        absolute = path.absolute()
        resolved = absolute.resolve()
        for root in roots:
            if run is not None and absolute.is_relative_to(run) and run.is_relative_to(root):
                # A live root above the test run is not a root of the test.
                continue
            if absolute.is_relative_to(root) and absolute != root:
                names[PublicationName(root, absolute)] = None
            if resolved.is_relative_to(root) and resolved != root:
                names[PublicationName(root, resolved)] = None
    return tuple(names)


def checkout_publication_names(checkout: Path, *outputs: Path,
                               verify_assignments: bool = False) -> tuple[PublicationName, ...]:
    """Include a checkout, its corresponding output and its current target."""
    workspace = _publication_workspace()
    build = build_root().resolve()
    path = checkout.absolute()
    source = path.resolve()
    protection = _output_folder_protection()
    names = [path, *outputs, *protection.recorded_output_names(path, verify_assignments=verify_assignments)]
    if path != source:
        names.extend(protection.recorded_output_names(source, verify_assignments=verify_assignments))
    for location in dict.fromkeys((path, source)):
        if location.is_relative_to(workspace) and location != workspace:
            names.append(build / location.relative_to(workspace))
    return publication_names(names, build=build, workspace=workspace)


@contextmanager
def hold_checkout_publication(*checkouts: Path) -> Generator[None]:
    """Hold each checkout and its assigned output before changing either."""
    names = tuple(dict.fromkeys(name for checkout in checkouts for name in checkout_publication_names(checkout)))
    with hold_publication_names(names):
        current = tuple(dict.fromkeys(name for checkout in checkouts for name in checkout_publication_names(checkout)))
        if current != names:
            raise ValueError("a checkout's output changed during publication lock acquisition")
        yield


def hold_path_changes(paths: Iterable[Path], *,
                      extra: Iterable[PublicationName] = ()) -> AbstractContextManager[PublicationHold]:
    """Hold changed names in the configured roots."""
    names = (*path_change_names(paths), *extra)
    return hold_publication_names(names, extend=True) if names else nullcontext(EmptyPublicationHold())


def path_change_names(paths: Iterable[Path], *, build: Path | None = None,
                      gate: Path | None = None) -> tuple[PublicationName, ...]:
    """Select the prefix for each changed name without following its leaf."""
    absolute = (path.absolute() for path in paths)
    candidates = (candidate for path in absolute for candidate in (path, path.parent.resolve() / path.name))
    return _path_change_names(candidates, build=build, gate=gate)


def _path_change_names(paths: Iterable[Path], *, build: Path | None,
                       gate: Path | None) -> tuple[PublicationName, ...]:
    checked_build = build_root().resolve() if build is None else build
    configured = _build_root_for_run(_configured_build_root(UseConfiguredValue.CURRENT)).resolve()
    if checked_build.is_relative_to(configured):
        checked_build = configured
    managed = tuple(root for root in dict.fromkeys((
        checked_build, _cleanup_workspace(),
    )) if root is not None)
    extra = _configured_change_roots()
    run = _publication_test_run()
    names: dict[PublicationName, None] = {}
    for path in paths:
        gate_root = gate_root_for(path) or gate
        if gate_root is not None and _gate_publication_home.get() is not None and path.is_relative_to(gate_root):
            matches = [gate_root] if path != gate_root else []
        else:
            matches = [root for root in managed if path != root and path.is_relative_to(root)]
        if run is not None and path.is_relative_to(run):
            # A live root above the test run is not a root of the test.
            matches = [root for root in matches if not run.is_relative_to(root)]
        if not matches:
            roots = extra if gate_root is None else (gate_root, *extra)
            if path not in (*managed, *roots):
                matches = [root for root in roots if path.is_relative_to(root)][:1]
            if run is not None and path.is_relative_to(run):
                matches = [root for root in matches if not run.is_relative_to(root)]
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


def _publication_name(name: PublicationName, *, allow_leaf_mount: bool = False) -> VerifiedPublicationName:
    root, path = name.root, name.path
    if (not root.is_absolute() or path == root or not path.is_relative_to(root)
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
        mount = _removal_mount(directory)
        guest = _guest_removal_root.get()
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
            child_mount = _removal_mount(child)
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


_host_publication_state: ContextVar[bool] = ContextVar("host_publication_state", default=False)
_fixture_publication_root: ContextVar[Path | None] = ContextVar("fixture_publication_root", default=None)
_gate_publication_home: ContextVar[Path | None] = ContextVar("gate_publication_home", default=None)
_box_publication_home: ContextVar[Path | None] = ContextVar("box_publication_home", default=None)


@contextmanager
def use_box_publication_home(home: Path) -> Generator[None]:
    """Keep a gate box's host record in the box account home."""
    token = _box_publication_home.set(home.resolve())
    try:
        yield
    finally:
        _box_publication_home.reset(token)

_MAC_LINUX_HOST_HOME = "MAC_LINUX_GUEST_HOME"


@contextmanager
def use_guest_publication_home(home: Path) -> Generator[None]:
    """Select the host lock directory for the bound gate tree."""
    from scripts.lib import conf

    home = home.resolve()
    guest = _guest_removal_root.get()
    if not isinstance(guest, GuestRemovalRoot):
        yield
        return
    configuration = home / ".claude/config/build_folders.conf"
    settings = conf.read(configuration) if configuration.is_file() else _settings()
    root = configured_target_gate_root("mac-linux", settings=settings)
    build_text = settings.text("roots.build")
    build = home / build_text.removeprefix("~/") if build_text.startswith("~/") else Path(build_text)
    root = root.resolve()
    build = build.resolve()
    if root.is_relative_to(build):
        root = build
    if not guest.path.is_relative_to(root):
        raise RemovalTreeChanged(f"{guest.path}: the guest gate is outside the host gate root")
    token = _gate_publication_home.set(home)
    previous = os.environ.get(_MAC_LINUX_HOST_HOME)
    os.environ[_MAC_LINUX_HOST_HOME] = str(home)
    try:
        with use_gate_publication_root(root):
            yield
    finally:
        _gate_publication_home.reset(token)
        if previous is None:
            _ = os.environ.pop(_MAC_LINUX_HOST_HOME, None)
        else:
            os.environ[_MAC_LINUX_HOST_HOME] = previous


def inherited_guest_publication_home() -> AbstractContextManager[None]:
    """Use the host home supplied by the guest suite."""
    home = os.environ.get(_MAC_LINUX_HOST_HOME)
    return use_guest_publication_home(Path(home)) if home else nullcontext()


_GUEST_RUNNER_VARIABLES = (_MAC_LINUX_HOST_HOME, "GUEST_REMOVAL_ROOT", "GUEST_REMOVAL_IDENTITY", "GUEST_REMOVAL_HOST_ROOT")


@contextmanager
def without_guest_runner_state() -> Generator[None]:
    """Keep the guest runner's host home, gate root and removal root from test code and the gates that a test starts."""
    tokens = (_gate_publication_home.set(None), _gate_publication_root.set(None),
              _guest_removal_root.set(NoGuestRemovalRoot.UNSET))
    previous = {name: os.environ.pop(name) for name in _GUEST_RUNNER_VARIABLES if name in os.environ}
    try:
        yield
    finally:
        home, root, guest = tokens
        _guest_removal_root.reset(guest)
        _gate_publication_root.reset(root)
        _gate_publication_home.reset(home)
        os.environ.update(previous)


@contextmanager
def host_publications() -> Generator[None]:
    """Use the host namespace for gate folders that host cleanup can move."""
    token = _host_publication_state.set(True)
    try:
        yield
    finally:
        _host_publication_state.reset(token)


def test_run_publications(parent: Path, active: Path | None) -> AbstractContextManager[None]:
    """Use the host namespace for a first test run folder on a live root, so host movers see its holds."""
    run = _publication_test_run()
    # A folder inside the test run belongs to the test, not to the host.
    inside_run = run is not None and parent.resolve().is_relative_to(run)
    if active is not None or inside_run or _private_publication_tree(parent) is not None:
        return nullcontext()
    return host_publications()


@contextmanager
def fixture_publications(root: Path) -> Generator[None]:
    """Keep the roots of a private fixture in its test namespace."""
    token = _fixture_publication_root.set(root)
    try:
        yield
    finally:
        _fixture_publication_root.reset(token)


def _private_publication_tree(fixture: Path) -> Path | None:
    """Find the outer private directory of a temporary fixture."""
    temporary = {Path(path).resolve() for path in ("/tmp", "/var/tmp")}
    temporary.update(parent for parent in fixture.parents if parent.name in (TEST_RUNS_NAME, GATE_TEST_RUNS_NAME))
    # Read the host kernel: a test that mocks sys.platform still runs on this host.
    kernel = os.uname().sysname
    points: tuple[Path, ...] = ()
    if kernel == "Linux":
        with suppress(OSError, ValueError):
            points = _linux_mount_points()
    if kernel == "Linux" and temporary.isdisjoint(fixture.parents):
        with suppress(OSError, ValueError):
            temporary.update(mount.point for mount in linux_mounts() if mount.filesystem == b"tmpfs")
    tree = None
    for parent in (fixture, *fixture.parents):
        if not any(base in parent.parents for base in temporary):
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
            if tree in _linux_mount_points():
                return tree
    return tree.parent


def _publication_root_in_fixture(root: Path, tree: Path, run: Path | None) -> bool:
    if root.is_relative_to(tree):
        if root != tree:
            # A sandbox can bind a fixture folder at its own path; a bind of another tree is refused.
            _ = _publication_name(PublicationName(tree, root), allow_leaf_mount=_bound_at_own_path(root))
            if os.uname().sysname == "Darwin" and any(point != tree and _fixed_path_is_within(point, tree)
                                               and _fixed_path_is_within(root, point) for point in _mac_mount_points()):
                raise ValueError(f"{root}: the publication root crosses a fixture mount")
        return True
    if os.uname().sysname != "Linux" or run != tree or root == Path("/"):
        return False
    # The removal sandbox mounts fixture directories at absolute system paths.
    projected = tree / root.relative_to("/")
    try:
        name = _publication_name(PublicationName(tree, projected))
        identity = root.stat()
    except (OSError, ValueError):
        return False
    return name.ancestor == projected and (name.device, name.inode) == (identity.st_dev, identity.st_ino)


def _bound_at_own_path(path: Path) -> bool:
    """Tell if the mount at a Linux path shows the same folder of its parent mount."""
    if os.uname().sysname != "Linux":
        return False
    try:
        mounts = linux_mounts()
    except (OSError, ValueError):
        return False
    leaf = next((mount for mount in reversed(mounts) if mount.point == path), None)
    parent = max((mount for mount in mounts if mount.point != path and path.is_relative_to(mount.point)),
                 key=lambda mount: (len(mount.point.parts), mount.mount_id), default=None)
    if leaf is None or parent is None:
        return False
    return leaf.device == parent.device and leaf.root == parent.root / path.relative_to(parent.point)


def _publication_test_run() -> Path | None:
    marker = os.environ.get(GATE_MODULE_TEMP_DIR)
    run = Path(marker) if marker else active_test_run_folder()
    run = run or (Path(_publication_inherited_run) if _publication_inherited_run else None)
    return run.resolve() if run is not None else None


def _key_paths(keys: Iterable[PublicationKey]) -> tuple[Path, ...]:
    return tuple(key.root.joinpath(*key.components) for key in keys)


def _in_live_test_runs(paths: Collection[Path]) -> bool:
    """Tell if every name is a test-runs folder below the live build root, or a direct child of one."""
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

    return all(run_level(path) for path in paths)


def _publication_state(roots: Collection[Path], *, paths: Collection[Path] = ()) -> Path:
    """Select the lock namespace for the roots.

    Names in the shared test-runs folders use the account state, as the sweep that removes them does.
    """
    host = _publication_digest((socket.gethostname(),))
    if _host_publication_state.get():
        # Gate folders that host cleanup can move share the host namespace.
        host_home = _gate_publication_home.get() or _box_publication_home.get()
        if host_home is None:
            host_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        return host_home / ".local/state/build-publication" / host
    run = _publication_test_run()
    if (fixture_root := _fixture_publication_root.get()) is not None:
        if run is None or not fixture_root.is_relative_to(run):
            raise ValueError(f"{fixture_root}: the fixture is outside the test run")
        return run / "build-publication" / host / _publication_digest(("fixture", str(fixture_root)))
    config = os.environ.get("CONF_DIR")
    fixture = Path(config).resolve() if config else None
    config_tree = _private_publication_tree(fixture) if fixture is not None and fixture.is_dir() else None
    run_tree = _private_publication_tree(run) if run is not None else None
    if config_tree is None and run_tree is None:
        return _account_publication_state(host, roots, test_runs=_in_live_test_runs(paths))
    distinct_roots = set(roots)
    if config_tree is not None and fixture is not None and all(
            _publication_root_in_fixture(root, config_tree, run) for root in distinct_roots):
        _ = _publication_root_in_fixture(fixture, _tree_anchor(config_tree), None)
        # Use the same case state when a child loses its run marker.
        identity = fixture.stat()
        scope = _publication_digest((str(fixture), str(identity.st_dev), str(identity.st_ino)))
        return fixture / FIXTURE_PUBLICATION_DIR / host / scope
    # Roots outside the case but inside the run use the run state.
    if run is not None and run_tree is not None and all(
            _publication_root_in_fixture(root, run_tree, run) for root in distinct_roots):
        if any(root.is_relative_to(run_tree) for root in distinct_roots):
            _ = _publication_root_in_fixture(run, _tree_anchor(run_tree), None)
        scope = fixture if fixture is not None else Path.home().resolve()
        return run / FIXTURE_PUBLICATION_DIR / host / _publication_digest((str(scope),))
    trees = [tree for tree in (config_tree, run_tree) if tree is not None]
    if any(_publication_root_in_fixture(root, tree, run) for root in distinct_roots for tree in trees):
        raise LiveBuildRootInTest("publication cannot mix private fixture roots and account roots")
    return _account_publication_state(host, roots, test_runs=_in_live_test_runs(paths))


def _account_publication_state(host: str, roots: Collection[Path] = (), *, test_runs: bool = False) -> Path:
    """Refuse the account state in a test, except for names in the shared test-runs folders."""
    from scripts.lib.python_startup.sitecustomize import within_test_limit

    if test_runs:
        # The sweep that removes these names uses the account state, whatever HOME a fixture sets.
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve() / ".local/state/build-publication" / host
    home = os.environ.get("HOME")
    if not home or (active_test_run_folder() is not None or _publication_inherited_run
            or os.environ.get(GATE_MODULE_TEMP_DIR) or os.environ.get(TEST_LIVE_BUILD_ROOT_ENV)
            or os.environ.get(GATE_MODULE_FOLDER_ENV)
            or within_test_limit()):
        named = ", ".join(sorted({str(root) for root in roots}))
        raise LiveBuildRootInTest(f"publication requires a private test run or fixture configuration: {named}")
    account_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if Path(home).resolve() != account_home:
        raise LiveBuildRootInTest("publication requires private state when HOME differs from the process account home")
    return account_home / ".local/state/build-publication" / host


def _publication_digest(parts: Sequence[str]) -> str:
    return sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


@final
class PublicationNameHeld(BlockingIOError):
    def __init__(self, key: PublicationKey) -> None:
        super().__init__(f"{key.root.joinpath(*key.components)}: the staff publication name is held")
        self.key = key


@contextmanager
def _publication_lock(state: Path, path: Path, *, exclusive: bool, wait: bool,
                      busy: BlockingIOError, create: bool) -> Generator[int | None]:
    with ExitStack() as held:
        try:
            directory = held.enter_context(build_folder_lock.open_folder_parent(path, state, create=create))
            descriptor = build_folder_lock.open_lock(path, directory, create=create)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        _ = held.callback(os.close, descriptor)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        timing = _probe_timing(wait=True) if wait else build_folder_lock.NO_WAIT
        if not build_folder_lock.take_lock(descriptor, mode, timing):
            raise busy
        current = os.stat(path.name + ".lock", dir_fd=directory, follow_symlinks=False)
        if not os.path.samestat(os.fstat(descriptor), current):
            raise ValueError("a staff publication lock changed")
        yield descriptor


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
        mount = max((item for item in linux_mounts() if root.is_relative_to(item.point)),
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


class _PublicationRootMode(Enum):
    BIND = "bind"
    CHECK = "check"
    VERIFY_BOUND = "verify bound"


def _check_publication_roots(state: Path, names: Collection[VerifiedPublicationName], *,
                             mode: _PublicationRootMode) -> None:
    roots = {name.key.root: (name.root_device, name.root_inode) for name in names}
    path = state / "roots.json"
    bind = mode is _PublicationRootMode.BIND
    lock = (_publication_lock(state, state / "roots", exclusive=True, wait=bind, create=bind,
                             busy=BlockingIOError("the staff publication root record is held"))
            if mode is not _PublicationRootMode.VERIFY_BOUND else nullcontext())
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
                if mode is not _PublicationRootMode.VERIFY_BOUND:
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
            if mode is _PublicationRootMode.VERIFY_BOUND:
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
        if bind and changed:
            atomic_file.write_locked_atomic(path, json.dumps(fields, sort_keys=True), mode=0o600)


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


_publication_hold: ContextVar[PublicationHold | None] = ContextVar("publication_hold", default=None)


def held_publication_descriptors() -> tuple[int, ...]:
    """Return the prefix descriptors for a child that changes a held name."""
    hold = _publication_hold.get()
    return () if hold is None else hold.descriptors


def git_read_only(arguments: tuple[str, ...]) -> bool:
    """Recognize commands that only read Git state."""
    if arguments[:2] == ("worktree", "list"):
        return True
    if arguments[:1] == ("--git-dir",):
        arguments = arguments[2:]
    return bool(arguments) and (arguments[0] in {
        "check-ref-format", "for-each-ref", "log", "ls-files", "ls-tree", "merge-base", "rev-parse",
    } or arguments[0] == "config" and "--get" in arguments)


def _joined_publication_hold(outer: PublicationHold, inner: PublicationHold) -> PublicationHold:
    # The borrowed hold keeps its own namespace for journals.
    locked = inner if isinstance(inner, LockedPublicationHold) else outer
    if not isinstance(locked, LockedPublicationHold):
        return EmptyPublicationHold()
    return LockedPublicationHold(outer.keys | inner.keys, locked.state, (*outer.descriptors, *inner.descriptors))


@contextmanager
def borrow_publication_hold(hold: PublicationHold | None) -> Generator[None]:
    """Use a caller's open hold while its owner has set it aside."""
    if hold is None:
        yield
        return
    outer = _publication_hold.get()
    combined = hold if outer is None else _joined_publication_hold(outer, hold)
    token = _publication_hold.set(combined)
    try:
        yield
    finally:
        _publication_hold.reset(token)


@contextmanager
def child_publication_descriptors(paths: Iterable[Path], descriptors: Iterable[int] = (), *,
                                  repository: Path | None = None,
                                  retained: PublicationHold | None = None,
                                  git_changes: Iterable[Path] | None = None,
                                  read_git: bool = False) -> Generator[tuple[int, ...]]:
    """Hold the names until the child exits. Pass the holds to the child."""
    def git_checkout() -> git_files.Checkout | None:
        if repository is not None:
            with suppress(git_files.NotACheckout):
                return git_files.locate(repository)
        return None

    checkout = git_checkout()
    stores = (checkout.git_dir, checkout.common_dir) if checkout is not None else ()
    changes = (*paths, *(stores if git_changes is None else git_changes))
    reads = path_change_names(stores) if read_git else ()
    names = path_change_names(changes) if changes else ()
    with (borrow_publication_hold(retained),
          hold_publication_names(names, shared=reads, extend=True) if names or reads else nullcontext()):
        current = git_checkout()
        if (checkout != current or checkout is not None and current is not None
                and (not os.path.samestat(checkout.git_dir_status, current.git_dir_status)
                     or not os.path.samestat(checkout.common_dir_status, current.common_dir_status))):
            raise ValueError(f"{repository}: the Git checkout changed before the child could start")
        yield tuple(dict.fromkeys((*descriptors, *held_publication_descriptors())))


@contextmanager
def checked_git_child(repository: Path, paths: Iterable[Path], descriptors: Iterable[int] = (), *,
                      retained: PublicationHold | None = None,
                      git_changes: Iterable[Path] | None = None,
                      read_git: bool = False) -> Generator[tuple[git_files.GitChildPaths | None, tuple[int, ...]]]:
    """Open the Git directories that the child will use."""
    try:
        checkout = git_files.locate(repository)
    except git_files.NotACheckout:
        with child_publication_descriptors(paths, descriptors, retained=retained) as held:
            yield None, held
        return
    with (child_publication_descriptors(paths, descriptors, repository=repository, retained=retained,
                                        git_changes=git_changes, read_git=read_git) as held,
          git_files.hold_checkout(checkout.toplevel) as opened):
        if (not os.path.samestat(checkout.git_dir_status, os.fstat(opened.registration))
                or not os.path.samestat(checkout.common_dir_status, os.fstat(opened.common))):
            raise ValueError(f"{repository}: the Git directories changed before the child could start")
        child = opened.child_paths()
        with child.checked():
            yield child, tuple(dict.fromkeys((*held, *opened.descriptors)))


@contextmanager
def independent_publications() -> Generator[None]:
    """Keep the current descriptors while a caller takes separate holds."""
    token = _publication_hold.set(None)
    try:
        yield
    finally:
        _publication_hold.reset(token)


def _publication_lock_path(state: Path, key: PublicationKey) -> Path:
    return state / "prefixes" / _publication_digest((str(key.root), *key.components))


def _exclusive_publication_lock(descriptor: int) -> bool:
    if sys.platform == "linux":
        for line in Path(f"/proc/self/fdinfo/{descriptor}").read_text().splitlines():
            if line.startswith("lock:") and line.split()[2:5] == ["FLOCK", "ADVISORY", "WRITE"]:
                return True
        return False
    if sys.platform == "darwin":
        # The publication code releases its flock only by closing the descriptor.
        was_locked = 0x4000  # Darwin FWASLOCKED
        if not fcntl.fcntl(descriptor, fcntl.F_GETFL) & was_locked:
            return False
        layout = struct.Struct("=qqihh")  # Darwin struct flock
        query = layout.pack(0, 0, 0, fcntl.F_RDLCK, os.SEEK_SET)
        result = fcntl.fcntl(descriptor, fcntl.F_GETLK, query)
        return layout.unpack(result) == (0, 0, -1, fcntl.F_WRLCK, os.SEEK_SET)
    return False


def _inherited_publication_lock(state: Path, key: PublicationKey,
                                descriptors: Mapping[tuple[int, int], list[int]]) -> int | None:
    lock = _publication_lock_path(state, key)
    try:
        with build_folder_lock.open_folder_parent(lock, state, create=False) as directory:
            info = os.stat(lock.name + ".lock", dir_fd=directory, follow_symlinks=False)
            for descriptor in descriptors.get((info.st_dev, info.st_ino), ()):
                if (_exclusive_publication_lock(descriptor)
                        and build_folder_lock.lock_current(lock, directory, descriptor)):
                    return descriptor
    except FileNotFoundError:
        pass
    return None


def inherited_publication_hold(paths: Iterable[Path], descriptors: Iterable[int]) -> PublicationHold:
    """Check the inherited exclusive locks that cover these paths."""
    try:
        return _checked_inherited_publication_hold(tuple(paths), descriptors)
    except CommandPublicationRefused:
        raise
    except (OSError, ValueError, OverflowError) as error:
        raise CommandPublicationRefused(str(error)) from error


def _checked_inherited_publication_hold(paths: tuple[Path, ...], descriptors: Iterable[int]) -> PublicationHold:
    if not paths:
        return EmptyPublicationHold()
    checkout = paths[0]
    candidates: dict[tuple[int, int], list[int]] = {}
    directories: list[os.stat_result] = []
    for descriptor in descriptors:
        if descriptor < 3:
            continue
        try:
            info = os.fstat(descriptor)
        except OSError as error:
            raise CommandPublicationRefused("a command lease descriptor is closed") from error
        if stat.S_ISREG(info.st_mode):
            candidates.setdefault((info.st_dev, info.st_ino), []).append(descriptor)
        elif stat.S_ISDIR(info.st_mode):
            directories.append(info)
    names = {name: _publication_name(name) for name in path_change_names(paths)}
    state = _publication_state(tuple(name.root for name in names), paths=tuple(name.path for name in names)) if names else None
    if state is not None:
        if state.resolve(strict=True) != state:
            raise CommandPublicationRefused(f"{state}: the publication state must identify a private directory")
        _check_publication_roots(state, names.values(), mode=_PublicationRootMode.VERIFY_BOUND)
    if directories or names:
        checkout_info = checkout.stat(follow_symlinks=False)
        if not any(os.path.samestat(checkout_info, info) for info in directories):
            raise CommandPublicationRefused(f"{checkout}: the inherited publication checkout changed")
    if state is None:
        return EmptyPublicationHold()
    held: dict[PublicationKey, int] = {}
    for key in frozenset(name.key for name in names.values()):
        for length in range(len(key.components), 0, -1):
            parent = PublicationKey(key.root, key.components[:length])
            if parent in held:
                break
            descriptor = _inherited_publication_lock(state, parent, candidates)
            if descriptor is not None:
                held[parent] = descriptor
                break
    _recheck_publication_names(names)
    if not held:
        return EmptyPublicationHold()
    return LockedPublicationHold(frozenset(held), state, tuple(dict.fromkeys(held.values())))


def _recheck_publication_names(names: Mapping[PublicationName, VerifiedPublicationName]) -> None:
    for name, previous in names.items():
        if _publication_name(name) != previous:
            raise ValueError(f"{name.path}: the publication name changed during lock acquisition")


@contextmanager
def pin_publication_checkout(checkout: Path, *outputs: Path) -> Generator[int]:
    """Keep the checked checkout directory open for the receiver."""
    with ExitStack() as opened:
        try:
            descriptor = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            _ = opened.callback(os.close, descriptor)
            names = {name: _publication_name(name) for name in path_change_names((checkout, *outputs))}
            if names:
                _check_publication_roots(_publication_state(tuple(name.root for name in names),
                                                            paths=tuple(name.path for name in names)), names.values(),
                                         mode=_PublicationRootMode.BIND)
                _recheck_publication_names(names)
            if not os.path.samestat(checkout.stat(follow_symlinks=False), os.fstat(descriptor)):
                raise ValueError(f"{checkout}: the publication checkout changed")
        except (OSError, ValueError) as error:
            raise CommandPublicationRefused(str(error)) from error
        yield descriptor


@contextmanager
def hold_publication_names(names: Collection[PublicationName], *, wait: bool = False,
                           borrow: bool = True, extend: bool = False,
                           shared: Collection[PublicationName] = (), check_only: bool = False
                           ) -> Generator[PublicationHold]:
    """Hold changed names exclusively. Check mode creates no locks or records."""
    requested = (*names, *shared)
    state = (_publication_state(tuple(name.root for name in requested), paths=tuple(name.path for name in requested))
             if requested else None)
    if state is not None:
        # Create the namespace before checking ancestors it can create.
        if not check_only:
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if state.resolve(strict=not check_only) != state:
            raise ValueError(f"{state}: the publication state must identify a private directory")
    verified = {name: _publication_name(name) for name in requested}
    keys = frozenset(name.key for name in verified.values())
    exclusive = frozenset(verified[name].key for name in names)
    outer = _publication_hold.get() if borrow and not check_only else None
    if outer is not None:
        missing = keys.difference(key for key in keys if outer.covers(key))
        if missing and not extend:
            raise ValueError("the publication needs names outside its outer hold")
        if not missing:
            yield outer
            return
        # Never wait for another name while a caller holds a prefix.
        wait = False
        verified = {name: proof for name, proof in verified.items() if proof.key in missing}
        keys = missing
    if not keys:
        hold = EmptyPublicationHold()
        if check_only:
            yield hold
            return
        token = _publication_hold.set(hold)
        try:
            yield hold
        finally:
            _publication_hold.reset(token)
        return
    assert state is not None
    retained = outer if isinstance(outer, LockedPublicationHold) else None
    root_mode = _PublicationRootMode.CHECK if check_only else _PublicationRootMode.BIND
    _check_publication_roots(state, verified.values(), mode=root_mode)
    prefixes = {prefix for key in keys for prefix in _publication_ancestors(key)}
    with ExitStack() as held:
        descriptors = list(retained.descriptors) if retained is not None else []
        for key in sorted(prefixes, key=lambda prefix: (prefix.root, len(prefix.components), prefix.components)):
            lock = _publication_lock_path(state, key)
            descriptor = held.enter_context(_publication_lock(
                state, lock, exclusive=key in exclusive, wait=wait, busy=PublicationNameHeld(key), create=not check_only))
            if descriptor is not None:
                descriptors.append(descriptor)
        _recheck_publication_names(verified)
        if check_only:
            yield EmptyPublicationHold()
            return
        held_keys = exclusive | retained.keys if retained is not None else exclusive
        locked = LockedPublicationHold(held_keys, state, tuple(descriptors))
        token = _publication_hold.set(locked)
        try:
            yield locked
        finally:
            _publication_hold.reset(token)


@dataclass(frozen=True)
class PublicationReservation:
    """A durable operation that can still publish a protected location."""

    operation: UUID
    purpose: str
    names: tuple[PublicationKey, ...]
    destination: VerifiedPublicationName

    @property
    def protected_names(self) -> tuple[PublicationName, ...]:
        return tuple(PublicationName(key.root, key.root.joinpath(*key.components)) for key in self.names)

    def encode(self) -> str:
        return json.dumps({
            "purpose": self.purpose,
            "names": [[str(key.root), list(key.components)] for key in self.names],
            "destination": [str(self.destination.key.root), list(self.destination.key.components),
                            self.destination.root_device, self.destination.root_inode, self.destination.mount,
                            str(self.destination.ancestor), self.destination.device, self.destination.inode],
        }, sort_keys=True)


def _publication_key(value: object) -> PublicationKey:
    if isinstance(value, list):
        fields = cast(list[object], value)
        if len(fields) == 2:
            root, parts = fields
            if isinstance(root, str) and isinstance(parts, list) and Path(root).is_absolute():
                components = cast(list[object], parts)
                if components and all(isinstance(part, str) and part not in ("", ".", "..") and "/" not in part
                                      for part in components):
                    return PublicationKey(Path(root), tuple(cast(list[str], components)))
    raise ValueError("invalid staff publication name")


def _read_publication_journal(path: Path, directory: int) -> str:
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"{path}: invalid staff publication journal") from error
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"{path}: invalid staff publication journal")
        with os.fdopen(descriptor, encoding="utf-8", newline="", closefd=False) as source:
            return source.read()
    finally:
        os.close(descriptor)


def _read_publication_reservation(path: Path, directory: int) -> PublicationReservation:
    return _decode_publication_journal(path, _read_publication_journal(path, directory))


def _decode_publication_journal(path: Path, text: str) -> PublicationReservation:
    fields = cast(object, json.loads(text))
    if isinstance(fields, dict):
        record = cast(dict[str, object], fields)
        purpose, names, destination = (record.get(key) for key in ("purpose", "names", "destination"))
        if isinstance(purpose, str) and isinstance(names, list) and isinstance(destination, list):
            return _publication_reservation(path, purpose, cast(list[object], names), cast(list[object], destination))
    raise ValueError(f"{path}: invalid staff publication journal")


def _publication_reservation(path: Path, purpose: str, names: list[object],
                             destination: list[object]) -> PublicationReservation:
    match destination:
        case [root, parts, int() as root_device, int() as root_inode, str() as mount,
              str() as ancestor, int() as device, int() as inode]:
            key = _publication_key([root, parts])
            keys = tuple(_publication_key(name) for name in names)
            if keys and Path(ancestor).is_absolute():
                return PublicationReservation(UUID(path.stem), purpose, keys, VerifiedPublicationName(
                    key, root_device, root_inode, mount, Path(ancestor), device, inode))
        case _:
            pass
    raise ValueError(f"{path}: invalid staff publication journal")


def _publication_journal(state: Path, operation: UUID) -> Path:
    return state / "pending" / f"{operation}.json"


class _PublicationDirectoryChanged(ValueError):
    pass


def _require_current_pending_directory(folder: Path, directory: int) -> None:
    opened = os.fstat(directory)
    message = f"{folder}: the staff publication journal directory changed"
    try:
        current = folder.lstat()
    except OSError as error:
        raise _PublicationDirectoryChanged(message) from error
    if not os.path.samestat(current, opened):
        raise _PublicationDirectoryChanged(message)


@contextmanager
def _open_pending_directory(folder: Path, *, create: bool = False) -> Generator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        state = os.open(folder.parent, flags)
        try:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(folder.name, dir_fd=state)
            directory = os.open(folder.name, flags, dir_fd=state)
        finally:
            os.close(state)
    except OSError as error:
        if error.errno in (errno.ENOTDIR, errno.ELOOP):
            raise ValueError(f"{folder}: invalid staff publication journal directory") from error
        raise
    try:
        yield directory
    finally:
        os.close(directory)


def publication_proof(operation: UUID, purpose: str, destination: PublicationName,
                      names: Collection[PublicationName], *,
                      destination_is_managed: bool = True) -> PublicationReservation:
    """Verify the destination and find its outstanding journal on this host."""
    current = _publication_name(destination, allow_leaf_mount=not destination_is_managed)
    keys = {_publication_name(name).key for name in names}
    state = _publication_state(tuple(key.root for key in keys), paths=_key_paths(keys))
    path = _publication_journal(state, operation)
    with _open_pending_directory(path.parent) as directory:
        pending = _read_publication_reservation(path, directory)
        if keys != set(pending.names):
            raise ValueError("the staff publication journal does not cover every affected name")
        saved = pending.destination
        if (pending.purpose != purpose or current.key != saved.key or current.mount != saved.mount
                or (current.root_device, current.root_inode) != (saved.root_device, saved.root_inode)
                or (current.ancestor, current.device, current.inode) != (saved.ancestor, saved.device, saved.inode)):
            raise ValueError(f"{destination.path}: the staff publication proof changed")
        _require_current_pending_directory(path.parent, directory)
    return pending


def _read_pending_publications(folder: Path, directory: int) -> Iterator[PublicationReservation]:
    for name in os.listdir(directory):
        entry = folder / name
        if entry.suffix != ".json":
            continue
        with suppress(FileNotFoundError):
            yield _read_publication_reservation(entry, directory)


def _publication_ancestors(key: PublicationKey) -> Iterator[PublicationKey]:
    for length in range(1, len(key.components) + 1):
        yield PublicationKey(key.root, key.components[:length])


@dataclass(frozen=True)
class PendingPublicationIndex:
    entries: tuple[PublicationReservation, ...]
    exact: Mapping[PublicationKey, UUID]
    descendants: Mapping[PublicationKey, UUID]

    @classmethod
    def read(cls, folder: Path, directory: int) -> PendingPublicationIndex:
        entries = tuple(_read_pending_publications(folder, directory))
        exact: dict[PublicationKey, UUID] = {}
        descendants: dict[PublicationKey, UUID] = {}
        for pending in entries:
            for key in pending.names:
                exact[key] = pending.operation
                for parent in _publication_ancestors(key):
                    descendants[parent] = pending.operation
        return cls(entries, exact, descendants)

    def overlaps(self, key: PublicationKey) -> UUID | None:
        if (operation := self.descendants.get(key)) is not None:
            return operation
        for parent in _publication_ancestors(key):
            if (operation := self.exact.get(parent)) is not None:
                return operation
        return None


def _journal_identity(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


type _PendingGeneration = tuple[tuple[int, ...], tuple[tuple[str, tuple[int, ...]], ...]]


def _pending_generation(directory: int) -> _PendingGeneration:
    info = os.fstat(directory)
    with os.scandir(directory) as entries:
        journals = tuple(sorted((entry.name, _journal_identity(entry.stat(follow_symlinks=False)))
                                for entry in entries if entry.name.endswith(".json")))
    return _journal_identity(info), journals


_publication_indexes: OrderedDict[tuple[Path, _PendingGeneration], PendingPublicationIndex] = OrderedDict()
_publication_indexes_lock = Lock()


def _read_publication_index(folder: Path, directory: int) -> PendingPublicationIndex:
    generation = _pending_generation(directory)
    key = (folder, generation)
    with _publication_indexes_lock:
        index = _publication_indexes.get(key)
        if index is not None:
            _publication_indexes.move_to_end(key)
    if index is not None:
        _require_current_pending_directory(folder, directory)
        return index
    index = PendingPublicationIndex.read(folder, directory)
    current = _pending_generation(directory)
    with _publication_indexes_lock:
        _require_current_pending_directory(folder, directory)
        if current != generation:
            raise ValueError("the staff publication journals changed during indexing")
        _publication_indexes[key] = index
        _publication_indexes.move_to_end(key)
        if len(_publication_indexes) > 16:
            _ = _publication_indexes.popitem(last=False)
    return index


def _pending_directory_if_present(folder: Path, opened: ExitStack) -> int | None:
    try:
        return opened.enter_context(_open_pending_directory(folder))
    except FileNotFoundError:
        if os.path.lexists(folder):
            raise
        return None


def _publication_index(state: Path) -> PendingPublicationIndex:
    folder = state / "pending"
    with ExitStack() as opened:
        directory = _pending_directory_if_present(folder, opened)
        if directory is None:
            return PendingPublicationIndex((), {}, {})
        return _read_publication_index(folder, directory)


def pending_publication(purpose: str, names: Collection[PublicationName], *,
                        operation: UUID | None = None) -> PublicationReservation | None:
    """Find a journal by operation when the caller knows it."""
    roots = {_publication_name(name).key.root for name in names}
    hold = _publication_hold.get()
    if not roots and isinstance(hold, LockedPublicationHold):
        roots.update(key.root for key in hold.keys)
    state = _publication_state(roots)
    states = [state]
    if operation is not None and not roots:
        with suppress(LiveBuildRootInTest):
            account = _account_publication_state(_publication_digest((socket.gethostname(),)))
            if account != state:
                states.append(account)
    pending = None
    with ExitStack() as opened:
        directories: list[tuple[Path, int]] = []
        for candidate in states:
            folder = candidate / "pending"
            directory = _pending_directory_if_present(folder, opened)
            if directory is None:
                continue
            directories.append((folder, directory))
            if operation is None:
                entries = _read_publication_index(folder, directory).entries
                matches = [entry for entry in entries if entry.purpose == purpose]
                if len(matches) > 1:
                    raise ValueError("several staff publication journals match this request")
                if matches:
                    pending = matches[0]
                continue
            path = _publication_journal(candidate, operation)
            try:
                journal = _read_publication_reservation(path, directory)
            except FileNotFoundError:
                continue
            if journal.purpose != purpose:
                raise ValueError("the staff publication journal does not match the receipt")
            if pending is not None:
                raise ValueError("several staff publication journals match this operation")
            state, pending = candidate, journal
        if pending is not None and _publication_state(tuple(key.root for key in pending.names),
                                                      paths=_key_paths(pending.names)) != state:
            raise ValueError("the staff publication journal uses the wrong publication state")
        for folder, directory in directories:
            _require_current_pending_directory(folder, directory)
        return pending


def publication_removal_use(names: Collection[PublicationName]) -> str:
    """Check the indexed journals again after obtaining the removal leases."""
    keys = tuple(_publication_name(name).key for name in names)
    if not keys:
        return ""
    hold = _publication_hold.get()
    state = (hold.state if isinstance(hold, LockedPublicationHold) and all(map(hold.covers, keys))
             else _publication_state(tuple(key.root for key in keys), paths=_key_paths(keys)))
    index = _publication_index(state)
    for key in keys:
        if (operation := index.overlaps(key)) is not None:
            return f"staff publication {operation} remains unresolved"
    for pending in _output_folder_protection().managed_move_names():
        affected = _publication_name(pending).key
        if any(key.contains(affected) or affected.contains(key) for key in keys):
            return f"worktree move for {pending.path} remains unresolved"
    return ""


_parent_publication: ContextVar[frozenset[UUID]] = ContextVar("parent_publication", default=frozenset())


@contextmanager
def resume_publication(reservation: PublicationReservation) -> Generator[None]:
    """Allow a nested staff write under the existing durable reservation."""
    hold = _publication_hold.get()
    if not isinstance(hold, LockedPublicationHold) or not all(map(hold.covers, reservation.names)):
        raise ValueError("resuming staff publication requires a hold for every affected name")
    token = _parent_publication.set(_parent_publication.get() | {reservation.operation})
    try:
        yield
    finally:
        _parent_publication.reset(token)


def _create_publication_journal(path: Path, directory: int, text: str) -> None:
    import secrets

    for name in os.listdir(directory):
        match = atomic_file.TEMPORARY_NAME.fullmatch(name)
        if match is None or match.group("target") != path.name:
            continue
        pid = int(match.group("pid"))
        if pid <= 1:
            continue
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, OverflowError):
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
            except OSError as error:
                print(f"cannot remove abandoned staging file {path.with_name(name)}: {error}", file=sys.stderr)
        except PermissionError:
            pass
    temporary = f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            os.fchmod(output.fileno(), 0o600)
            _ = output.write(text)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        except FileExistsError as error:
            raise ValueError(f"staff publication {path.stem} already exists") from error
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
    os.fsync(directory)


def reserve_publication(operation: UUID, purpose: str, names: Collection[PublicationName],
                        destination: PublicationName, *, destination_is_managed: bool = True) -> PublicationReservation:
    """Save intent while the caller holds each affected name."""
    verified = _publication_name(destination, allow_leaf_mount=not destination_is_managed)
    keys = tuple(sorted({_publication_name(name).key for name in names}))
    hold = _publication_hold.get()
    if (not isinstance(hold, LockedPublicationHold) or not keys or (destination_is_managed and verified.key not in keys)
            or not all(map(hold.covers, keys))):
        raise ValueError("staff publication requires a hold for every affected name")
    path = _publication_journal(hold.state, operation)
    with _open_pending_directory(path.parent, create=True) as directory:
        pending_entries = _read_publication_index(path.parent, directory).entries
        for pending in pending_entries:
            if pending.purpose == purpose and pending.names == keys:
                _require_current_pending_directory(path.parent, directory)
                return pending
        for pending in pending_entries:
            if pending.operation in _parent_publication.get():
                continue
            if any(key.contains(old) or old.contains(key) for key in keys for old in pending.names):
                raise ValueError(f"staff publication {pending.operation} remains unresolved")
        pending = PublicationReservation(operation, purpose, keys, verified)
        _create_publication_journal(path, directory, pending.encode())
        try:
            _require_current_pending_directory(path.parent, directory)
        except _PublicationDirectoryChanged:
            os.unlink(path.name, dir_fd=directory)
            os.fsync(directory)
            raise
    return pending


def settle_publication(reservation: PublicationReservation) -> None:
    """Clear the journal only after the caller confirms the publication outcome."""
    hold = _publication_hold.get()
    if not isinstance(hold, LockedPublicationHold) or not all(map(hold.covers, reservation.names)):
        raise ValueError("settling staff publication requires a hold for every affected name")
    path = _publication_journal(hold.state, reservation.operation)
    with _open_pending_directory(path.parent) as directory:
        text = _read_publication_journal(path, directory)
        if _decode_publication_journal(path, text) != reservation:
            raise ValueError("the staff publication journal changed")
        _require_current_pending_directory(path.parent, directory)
        os.unlink(path.name, dir_fd=directory)
        os.fsync(directory)
        try:
            _require_current_pending_directory(path.parent, directory)
        except _PublicationDirectoryChanged:
            _create_publication_journal(path, directory, text)
            raise


class FixedCheckoutRegistration(Enum):
    """Select the staging name for a fixed checkout."""

    MAC_LINUX = "mac-linux-worktree"
    MAC_SMOKE = "mac-smoke-worktree"


@dataclass(frozen=True)
class FixedCheckoutSource:
    """The repository and staging name for a fixed checkout."""

    repository: Path
    registration: FixedCheckoutRegistration


@dataclass(frozen=True)
class FixedCheckoutNotRegistered:
    """The fixed folder has no checkout registration."""


@dataclass(frozen=True)
class FixedCheckoutRegistering:
    """The lease names a registration that started but did not finish."""

    source: FixedCheckoutSource
    common_dir: Path


@dataclass(frozen=True)
class FixedCheckoutIdentity:
    """The fixed checkout, its source, and its Git directory identities."""

    checkout: Path
    source: Path
    checkout_identity: CopyDirectoryIdentity
    common_dir: Path
    common_identity: CopyDirectoryIdentity
    git_dir: Path
    git_identity: CopyDirectoryIdentity

    @classmethod
    def from_fields(cls, fields: Mapping[str, object]) -> FixedCheckoutIdentity:
        identity = cls(
            _recorded_path(fields, "copy_path"), _recorded_path(fields, "source_path"),
            _recorded_directory(fields, "copy"), _recorded_path(fields, "common_directory"),
            _recorded_directory(fields, "common"), _recorded_path(fields, "git_directory"),
            _recorded_directory(fields, "git"),
        )
        if (any("\0" in str(path) for path in (identity.checkout, identity.source, identity.common_dir, identity.git_dir))
                or identity.lease_fields() != fields):
            raise ValueError("invalid fixed checkout identity")
        return identity

    def lease_fields(self) -> dict[str, object]:
        return {
            "copy_path": str(self.checkout), "source_path": str(self.source),
            "copy_device": self.checkout_identity.device, "copy_inode": self.checkout_identity.inode,
            "common_directory": str(self.common_dir),
            "common_device": self.common_identity.device, "common_inode": self.common_identity.inode,
            "git_directory": str(self.git_dir),
            "git_device": self.git_identity.device, "git_inode": self.git_identity.inode,
        }


@dataclass(frozen=True)
class FixedCheckoutRegistered:
    """The lease records the identity of the linked checkout."""

    identity: FixedCheckoutIdentity


FixedCheckoutRegistrationState = FixedCheckoutNotRegistered | FixedCheckoutRegistering | FixedCheckoutRegistered
_FIXED_CHECKOUT_NOT_REGISTERED = FixedCheckoutNotRegistered()


def fixed_lease_registration(path: Path, lease: Mapping[str, object]) -> FixedCheckoutRegistrationState:
    """Read the lease registration state, including old source records."""
    record = lease.get("registration")
    if "registration" not in lease:
        if "source" not in lease:
            return FixedCheckoutNotRegistered()
        legacy = lease["source"]
        if isinstance(legacy, dict):
            return _registered_fixed_checkout(path, cast(dict[str, object], legacy))
    elif "source" not in lease and isinstance(record, dict):
        fields = cast(dict[str, object], record)
        match fields:
            case {"state": "not-registered"} if len(fields) == 1:
                return FixedCheckoutNotRegistered()
            case {"state": "registered", "source": identity} if len(fields) == 2 and isinstance(identity, dict):
                return _registered_fixed_checkout(path, cast(dict[str, object], identity))
            case {"state": "registering", "repository": str() as repository,
                  "common_dir": str() as common, "staging": str() as staging} if len(fields) == 4:
                if ("\0" not in repository and "\0" not in common
                        and Path(repository).is_absolute() and Path(common).is_absolute()
                        and staging in (FixedCheckoutRegistration.MAC_LINUX.value, FixedCheckoutRegistration.MAC_SMOKE.value)):
                    source = FixedCheckoutSource(Path(repository), FixedCheckoutRegistration(staging))
                    return FixedCheckoutRegistering(source, Path(common))
            case _:
                pass
    raise InvalidFixedBuildRoot(f"{lease_path(path)}: invalid fixed checkout registration state")


def _registered_fixed_checkout(path: Path, fields: Mapping[str, object]) -> FixedCheckoutRegistered:
    try:
        return FixedCheckoutRegistered(FixedCheckoutIdentity.from_fields(fields))
    except ValueError as error:
        raise InvalidFixedBuildRoot(f"{lease_path(path)}: invalid fixed checkout source identity: {error}") from error


def _set_fixed_lease_registration(
    lease: dict[str, object], registration: FixedCheckoutRegistrationState,
) -> None:
    _ = lease.pop("source", None)
    match registration:
        case FixedCheckoutNotRegistered():
            lease["registration"] = {"state": "not-registered"}
        case FixedCheckoutRegistering(source, common_dir):
            lease["registration"] = {"state": "registering", "repository": str(source.repository),
                                     "common_dir": str(common_dir), "staging": source.registration.value}
        case FixedCheckoutRegistered(identity):
            lease["registration"] = {"state": "registered", "source": identity.lease_fields()}


@dataclass(frozen=True)
class FixedRegistrationLeftover:
    """An entry that prevents a new fixed checkout registration."""

    kind: Literal[".git entry", "staging folder", "worktree registration", "registration start mark", "temporary file"]
    path: Path


@dataclass(frozen=True)
class FixedRegistrationReadFailure:
    """The scan could not inspect a registration path."""

    path: Path
    reason: str


FixedRegistrationFinding = FixedRegistrationLeftover | FixedRegistrationReadFailure


class IncompleteFixedRegistration(InvalidFixedBuildRoot):
    """The fixed checkout has registration files that require review."""

    def __init__(self, checkout: Path, source: Path, findings: Sequence[FixedRegistrationFinding]) -> None:
        command = shlex.join(("git", "-C", str(source), "worktree", "list", "--porcelain"))
        super().__init__("\n".join((
            f"{checkout}: incomplete fixed checkout registration",
            *(f"  {entry.kind}: {entry.path}" if isinstance(entry, FixedRegistrationLeftover)
              else f"  Cannot read {entry.path}: {entry.reason}" for entry in findings),
            "A person must decide what to keep. Inspect the registrations with this command.",
            command,
        )))


def _fixed_checkout_can_use_allocator(path: Path) -> bool:
    try:
        lease = folder_lease_fields(path)
        if (lease.get("machine") != path.name or lease.get("repository") != path.parent.name
                or "last_use" in lease):
            return False
        registration = fixed_lease_registration(path, lease)
        if isinstance(registration, FixedCheckoutRegistering):
            # The allocator reports this mark while it holds the folder lock.
            return True
        if isinstance(registration, FixedCheckoutNotRegistered):
            return False
        checkout = git_files.at(path)
        identity = CopyDirectoryIdentity.from_stat(checkout.common_dir_status)
        _ = _copy_git_checkout(path, checkout.common_dir, identity)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _fixed_placement_scratch_paths() -> list[Path]:
    """List scratch roots that do not come from the checkout settings."""
    from scripts.build_targets import target_config

    paths = [
        Path("/tmp/claude"), Path(os.environ.get("SESSION_FORMER_ROOT") or "/tmp/claude/session"),
        target_config.ssh_target_state_directory("mac") / "fetched", target_config.build_targets_state_root(),
        Path(os.environ.get("NOTIFIER_STATE_DIR") or Path.home() / ".local/state/notifier"),
        Path(DEFAULT_GATE_STATE_DIR),
    ]
    for name in ("SCRATCH_ROOT", "SCRATCH_COPIES_ROOT", "GATE_STATE_DIR"):
        if value := os.environ.get(name):
            paths.append(Path(value))
    if value := os.environ.get("SCRATCH_ROOT"):
        paths.extend(Path(value).parent / name for name in ("unit", "delegate"))
    return paths


def _check_fixed_build_root(root: Path, settings: ConfigRead, *, allow_managed_checkout: bool = False,
                            checked_root: Path | Literal["check-all-ancestors"] = "check-all-ancestors") -> Path:
    """Check the placement before fixed checkouts can use the root."""
    if not root.is_absolute():
        raise InvalidFixedBuildRoot(f"{root}: the fixed build root must be absolute")
    try:
        canonical = root.resolve()
        run = active_test_run_folder() if "CONF_DIR" in os.environ else None
        private_root = run / "build" if run is not None else None
        if (private_root is not None and (root != canonical or (root != private_root
                and (checked_root != private_root or not root.is_relative_to(private_root))))):
            private_root = None
        cwd = os.getcwd()
        cargo_home = os.environ.get("CARGO_HOME") or str(Path.home() / ".cargo")
        for key, output in cargo_target_config.cargo_folder_settings([], cwd, os.environ).items():
            try:
                target = (Path(cargo_target_config.cargo_build_folder(output, [], cwd, cargo_home))
                          if key == "build-dir" else (output.base / output.value).resolve())
            except cargo_target_config.NoCargoManifest:
                continue
            if (_fixed_path_is_within(canonical, target)
                    and not (private_root is not None and _fixed_path_is_within(private_root.parent, target))):
                raise InvalidFixedBuildRoot(f"{root}: the fixed build root is inside a Cargo target directory ({target})")
        for ancestor in (canonical, *canonical.parents):
            check_ancestor = private_root is None or ancestor.is_relative_to(private_root)
            if check_ancestor and (_fixed_path_is_within(ancestor, ancestor.parent / "target")
                                   or _entry_exists(ancestor / ".rustc_info.json")):
                raise InvalidFixedBuildRoot(f"{root}: the fixed build root is inside a Cargo target directory ({ancestor})")
            if (check_ancestor and _entry_exists(ancestor / ".git")
                    and not (allow_managed_checkout and ancestor == canonical
                             and _fixed_checkout_can_use_allocator(canonical))):
                raise InvalidFixedBuildRoot(f"{root}: the fixed build root is inside a Git checkout ({ancestor})")
            if _CI_ADMISSION_DIRECTORY.match(ancestor.name) or ancestor.name == "typecheck-venv":
                raise InvalidFixedBuildRoot(f"{root}: the fixed build root is inside a scratch root ({ancestor})")

        configured_roots: list[Path] = []
        session = os.environ.get("SESSION_TEMP_ROOT") or settings.value("roots.session", str, default="")
        if session:
            configured_roots.append(Path(session))
        for key in ("roots.scratch", "roots.copies", "roots.temporary", "roots.gate", "roots.workspace"):
            if value := settings.value(key, str, default=""):
                configured_roots.append(Path(os.path.expandvars(
                    value.replace("${TMPDIR}", str(inherited_temporary_parent())))))
        for location in (*_fixed_placement_scratch_paths(), *configured_roots):
            scratch = location.expanduser().resolve()
            if (_fixed_path_is_within(canonical, scratch)
                    and not (private_root is not None and _fixed_path_is_within(private_root.parent, scratch))):
                raise InvalidFixedBuildRoot(f"{root}: the fixed build root is inside a scratch root ({scratch})")
        for location in configured_roots:
            scratch = location.expanduser().resolve()
            if _fixed_path_is_within(scratch, canonical):
                raise InvalidFixedBuildRoot(f"{root}: the fixed build root contains a scratch root ({scratch})")
    except (OSError, RuntimeError) as error:
        raise InvalidFixedBuildRoot(f"{root}: cannot verify the fixed build root: {error}") from error
    return canonical


def _configured_build_root(settings: ConfigRead | UseConfiguredValue) -> Path:
    """Read the build root before test isolation."""
    if isinstance(settings, UseConfiguredValue):
        root = _selected_build_root.get()
        if isinstance(root, Path):
            return root
        settings = _settings()
    return Path(settings.text("roots.build")).expanduser()


def _build_root_for_run(configured_root: Path) -> Path:
    """Use the private build root when the test configuration resolves to the live root."""
    if ("CONF_DIR" in os.environ and (run := active_test_run_folder()) is not None
            and configured_root.resolve() == (live := live_build_root())):
        private = run / "build"
        resolved = private.resolve()
        if resolved == live or not path_within(resolved, run):
            raise LiveBuildRootInTest(f"{private}: cannot use {resolved} as the private build root")
        return private
    return configured_root


def build_root(*, settings: ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
               form: PerUnitBuildFolders | FixedRepositoryBuildFolders = _PER_UNIT_BUILD_FOLDERS) -> Path:
    """Read the build root. Check placement for the fixed layout."""
    if isinstance(form, PerUnitBuildFolders):
        return _build_root_for_run(_configured_build_root(settings))
    if isinstance(settings, UseConfiguredValue):
        root = _selected_build_root.get()
        if isinstance(root, Path):
            return _check_fixed_build_root(_build_root_for_run(root), _settings())
        settings = _settings()
    try:
        configured = settings.text("roots.build", recover_invalid=False)
    except (RuntimeError, Unusable) as error:
        raise InvalidFixedBuildRoot(f"roots.build: {error}") from error
    root = _build_root_for_run(Path(configured).expanduser())
    return _check_fixed_build_root(root, settings)


def build_folder_form(machine: str, *, settings: ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                      ) -> PerUnitBuildFolders | FixedRepositoryBuildFolders:
    """Read the build folder form for the named machine."""
    _ = _form_name(machine)
    if isinstance(settings, UseConfiguredValue):
        settings = _settings()
    key = f"forms.build.{machine}"
    try:
        value = settings.value(key, str, default="", recover_invalid=False, host_override=HostOverride.IGNORED)
    except Unusable as error:
        raise InvalidFolderForm(str(error)) from error
    match value:
        case "per-unit":
            return _PER_UNIT_BUILD_FOLDERS
        case "per-repository":
            return FixedRepositoryBuildFolders(machine)
        case "":
            raise InvalidFolderForm(f"{key}: the build folder form is missing")
        case _:
            raise InvalidFolderForm(f"{key}: unknown build folder form {value!r}")


def _guard_live_root_in_test() -> bool:
    return "CONF_DIR" in os.environ and (bool(os.environ.get(TEST_LIVE_BUILD_ROOT_ENV))
                                        or active_test_run_folder() is not None)


def _root_for_paths(*paths: Path) -> Path:
    """Check the paths against the live root and return the effective root for claims."""
    if _guard_live_root_in_test():
        live = live_build_root()
        private = _private_test_folders(live)
        # Read the live ancestry once per check. A process can lose an ancestor between calls.
        running_starts = cache(process_start.running_ancestor_starts)

        @cache
        def owns_folder(folder: Path) -> bool:
            return _owns_test_run_folder(folder, live, running_starts)

        for path in paths:
            resolved = path.resolve()
            if ((Path(os.path.abspath(path)).is_relative_to(live) or resolved.is_relative_to(live))
                    and not any(resolved.is_relative_to(folder) for folder in private)
                    and not any(owns_folder(folder) for folder in (resolved, *resolved.parents)
                                if folder != live and folder.is_relative_to(live))):
                raise LiveBuildRootInTest(f"{path}: the test uses the live build root {live}. "
                                          + "Give the fixture a private build root.")
    return _build_root_for_run(_configured_build_root(UseConfiguredValue.CURRENT)).resolve()


def repo_word(repository: Path) -> str:
    """Read the origin and apply the configured repository alias."""
    return word_from_checkout(repository)


def _rust_checkouts(rust: Path) -> list[Path]:
    """List the folders in ~/rust that hold a Git folder; a missing ~/rust gives none."""
    try:
        entries = sorted(rust.iterdir())
    except OSError:
        return []
    return [entry for entry in entries if not entry.is_symlink() and (entry / ".git").is_dir()]


def verified_main_checkouts() -> dict[str, Path]:
    """Read the repo words and registered main checkouts on this host."""
    prefix = "main_checkout."
    settings = _settings()
    keys: set[str] = set()
    for key in settings.keys():
        if not key.startswith(prefix):
            continue
        word = key.removeprefix(prefix).partition(".")[0]
        if not word or key != key.lower():
            print(f"warning: {settings.source}: invalid main checkout key {key!r}", file=sys.stderr)
            continue
        keys.add(prefix + word)
    configured = settings.values(*sorted(keys)) if keys else {}
    # A repo word with no key for this host has its main checkout at ~/rust/<word>.
    rust = Path.home() / "rust"
    sources = {entry.name: str(entry) for entry in _rust_checkouts(rust)}
    sources["claude"] = str(Path.home() / ".claude")
    sources.update((key.removeprefix(prefix), value)
                   for key, value in configured.items() if value)
    verified: dict[str, Path] = {}
    for word, value in sources.items():
        try:
            source = Path(value).expanduser()
            if not source.is_absolute() or source.is_symlink() or not (source / ".git").is_dir():
                continue
            checkout = git_files.at(source)
            if checkout.git_dir != checkout.common_dir:
                continue
            registration = subprocess.run(
                ["git", "-C", str(checkout.toplevel), "worktree", "list", "--porcelain", "-z"],
                check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                env=checkout_git_environment(), timeout=repository_git_timeout(),
            )
            first, _, fields = registration.stdout.partition("\0")
            if (first == f"worktree {checkout.toplevel}" and fields.startswith("HEAD ")
                    and repo_word(checkout.toplevel) == word):
                verified[word] = checkout.toplevel
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            continue
    return verified


def worktree_path(repo: str, unit: str, short_name: str) -> Path:
    """Return the source path for a named worktree."""
    root = Path(_settings().text("roots.workspace")).expanduser()
    return root / _form_name(repo) / _unit_name(unit) / _short_name(short_name)


def output_path(repo: str, unit: str, short_name: str) -> Path:
    """Return the build output path for a named worktree."""
    return unit_folder(repo, unit) / _short_name(short_name)


def main_output_path(repo: str) -> Path:
    """Return the build output path for the main checkout."""
    return build_root() / _form_name(repo) / "main"


def _ci_folder(repo: str) -> Path:
    return build_root() / _form_name(repo) / "ci"


def ci_path(repo: str, number: int) -> Path:
    """Return the path for a numbered CI runner."""
    return _ci_folder(repo) / _folder_number(number)


def ci_folders(repo: str) -> list[tuple[int, Path]]:
    """List existing CI runner folders in runner number order."""
    parent = _ci_folder(repo)
    try:
        numbers = copy_numbers(parent)
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [(number, parent / _folder_number(number)) for number in sorted(numbers) if numbers[number]]


def copy_path(repo: str, unit: str, number: int) -> Path:
    """Return the path for a numbered test copy."""
    return unit_folder(repo, unit) / _folder_number(number)


def unit_folder(repo: str, unit: str, *, root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT) -> Path:
    """Return the parent of the unit's build outputs and copies."""
    base = root if isinstance(root, Path) else build_root()
    return base / _form_name(repo) / _unit_name(unit)


@contextmanager
def unit_allocation_lock(folder: Path, *, exclusive: bool, root: Path | None = None,
                         create: bool = True, require_existing: bool = False) -> Generator[None]:
    """Reserve the unit name after its output folder moves or is removed."""
    root = build_root() if root is None else root
    lock = root / _UNIT_LOCKS / folder.relative_to(root)
    claim = (os.getpid(), root.resolve() / lock.relative_to(root))
    blocked = f"{folder}: the unit allocation lock is held. Rerun when idle"
    with _unit_lock_claims_guard:
        if claim in _unit_lock_claims:
            raise BlockingIOError(blocked)
        _unit_lock_claims.add(claim)
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        with build_folder_lock.hold_named_lock(lock, root, mode=mode, create=create, allocation_check=allocation_parent_current,
                busy=BlockingIOError(blocked),
                changed=ValueError(f"{folder}: the unit lock changed. Rerun when idle")) as descriptor:
            if descriptor is None and require_existing:
                raise FileNotFoundError(f"{folder}: no unit allocation lock")
            yield
    finally:
        with _unit_lock_claims_guard:
            _unit_lock_claims.remove(claim)


def _resolve_form_path(path: Path) -> Path:
    """Resolve links and permit paths for folders that do not exist yet."""
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        return path.resolve()


class BuildFolderClaimHeld(BlockingIOError):
    """A build folder claim prevents access."""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path: Path = path


def _parent_lease_lock(path: Path, root: Path, *, publish: bool, create: bool) -> AbstractContextManager[int | None]:
    # A parent lease can change whether a nested temporary folder is a claim candidate.
    return build_folder_lock.hold_named_lock(root / _CLAIM_LOCKS / path.name / ".nested-claims", root,
        mode=fcntl.LOCK_EX if publish else fcntl.LOCK_SH, create=create,
        busy=BuildFolderClaimHeld(path, "the nested build folder claim lock is held"),
        changed=BuildFolderClaimHeld(path, "the nested build folder claim lock changed"),
        timing=_probe_timing(wait=True) if publish else build_folder_lock.NO_WAIT)


@contextmanager
def build_folder_claim_lock(path: Path, root: Path, *, exclusive: bool, create: bool = True,
                            checked_parent: AuthorizedRemovalParent | None = None) -> Generator[int | None]:
    """Lock the name outside the folder so removal cannot release the lock."""
    relative = path.relative_to(root)
    lock = root / _CLAIM_LOCKS / relative
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    with ExitStack() as locks:
        pinned = _held_build_root.get()
        if checked_parent is None and pinned is not None and root == pinned[0]:
            checked_parent = locks.enter_context(
                authorized_removal_parent(root / _CLAIM_LOCKS, area=RemovalArea.UNIT_LOCKS))
        parts = relative.parts
        if len(parts) > 2 and parts[0] != TEST_RUNS_NAME and not excluded_build_root_child(parts[0]):
            unit = root.joinpath(*parts[:2])
            if unit not in _shared_folder_claims.get():
                _ = locks.enter_context(build_folder_claim_lock(unit, root, exclusive=False, create=create,
                                                               checked_parent=checked_parent))
        if (exclusive and path.parent.parent == root and is_temporary_build_folder(path, require_lease=False)
                and is_temporary_build_folder(path.parent, require_lease=False)):
            _ = locks.enter_context(_parent_lease_lock(path.parent, root, publish=False, create=create))
        if checked_parent is None:
            yield locks.enter_context(build_folder_lock.hold_named_lock(lock, root, mode=mode, create=create,
                busy=BuildFolderClaimHeld(path, "the build folder claim lock is held"),
                changed=BuildFolderClaimHeld(path, "the build folder claim lock changed")))
        else:
            yield locks.enter_context(_hold_checked_build_claim(path, lock, checked_parent, mode, create=create))


@contextmanager
def _hold_checked_build_claim(path: Path, lock: Path, authority: AuthorizedRemovalParent, mode: int, *,
                              create: bool) -> Generator[int | None]:
    """Open the claim from the held build root."""
    if authority.root != authority.build_root:
        raise RemovalTreeChanged(f"{path}: the build claim root is not held")
    with ExitStack() as opened:
        parent = replace(authority, path=authority.root, directory=authority.root_descriptor)
        try:
            for component in lock.parent.relative_to(parent.path).parts:
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(component, dir_fd=parent.directory)
                parent = opened.enter_context(parent.open_child(component, parent.check_entry(component)))
            descriptor = build_folder_lock.open_lock(lock, parent.directory, create=create)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        _ = opened.callback(os.close, descriptor)
        if not build_folder_lock.take_lock(descriptor, mode, build_folder_lock.NO_WAIT):
            raise BuildFolderClaimHeld(path, "the build folder claim lock is held")
        if not os.path.samestat(os.fstat(descriptor), parent.check_entry(lock.name + ".lock")):
            raise BuildFolderClaimHeld(path, "the build folder claim lock changed")
        yield descriptor


def _claim_locations(path: Path, root: Path) -> set[Path]:
    return {location for location in (Path(os.path.abspath(path)), path.resolve())
            if location.is_relative_to(root) and location != root}


@contextmanager
def build_folder_use(*paths: Path) -> Generator[tuple[int, ...]]:
    """Take shared claim locks for numbered copies and temporary folders that contain the paths."""
    root = _root_for_paths(*paths)
    folders: set[Path] = set()
    for path in paths:
        for location in _claim_locations(path, root):
            parts = location.relative_to(root).parts
            for depth in (1, 2):
                if len(parts) >= depth and _TEMPORARY_BUILD_NAME.fullmatch(parts[depth - 1]):
                    folders.add(root.joinpath(*parts[:depth]))
            if len(parts) >= 3:
                numbered = root.joinpath(*parts[:3])
                if isinstance(parse_resolved_form(numbered, root), BuildCopy):
                    folders.add(numbered)
    with _shared_claims(folders, root) as claims:
        yield claims


@contextmanager
def _shared_claims(folders: set[Path], root: Path, *,
                   checked_parent: AuthorizedRemovalParent | None = None) -> Generator[tuple[int, ...]]:
    if not folders:
        yield ()
        return
    with ExitStack() as stack:
        claims = dict(_shared_folder_claims.get())
        token = _shared_folder_claims.set(claims)
        try:
            for folder in sorted(folders.difference(claims)):
                descriptor = stack.enter_context(build_folder_claim_lock(folder, root, exclusive=False,
                                                                         checked_parent=checked_parent))
                assert descriptor is not None
                claims[folder] = descriptor
            yield tuple(claims[folder] for folder in sorted(folders))
        finally:
            _shared_folder_claims.reset(token)


@contextmanager
def build_folder_creation(path: Path, *, publish_lease: bool = False,
                          reserve_repository: bool = False,
                          checked_parent: AuthorizedRemovalParent | None = None) -> Generator[tuple[int, ...]]:
    """Hold claim locks before creation. Reserve a repository during a mirror transfer."""
    locations: set[Path]
    if checked_parent is None:
        root = _root_for_paths(path)
        locations = _claim_locations(path, root)
        repository = path.resolve()
    else:
        root = checked_parent.build_root
        repository = checked_parent.canonical(path)
        locations = {repository} if repository.is_relative_to(root) and repository != root else set()
    folders = {folder for location in locations for folder in (location, *location.parents)
               if folder.is_relative_to(root) and folder != root}
    with ExitStack() as locks:
        reserved: tuple[int, ...] = ()
        if reserve_repository and repository.parent == root:
            descriptor = locks.enter_context(build_folder_claim_lock(repository, root, exclusive=True,
                                                                     checked_parent=checked_parent))
            assert descriptor is not None
            reserved = (descriptor,)
            folders.remove(repository)
        claims = locks.enter_context(_shared_claims(folders, root, checked_parent=checked_parent))
        if publish_lease:
            for location in sorted(locations):
                if location.parent == root and is_temporary_build_folder(location, require_lease=False):
                    _ = locks.enter_context(_parent_lease_lock(location, root, publish=True, create=True))
        yield (*claims, *reserved)


def parse_form(path: Path) -> ParsedFolder:
    """Read the form or identify why the path has no verified form."""
    if metadata_folder_name(path.name) != path.name:
        return InvalidFolderComponents("the path names build folder metadata")
    root = build_root()
    try:
        resolved = _resolve_form_path(path)
        base = _resolve_form_path(root)
    except OSError as error:
        return UnverifiedFolderPath(error)
    except RuntimeError as error:
        return UnverifiedFolderPath(OSError(errno.ELOOP, str(error), str(path)))
    return parse_resolved_form(resolved, base)


def parse_resolved_form(path: Path, build_root: Path) -> ParsedFolder:
    """Read the folder form from a resolved path and build root."""
    if not path.is_relative_to(build_root):
        return OutsideFolderLayout()
    try:
        match path.relative_to(build_root).parts:
            case (repo, "main"):
                return MainOutput(_form_name(repo))
            case (repo, "ci", number):
                return CiOutput(_form_name(repo), _parse_number(number))
            case (repo, unit, name):
                _ = _form_name(repo)
                _ = _unit_name(unit)
                if _DECIMAL_NAME.fullmatch(name):
                    return BuildCopy(repo, unit, _parse_number(name))
                return WorktreeOutput(repo, unit, _short_name(name))
            case _:
                return InvalidFolderComponents("the path has the wrong number of components")
    except ValueError as error:
        return InvalidFolderComponents(str(error))


def worktree_removed(form: WorktreeOutput, workspace: Path) -> bool:
    """Check that the output's worktree is gone and its repository folder exists."""
    from scripts.lib import removal_guard

    repository = workspace / form.repo
    return (not form.unit.startswith(".") and removal_guard.is_real_directory(repository)
            and not os.path.lexists(repository / form.unit / form.short_name))


# The parents that hold test runs, as folder names.
TEST_RUNS_NAME = "test-runs"
GATE_TEST_RUNS_NAME = "gate-test-runs"


class TestRunPlacement(Enum):
    DIRECT = "use the checkout output"
    GATE = "use the build disk outside the checkout"


def test_runs_parent(checkout: Path, *, placement: TestRunPlacement = TestRunPlacement.DIRECT) -> Path:
    """Select the test parent for a modeled checkout or use the caller's temporary folder."""
    target = checkout / "target"
    output = None
    if isinstance(parse_form(checkout), BuildCopy):
        if placement is TestRunPlacement.GATE or not target.is_symlink():
            output = target
    elif (placement is TestRunPlacement.DIRECT and not target.is_symlink()
          and _is_fixed_test_checkout(checkout.absolute(), build_root().resolve())):
        # A fixed checkout keeps its direct test runs in its own output, as a numbered copy does.
        output = target
    elif target.is_symlink():
        with suppress(OSError, RuntimeError):
            linked_output = target.resolve(strict=True)
            if linked_output.is_dir() and isinstance(parse_form(linked_output), (WorktreeOutput, MainOutput)):
                output = linked_output
    if output is not None:
        if placement is TestRunPlacement.GATE:
            root = build_root().resolve()
            identity = (output.parent if output == target else output).resolve().relative_to(root)
            parent = root / TEST_RUNS_NAME / identity
            if parent.resolve() != parent:
                raise InvalidFolderForm(f"{parent}: a model gate folder must not use a link")
            return parent
        parent = output / TEST_RUNS_NAME
        if parent.is_symlink():
            raise InvalidFolderForm(f"{parent}: a model test folder must not be a link")
        return parent

    from scripts.lib import conf, unit_runs

    inherited = inherited_temporary_parent().resolve()
    temporary_root = _test_run_temporary_root(inherited)
    parent = temporary_root / (GATE_TEST_RUNS_NAME if placement is TestRunPlacement.GATE else TEST_RUNS_NAME)
    build = build_root().resolve()
    session = Path(os.environ.get("SESSION_TEMP_ROOT") or
                   conf.read_or_repository("build_folders").text("roots.session")).expanduser()
    protected = (
        build / TEST_RUNS_NAME,
        session.resolve(),
        Path(os.environ.get("SESSION_FORMER_ROOT") or "/tmp/claude/session").resolve(),
        unit_runs.RUN_ROOT.resolve(),
        unit_runs.FORMER_RUN_ROOT.resolve(),
    )
    resolved = parent.resolve()
    if inherited == build or any(folder.is_relative_to(root) for root in protected for folder in (inherited, resolved)):
        raise InvalidFolderForm(f"{checkout}: test runs from {inherited} require an assigned build output")
    return parent


def _test_run_temporary_root(inherited: Path) -> Path:
    """Find the shared temporary root of the direct and gate test parents."""
    if (str(inherited) == os.environ.get(TEST_RUN_FOLDER_ENV)
            and inherited.parent.name in (TEST_RUNS_NAME, GATE_TEST_RUNS_NAME)):
        return inherited.parent.parent
    return inherited


def _is_fixed_test_checkout(checkout: Path, base: Path) -> bool:
    """Check for a fixed checkout below the build root."""
    if checkout != checkout.resolve() or not _is_configured_fixed_build_folder(checkout, base):
        return False
    with suppress(InvalidFolderForm):
        return _form_name(checkout.parent.name) == checkout.parent.name
    return False


def checkout_gate_test_runs_parent(checkout: Path, root: Path, *, machine: str) -> Path:
    """Place the gate suites under a separate root with the checkout's identity."""
    base = build_root().resolve()
    resolved = checkout.resolve()
    fixed = checkout.name == machine and _is_fixed_test_checkout(checkout.absolute(), base)
    if not (fixed or isinstance(parse_resolved_form(resolved, base), BuildCopy)):
        raise InvalidFolderForm(f"{checkout}: the gate requires a numbered copy or a fixed repository folder")
    parent = root / TEST_RUNS_NAME / resolved.relative_to(base)
    if parent.resolve() != parent:
        raise InvalidFolderForm(f"{parent}: the gate parent must be an absolute path without links")
    return parent


def make_test_runs_parent(parent: Path) -> None:
    """Retry if pruning removes an ancestor during mkdir."""
    for attempt in range(3):
        try:
            if not parent.is_dir():
                gate = gate_module_boundary(parent)
                names = path_change_names((parent,), gate=gate)
                publication = host_publications() if any(name.root == gate for name in names) else nullcontext()
                with publication, hold_publication_names(names, extend=True):
                    if gate is None:
                        parent.mkdir(parents=True, exist_ok=True)
                    else:
                        with authorized_removal_parent(parent / ".gate-parent", root=gate, create=True):
                            pass
        except FileNotFoundError:
            if attempt == 2:
                raise
        else:
            return


def gate_parent_in_checkout(parent: Path) -> bool:
    """Check the gate parent or its first existing ancestor for a Git checkout."""
    resolved = parent.resolve()
    ancestor = next(path for path in (resolved, *resolved.parents) if path.is_dir())
    try:
        _ = git_files.locate(ancestor)
    except git_files.NotACheckout:
        return False
    return True


def repository_key_for(name: str, identity: str) -> str:
    """Append the configured identity hash to a readable repository name."""
    from hashlib import sha256

    return f"{name}-{sha256(os.fsencode(identity)).hexdigest()[:_settings().whole('names.repository_key_length')]}"


def repository_key(repository: Path) -> str:
    """Distinguish repositories with equal basenames using their canonical paths."""
    canonical = repository.resolve()
    return repository_key_for(canonical.name, str(canonical))


def _new_suffix(length: int, settings: ConfigRead) -> str:
    import secrets

    if length <= 0:
        raise ValueError("a unique build folder needs a suffix")
    characters = settings.text("names.suffix_characters")
    if not characters or any(not (char.isascii() and (char.isalnum() or char == "_")) for char in characters):
        raise ValueError("suffix characters must be ASCII letters, digits, or underscores")
    return "".join(secrets.choice(characters) for _ in range(length))


def build_folder_path(spec: BuildFolderSpec) -> Path:
    """Apply the configured name rule without creating a folder."""
    if spec.kind == "main":
        return spec.parent / _form_name(spec.repository) / "main"
    if spec.kind == "fixed-repository":
        return spec.parent / _form_name(spec.repository) / _form_name(spec.machine)
    settings = _settings()
    if spec.kind == "copy":
        return copy_path(spec.repository, spec.unit, spec.number)
    for component in (spec.repository, spec.owner, spec.purpose, spec.suffix, spec.showrunner, spec.unit, spec.work):
        _check_name(component)
    if spec.suffix_length < 0:
        raise ValueError("a suffix length cannot be negative")
    suffix = spec.suffix
    named = bool(spec.showrunner or spec.unit or spec.work)
    if named and not (spec.showrunner and spec.unit and spec.purpose):
        raise ValueError("a named build folder needs showrunner, unit, and purpose")
    if not suffix and ((named and not spec.work) or
                       (not named and spec.kind in ("temporary", "gate", "scratch", "legacy-unique"))):
        suffix = _new_suffix(spec.suffix_length, settings)
    if named:
        pattern = "{showrunner}-{unit}/{work}-{purpose}"
    elif spec.kind == "editable":
        pattern = settings.text("patterns.editable")
    elif spec.kind == "mirror":
        pattern = "{repository}/{owner}-s{number}"
    else:
        pattern = settings.text(f"patterns.{spec.kind}")
    for field, value in (("repository", spec.repository), ("owner", spec.owner), ("purpose", spec.purpose)):
        if "{" + field + "}" in pattern and not value and spec.kind != "legacy-unique":
            raise ValueError(f"{spec.kind} needs {field}")
    relative = pattern.format(
        repository=spec.repository, owner=spec.owner, purpose=spec.purpose, suffix=suffix, number=spec.number,
        showrunner=spec.showrunner, unit=spec.unit, work=spec.work or suffix)
    if not relative or Path(relative).is_absolute() or any(part in (".", "..") for part in relative.split("/")):
        raise ValueError("a build folder pattern must stay below its parent")
    path = spec.parent / relative
    if not path.is_relative_to(spec.parent) or path == spec.parent:
        raise ValueError("a build folder must stay below its parent")
    return path


_locks: dict[int, Path] = {}
_lock_owners: dict[int, Thread] = {}
_inherited_build_locks: ContextVar[tuple[int, ...]] = ContextVar('inherited_build_locks', default=())

def _probe_timing(*, wait: bool = True, settings: ConfigRead | None = None) -> build_folder_lock.ProbeTiming:
    settings = _settings() if settings is None else settings
    return build_folder_lock.ProbeTiming(settings.number("locks.probe_wait_seconds") if wait else 0.0,
                                        settings.number("locks.probe_retry_seconds"))


def _take_lock(descriptor: int, mode: int, *, wait: bool = True) -> bool:
    return build_folder_lock.take_lock(descriptor, mode, _probe_timing(wait=wait))


COPY_KEEP_ENV = "COPIES_KEEP_FILE"


def copy_keep_file(path: Path) -> Path:
    """Return the path where the child can record a reason to keep the copy."""
    return path.with_name(path.name + ".keep")


def _copy_is_kept(path: Path, directory: int | None = None) -> bool:
    marker = copy_keep_file(path)
    try:
        info = os.stat(marker if directory is None else marker.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 0


def _folder_is_kept(path: Path, directory: int | None = None, *,
                    layout: FixedFolderRemovalLayout | UseConfiguredValue = UseConfiguredValue.CURRENT) -> bool:
    if not _copy_is_kept(path, directory):
        return False
    if _DECIMAL_NAME.fullmatch(path.name) is not None:
        form = (parse_form(path) if isinstance(layout, UseConfiguredValue)
                else parse_resolved_form(layout.source, layout.rules.build))
        return isinstance(form, BuildCopy)
    try:
        fields = folder_lease_fields(path) if directory is None else _read_folder_lease(path, directory)
    except (OSError, ValueError):
        return False
    return fields.get("machine") == path.name and fields.get("repository") == path.parent.name


BuildFolderState = Literal["held", "free", "kept"]


def build_folder_state(path: Path) -> BuildFolderState:
    """Check the lock and the folder's keep file."""
    state = build_folder_lock.probe(path, path.parent, _probe_timing)
    if state == "free" and _folder_is_kept(path):
        return "kept"
    return state


def build_folder_lock_fd(path: Path) -> int:
    """Return the held descriptor for subprocess pass_fds."""
    return next(descriptor for descriptor, candidate in reversed(_locks.items()) if candidate == path)


def held_build_folder_descriptors() -> tuple[int, ...]:
    """Pass inherited locks and locks that this thread holds to child processes."""
    owner = current_thread()
    owned = (descriptor for descriptor, thread in _lock_owners.copy().items() if thread is owner)
    return (*_inherited_build_locks.get(), *owned)


def _register_build_lock(descriptor: int, path: Path) -> None:
    _locks[descriptor] = path
    _lock_owners[descriptor] = current_thread()


def _forget_build_lock(descriptor: int) -> None:
    _ = _lock_owners.pop(descriptor, None)
    _ = _locks.pop(descriptor, None)


@contextmanager
def inherit_build_lock(descriptor: int) -> Generator[None]:
    """Pass an inherited build lock to child processes."""
    token = _inherited_build_locks.set((*_inherited_build_locks.get(), descriptor))
    try:
        yield
    finally:
        _inherited_build_locks.reset(token)


def _release_build_folder(path: Path, *, descriptor: int | None = None) -> None:
    if descriptor is None:
        try:
            descriptor = build_folder_lock_fd(path)
        except StopIteration:
            return
    if _locks.get(descriptor) != path:
        return
    try:
        _forget_build_lock(descriptor)
    finally:
        # Closing preserves a child's inherited hold on the same lock.
        os.close(descriptor)


class MacFloorLeaseFile(Enum):
    GROUP = ".floor-group"
    WAITERS = ".floor-waiters"


def _mac_floor_lease_path(mirror: Path, kind: MacFloorLeaseFile) -> Path:
    from scripts.mac_test import floor_claims

    lease = floor_claims.mirror_lock_path(mirror)
    return lease.with_name(lease.name + kind.value)


@contextmanager
def _mac_floor_lease_file(mirror: Path, kind: MacFloorLeaseFile, *,
                          parent: AuthorizedRemovalParent | None = None, create: bool = True) -> Generator[int]:
    """Open the repository lease or its waiter file."""
    path = _mac_floor_lease_path(mirror, kind)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    if parent is None:
        if create:
            mirror.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, flags, 0o600)
    else:
        if mirror.parent != parent.path:
            raise RemovalTreeChanged(f"{mirror}: the floor lease is outside the checked root")
        descriptor = os.open(path.name, flags, 0o600, dir_fd=parent.directory)
    try:
        info = os.fstat(descriptor)
        current = path.lstat() if parent is None else parent.check_entry(path.name)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, current):
            error = OSError if create else BlockingIOError
            raise error(f"the Mac floor lease changed: {path}")
        yield descriptor
    finally:
        os.close(descriptor)


class NoInheritedMacFloorLease(Enum):
    MISSING = "no inherited Mac floor lease"


def _inherited_mac_floor_lease(mirror: Path, *, parent: AuthorizedRemovalParent | None = None
                               ) -> int | NoInheritedMacFloorLease:
    """Find the inherited descriptor for this mirror's floor lease."""
    from scripts.mac_test import floor_claims

    try:
        path = _mac_floor_lease_path(mirror, MacFloorLeaseFile.GROUP)
        identity = path.lstat() if parent is None else parent.check_entry(path.name)
    except FileNotFoundError:
        return NoInheritedMacFloorLease.MISSING
    if stat.S_ISREG(identity.st_mode):
        for descriptor in floor_claims.inherited_mirror_descriptors():
            with suppress(OSError, OverflowError):
                if os.path.samestat(os.fstat(descriptor), identity):
                    return descriptor
    return NoInheritedMacFloorLease.MISSING


@contextmanager
def _mac_floor_removal_lease(mirror: Path, *, parent: AuthorizedRemovalParent | None = None) -> Generator[int]:
    """Take the mirror lease exclusive when no run is waiting."""
    with _mac_floor_lease_file(mirror, MacFloorLeaseFile.GROUP, parent=parent) as group:
        fcntl.flock(group, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with _mac_floor_lease_file(mirror, MacFloorLeaseFile.WAITERS, parent=parent) as waiters:
            fcntl.flock(waiters, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if parent is not None:
            name = _mac_floor_lease_path(mirror, MacFloorLeaseFile.GROUP).name
            if not os.path.samestat(os.fstat(group), parent.check_entry(name)):
                raise RemovalTreeChanged(f"{mirror}: the floor lease changed")
        yield group


class MacFloorRemovalProbe(Enum):
    CLEAR = "no existing Mac floor lease blocks removal"


@contextmanager
def _probe_mac_floor_removal(mirror: Path, check_stop: Callable[[], None], *,
                             parent: AuthorizedRemovalParent | None) -> Generator[MacFloorRemovalProbe]:
    """Hold the existing floor lease and waiter locks without creating files."""
    with ExitStack() as locks:
        for kind in MacFloorLeaseFile:
            check_stop()
            try:
                descriptor = locks.enter_context(_mac_floor_lease_file(mirror, kind, parent=parent, create=False))
            except FileNotFoundError:
                continue
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = _mac_floor_lease_path(mirror, kind)
            current = path.lstat() if parent is None else parent.check_entry(path.name)
            if not os.path.samestat(os.fstat(descriptor), current):
                raise BlockingIOError(f"the Mac floor lease changed: {path}")
        yield MacFloorRemovalProbe.CLEAR


@contextmanager
def _upgrade_mac_floor_lease(mirror: Path, descriptor: int, *,
                             parent: AuthorizedRemovalParent | None = None) -> Generator[int]:
    """Hold the run's floor lease exclusive during removal."""
    with _mac_floor_lease_file(mirror, MacFloorLeaseFile.WAITERS, parent=parent) as waiters:
        fcntl.flock(waiters, fcntl.LOCK_SH)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = _mac_floor_lease_path(mirror, MacFloorLeaseFile.GROUP)
            identity = path.lstat() if parent is None else parent.check_entry(path.name)
            if not os.path.samestat(os.fstat(descriptor), identity):
                raise OSError(f"the Mac floor lease changed: {mirror}")
            yield descriptor
        finally:
            # A failed flock conversion can drop the shared hold.
            fcntl.flock(descriptor, fcntl.LOCK_SH)


@dataclass(frozen=True)
class MacFloorWaitDeadline:
    monotonic_seconds: float


MAC_FLOOR_WAIT_TIMEOUT = "mac_test: timed out waiting for the Mac floor sweep"


@contextmanager
def _mac_floor_shared_lease(mirror: Path, deadline: MacFloorWaitDeadline | UseConfiguredValue, *,
                            parent: AuthorizedRemovalParent | None = None) -> Generator[int]:
    """Hold the repository lease shared through the work."""
    from scripts.lib import conf

    with _mac_floor_lease_file(mirror, MacFloorLeaseFile.GROUP, parent=parent) as group:
        if not build_folder_lock.take_lock(group, fcntl.LOCK_SH, build_folder_lock.NO_WAIT):
            if isinstance(deadline, UseConfiguredValue):
                deadline = MacFloorWaitDeadline(time.monotonic() + conf.read("mac_test").number("floor_sweep_timeout_s"))
            if deadline.monotonic_seconds <= time.monotonic():
                raise TimeoutError(MAC_FLOOR_WAIT_TIMEOUT)
            print("mac_test: waiting for the Mac floor sweep to finish one removal group",
                  file=sys.stderr, flush=True)
            retry = _probe_timing().retry_seconds
            with _mac_floor_lease_file(mirror, MacFloorLeaseFile.WAITERS, parent=parent) as waiters:
                for descriptor in (waiters, group):
                    timing = build_folder_lock.ProbeTiming(max(0.0, deadline.monotonic_seconds - time.monotonic()), retry)
                    if not build_folder_lock.take_lock(descriptor, fcntl.LOCK_SH, timing):
                        raise TimeoutError(MAC_FLOOR_WAIT_TIMEOUT)
        if parent is not None:
            name = _mac_floor_lease_path(mirror, MacFloorLeaseFile.GROUP).name
            if not os.path.samestat(os.fstat(group), parent.check_entry(name)):
                raise RemovalTreeChanged(f"{mirror}: the floor lease changed")
        yield group


class MacMirrorHold(Enum):
    """How a process holds the one lease of a Mac mirror folder."""

    SHARED = "use the mirror"
    EXCLUSIVE = "remove from the mirror"
    UPGRADE = "remove from the mirror under the shared hold of the caller"
    CHECK_REMOVAL = "check the mirror for removal without creating files"


class CallerSharedHold(Enum):
    INHERITED = "the shared hold that the parent process passed down"


@dataclass(frozen=True)
class NotInMacMirror:
    """The path is outside every Mac mirror folder, so it takes no mirror lease."""

    path: Path


def mac_mirror_folder(path: Path, *, root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
                      removal_parent: AuthorizedRemovalParent | None = None) -> Path | NotInMacMirror:
    """Return the mirror folder that holds this path."""
    from scripts.lib import conf
    from scripts.mac_test.mirror_root import MacMirrorRoot

    if isinstance(root, UseConfiguredValue):
        root = MacMirrorRoot.read(conf.read_or_repository("mac_test")).local_path()
    root = root.expanduser().absolute()
    if removal_parent is None:
        root = root.resolve()
        target = path.expanduser().resolve()
    else:
        target = removal_parent.canonical(path)
        if not target.is_relative_to(root):
            resolved = root.resolve()
            if path.is_relative_to(root) and not target.is_relative_to(resolved):
                raise RemovalTreeChanged(f"{path}: the Mac mirror root changed")
            root = resolved
    if target == root or not target.is_relative_to(root):
        return NotInMacMirror(path)
    return root / target.relative_to(root).parts[0]


def has_mac_mirror_mark(checkout: Path | int) -> bool:
    """Check for a regular mirror registration mark."""
    from scripts.mac_test import floor_claims

    try:
        marker = floor_claims.MIRROR_MARK
        info = (os.stat(marker, dir_fd=checkout, follow_symlinks=False) if isinstance(checkout, int)
                else (checkout / marker).lstat())
        return stat.S_ISREG(info.st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


@overload
@contextmanager
def mac_mirror_hold(
    path: Path, hold: Literal[MacMirrorHold.SHARED, MacMirrorHold.EXCLUSIVE, MacMirrorHold.UPGRADE], *,
    deadline: MacFloorWaitDeadline | UseConfiguredValue = UseConfiguredValue.CURRENT,
    root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
    shared: int | CallerSharedHold = CallerSharedHold.INHERITED,
    removal_parent: AuthorizedRemovalParent | None = None,
) -> Generator[int | NotInMacMirror]: ...


@overload
@contextmanager
def mac_mirror_hold(
    path: Path, hold: MacMirrorHold, *, deadline: MacFloorWaitDeadline | UseConfiguredValue = UseConfiguredValue.CURRENT,
    root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
    shared: int | CallerSharedHold = CallerSharedHold.INHERITED,
    removal_parent: AuthorizedRemovalParent | None = None,
    check_stop: Callable[[], None] = ...,
) -> Generator[int | NotInMacMirror | MacFloorRemovalProbe]: ...


@contextmanager
def mac_mirror_hold(
    path: Path, hold: MacMirrorHold, *, deadline: MacFloorWaitDeadline | UseConfiguredValue = UseConfiguredValue.CURRENT,
    root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
    shared: int | CallerSharedHold = CallerSharedHold.INHERITED,
    removal_parent: AuthorizedRemovalParent | None = None,
    check_stop: Callable[[], None] = lambda: None,
) -> Generator[int | NotInMacMirror | MacFloorRemovalProbe]:
    """Hold the lease for the mirror that contains the path."""
    mirror = mac_mirror_folder(path, root=root, removal_parent=removal_parent)
    if isinstance(mirror, NotInMacMirror):
        yield mirror
        return
    if removal_parent is not None:
        with ExitStack() as opened:
            while removal_parent.path != mirror.parent:
                check_stop()
                removal_parent = opened.enter_context(removal_parent.enclosing_parent())
            yield opened.enter_context(
                _hold_mac_floor_lease(mirror, hold, deadline, shared, check_stop, parent=removal_parent))
        return
    with _hold_mac_floor_lease(mirror, hold, deadline, shared, check_stop) as group:
        yield group


@contextmanager
def _hold_mac_floor_lease(mirror: Path, hold: MacMirrorHold, deadline: MacFloorWaitDeadline | UseConfiguredValue,
                          shared: int | CallerSharedHold, check_stop: Callable[[], None], *,
                          parent: AuthorizedRemovalParent | None = None) -> Generator[int | MacFloorRemovalProbe]:
    if hold is MacMirrorHold.CHECK_REMOVAL:
        with _probe_mac_floor_removal(mirror, check_stop, parent=parent) as result:
            yield result
        return
    if hold is MacMirrorHold.EXCLUSIVE:
        with _mac_floor_removal_lease(mirror, parent=parent) as group:
            yield group
        return
    inherited = _inherited_mac_floor_lease(mirror, parent=parent)
    if hold is MacMirrorHold.UPGRADE:
        held = shared if isinstance(shared, int) else inherited
        if isinstance(held, NoInheritedMacFloorLease):
            raise OSError(f"{held.value}: {mirror}")
        with _upgrade_mac_floor_lease(mirror, held, parent=parent) as group:
            yield group
    elif isinstance(inherited, int):
        yield inherited
    else:
        with _mac_floor_shared_lease(mirror, deadline, parent=parent) as group:
            yield group


def mac_build_host() -> bool:
    return sys.platform == "darwin"


@contextmanager
def mac_numbered_copy_lease(repository: str) -> Generator[tuple[int, ...]]:
    """Keep the Mac floor lease in the copy and its child processes."""
    if not mac_build_host():
        yield ()
        return
    from scripts.lib import conf
    from scripts.mac_test.mirror_root import MacMirrorRoot

    mirror = MacMirrorRoot.read(conf.read("mac_test")).local_path() / _form_name(repository)
    with mac_mirror_hold(mirror, MacMirrorHold.SHARED) as descriptor:
        if isinstance(descriptor, NotInMacMirror):
            yield ()
            return
        with inherit_build_lock(descriptor):
            yield (descriptor,)


COPY_USE_STAMP = ".lint-sweep-used"


def _mac_mount_points() -> tuple[Path, ...]:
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
    parsed = _parse_linux_mounts(table)
    _last_mount_table = (table, parsed)
    return parsed


def _parse_linux_mounts(table: bytes) -> tuple[LinuxMount, ...]:
    mounts: list[LinuxMount] = []
    for line in table.splitlines():
        fields = line.split()
        if len(fields) < 10 or b"-" not in fields[6:]:
            raise ValueError("invalid Linux mount table entry")
        separator = fields.index(b"-", 6)
        if separator + 1 == len(fields):
            raise ValueError("invalid Linux mount table entry")
        root, point = map(_decode_mount_path, fields[3:5])
        if not root.is_absolute() or not point.is_absolute():
            raise ValueError("invalid Linux mount path")
        mounts.append(LinuxMount(int(fields[0]), fields[2], root, point, fields[separator + 1]))
    return tuple(mounts)


def gate_module_mount(path: Path) -> Path | None:
    """Select the Linux shared memory mount that contains the gate module."""
    if sys.platform != "linux":
        return None
    mount = max((item for item in linux_mounts() if path.is_relative_to(item.point)),
                key=lambda item: (len(item.point.parts), item.mount_id), default=None)
    if mount is not None and mount.filesystem == b"tmpfs" and mount.point.parent == Path("/dev"):
        return mount.point
    return None


def _linux_mount_points() -> tuple[Path, ...]:
    return tuple(mount.point for mount in linux_mounts())


def may_remove_build_path(path: Path) -> bool:
    """Keep the build root and repository folders owned by another user."""
    physical = path.resolve()
    if _guard_live_root_in_test() and path_within(live_build_root(), physical):
        return False
    root = _root_for_paths(physical)
    if path_within(root, physical):
        return False
    if (physical == Path("/build")
            or path_within(physical, root / _UNIT_LOCKS) or path_within(physical, root / _CLAIM_LOCKS)):
        return False
    if physical.parent in (root, Path("/build")):
        try:
            return physical.stat().st_uid == os.geteuid()
        except FileNotFoundError:
            return False
    return True


def may_remove_folder_tree(*paths: Path) -> bool:
    """Check that the mount table has no mount at or below a removal path."""
    try:
        if sys.platform == "darwin":
            mounts = _mac_mount_points()
        elif sys.platform == "linux":
            mounts = _linux_mount_points()
        else:
            return False
        if Path("/") not in mounts or any(not point.is_absolute() for point in mounts):
            return False
        for path in paths:
            # A parts prefix gives the is_relative_to answer without a Path for each parent of each mount.
            physical = path.resolve().parts
            size = len(physical)
            if path.is_mount() or any(point.parts[:size] == physical for point in mounts):
                return False
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def mark_folder_use(path: Path) -> None:
    """Update the use stamp while the caller holds the folder lock."""
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        descriptor = os.open(COPY_USE_STAMP, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                             0o600, dir_fd=directory)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"{path}: invalid use stamp")
            os.utime(descriptor)
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)


def lease_path(path: Path) -> Path:
    """Return the lease path beside the copy."""
    return path.with_name(path.name + ".lease.json")


def is_temporary_build_folder(path: Path, *, require_lease: bool = True,
                              directory_entries: Container[str] | None = None) -> bool:
    """Check the temporary build name and, by default, its lease record."""
    if not _TEMPORARY_BUILD_NAME.fullmatch(path.name):
        return False
    if not require_lease:
        return True
    lease = lease_path(path)
    return lease.name in directory_entries if directory_entries is not None else os.path.lexists(lease)


def _read_folder_lease(path: Path, directory: int, *, allow_empty: bool = False,
                       authorized: AuthorizedRemovalParent | None = None) -> dict[str, object]:
    import json

    sidecar = lease_path(path)
    descriptor = os.open(sidecar.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, encoding="utf-8") as record:
        info = os.fstat(record.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ValueError(f"{sidecar}: invalid lease file")
        if authorized is not None:
            _check_removal_mount(authorized.canonical(sidecar), record.fileno(), authorized.mount, authorized.mounts)
        if allow_empty and info.st_size == 0:
            return {}
        fields = cast(object, json.load(record))
    if not isinstance(fields, dict):
        raise ValueError(f"{sidecar}: invalid lease record")
    return cast(dict[str, object], fields)


def folder_lease_fields(path: Path, *, parent: AuthorizedRemovalParent | None = None) -> dict[str, object]:
    """Read lease fields for a status display or a checked removal."""
    if parent is not None:
        return _read_folder_lease(path, parent.directory, authorized=parent)
    with build_folder_lock.folder_parent(path, build_root(), create=False) as directory:
        return _read_folder_lease(path, directory)


def _is_configured_fixed_build_folder(path: Path, root: Path, *,
                                      settings: ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> bool:
    if path.parent.parent == root:
        with suppress(InvalidFolderForm):
            return isinstance(build_folder_form(path.name, settings=settings), FixedRepositoryBuildFolders)
    return False


def _has_fixed_build_lease(path: Path, parent: int, *, layout: Path, configured: bool) -> bool:
    if not configured:
        # The marked sibling identifies lease metadata under a former build root.
        lock = path.name + ".lock"
        try:
            status = os.stat(lock, dir_fd=parent, follow_symlinks=False)
            if not build_folder_lock.is_marked_lock(lock, parent, status):
                return False
        except FileNotFoundError:
            return False
    try:
        fields = _read_folder_lease(path, parent)
    except FileNotFoundError:
        return False
    except ValueError as error:
        raise ValueError(f"{lease_path(path)}: invalid build folder lease: {error}") from error
    # Numbered copies record their last use. Fixed leases record the machine and repository.
    return ("last_use" not in fields and fields.get("machine") == layout.name
            and fields.get("repository") == layout.parent.name)


def is_fixed_build_folder(path: Path, *, parent: AuthorizedRemovalParent | None = None) -> bool:
    """Check whether the path names a fixed repository build folder."""
    if parent is not None:
        layout = FixedFolderRemovalLayout.checked(path, parent)
        _check_removal_sidecars(path, parent)
        return layout.rules.configured(layout.source) or _has_fixed_build_lease(
            path, parent.directory, layout=layout.source, configured=False)
    folder = path.resolve()
    build = build_root().resolve()
    if _is_configured_fixed_build_folder(folder, build):
        return True
    try:
        with build_folder_lock.folder_parent(folder, folder.parent, create=False) as directory:
            return _has_fixed_build_lease(folder, directory, layout=folder, configured=False)
    except FileNotFoundError:
        return False


class FixedBuildFolderRemovalRefused(PermissionError):
    """The removal tree contains a fixed repository build folder."""

    def __init__(self, folder: Path) -> None:
        super().__init__(f"{folder}: cannot remove a fixed build folder")


def _open_directory_path(descriptor: int, requested: Path) -> Path:
    """Read the path of an open directory."""
    try:
        if sys.platform == "linux":
            path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        elif sys.platform == "darwin":
            result = fcntl.fcntl(descriptor, 50, bytes(1024))
            path = Path(os.fsdecode(result.split(b"\0", 1)[0]))
        else:
            raise OSError("directory paths from descriptors are unavailable")
        if path.is_absolute() and os.fstat(descriptor).st_nlink:
            return path
    except OSError as error:
        raise RemovalTreeChanged(f"{requested}: cannot identify the open directory: {error}") from error
    raise RemovalTreeChanged(f"{requested}: cannot identify the open directory")


def _build_root_path(root: Path) -> Path:
    """Identify the build root through an open directory, including an absent root."""
    directory = root.absolute()
    missing: list[str] = []
    while True:
        try:
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError as error:
            if directory == directory.parent or directory.name == "..":
                raise RemovalTreeChanged(f"{root}: cannot identify the build root") from error
            try:
                _ = os.readlink(directory)
            except FileNotFoundError:
                missing.append(directory.name)
                directory = directory.parent
            except OSError as link_error:
                raise RemovalTreeChanged(f"{root}: cannot identify the build root: {link_error}") from link_error
            else:
                raise RemovalTreeChanged(f"{root}: the build root has a dangling symbolic link") from error
        except OSError as error:
            raise RemovalTreeChanged(f"{root}: cannot open the build root: {error}") from error
        else:
            try:
                return _open_directory_path(descriptor, directory).joinpath(*reversed(missing))
            finally:
                os.close(descriptor)


@dataclass(frozen=True)
class FixedFolderRemovalRules:
    """Identify configured fixed folders without reading configuration during a scan."""

    build: Path
    fixed_machines: frozenset[str]
    lock_timing: build_folder_lock.ProbeTiming

    @classmethod
    def read(
        cls, *, effective_root: Path | Literal["resolve-effective-root"] = "resolve-effective-root",
    ) -> FixedFolderRemovalRules:
        """Read the rules and verify the root with an open directory."""
        if not isinstance(effective_root, Path):
            effective_root = _build_root_for_run(_configured_build_root(UseConfiguredValue.CURRENT))
        return cls.read_for_root(_build_root_path(effective_root))

    @classmethod
    def read_for_root(cls, build: Path) -> FixedFolderRemovalRules:
        """Read the rules for a root the caller has checked."""
        settings = _settings()
        if not isinstance(settings.settings, dict):
            raise RemovalTreeChanged(f"{settings.source}: cannot read the fixed build folder rules")
        fixed_machines: set[str] = set()
        prefix = "forms.build."
        for key in settings.settings:
            if not key.startswith(prefix):
                continue
            machine = key.removeprefix(prefix)
            with suppress(InvalidFolderForm):
                if isinstance(build_folder_form(machine, settings=settings), FixedRepositoryBuildFolders):
                    fixed_machines.add(machine)
        return cls(build, frozenset(fixed_machines), _probe_timing(settings=settings))

    def configured(self, path: Path) -> bool:
        return path.parent.parent == self.build and path.name in self.fixed_machines


@dataclass(frozen=True)
class FixedFolderRemovalLayout:
    """Keep the source path and the fixed folder rules for a removal scan."""

    source: Path
    rules: FixedFolderRemovalRules

    @classmethod
    def from_open_parent(cls, source: Path, parent: int, rules: FixedFolderRemovalRules) -> FixedFolderRemovalLayout:
        directory = _open_directory_path(parent, source.parent)
        return cls(directory / source.name, rules)

    @classmethod
    def checked(cls, source: Path, parent: AuthorizedRemovalParent) -> CheckedFolderRemovalLayout:
        rules = FixedFolderRemovalRules.read_for_root(parent.build_root)
        return CheckedFolderRemovalLayout(parent.canonical(source), rules, parent)

    def check_leases(self, folder: Path, parent: int, entries: Iterable[str], *, original: Path) -> None:
        for name in entries:
            if name.endswith(".lease.json"):
                source = folder / name.removesuffix(".lease.json")
                layout = original / source.name
                if _has_fixed_build_lease(source, parent, layout=layout, configured=self.rules.configured(layout)):
                    raise FixedBuildFolderRemovalRefused(layout)

    def check_root(self, tree: Path, parent: int, *, legacy_stage: bool) -> None:
        if self.rules.configured(self.source) or _has_fixed_build_lease(
                self.source, parent, layout=self.source, configured=False):
            raise FixedBuildFolderRemovalRefused(self.source)
        if legacy_stage and _HIDDEN_REMOVAL.fullmatch(tree.name) is not None:
            self.check_leases(tree.parent, parent, os.listdir(parent), original=self.source.parent)


@dataclass(frozen=True)
class CheckedFolderRemovalLayout(FixedFolderRemovalLayout):
    """Use the held parent for mount and lease checks during the scan."""

    authority: AuthorizedRemovalParent


def require_no_fixed_build_folders(path: Path, *, include_root: bool = True, dir_fd: int | None = None,
                                   original_path: Path | None = None, repair_access: bool = False) -> None:
    """Refuse deletion of a fixed folder or the lease that identifies it."""
    tree = path.resolve() if dir_fd is None else path
    with ExitStack() as opened:
        if dir_fd is None:
            try:
                dir_fd = opened.enter_context(build_folder_lock.open_folder_parent(tree, tree.parent, create=False))
            except FileNotFoundError:
                return
        rules = FixedFolderRemovalRules.read()
        layout = FixedFolderRemovalLayout.from_open_parent(tree if original_path is None else original_path, dir_fd, rules)
        _require_no_fixed_build_folders_at(tree, dir_fd, layout, include_root=include_root,
                                          legacy_stage=original_path is None, repair_access=repair_access)


@dataclass(frozen=True)
class UnrecordedRemovalSource:
    """The original name of the removal tree is unavailable."""


UNRECORDED_REMOVAL_SOURCE = UnrecordedRemovalSource()


def check_fixed_removal(path: Path, parent: AuthorizedRemovalParent, *, include_root: bool = True,
                        source: Path | UnrecordedRemovalSource = UNRECORDED_REMOVAL_SOURCE,
                        repair_access: bool = False) -> None:
    layout = FixedFolderRemovalLayout.checked(source if isinstance(source, Path) else path, parent)
    _require_no_fixed_build_folders_at(path, parent.directory, layout, include_root=include_root,
                                      legacy_stage=isinstance(source, UnrecordedRemovalSource),
                                      repair_access=repair_access, mounts=parent.mounts)


def _require_no_fixed_build_folders_at(tree: Path, parent: int, layout: FixedFolderRemovalLayout, *,
                                       include_root: bool, legacy_stage: bool, repair_access: bool,
                                       mounts: RemovalMountSnapshot | None = None) -> None:
    def visit(folder: Path, parent: int, original: Path, *, check_form: bool) -> None:
        try:
            info = os.stat(folder.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            return
        if check_form and layout.rules.configured(original):
            raise FixedBuildFolderRemovalRefused(original)
        with ExitStack() as opened:
            directory = _open_removal_directory(folder, parent, info, opened, repair_access=repair_access, mounts=mounts)
            with os.scandir(directory) as entries:
                children: list[str] = []
                leases: list[str] = []
                for entry in entries:
                    if entry.name.endswith(".lease.json"):
                        leases.append(entry.name)
                    if entry.is_dir(follow_symlinks=False):
                        children.append(entry.name)
            layout.check_leases(folder, directory, leases, original=original)
            for name in children:
                visit(folder / name, directory, original / name, check_form=True)

    if include_root:
        layout.check_root(tree, parent, legacy_stage=legacy_stage)
    visit(tree, parent, layout.source, check_form=False)


def require_build_tree_move_allowed(path: Path) -> None:
    """Refuse a move that contains the configured build root or a fixed folder."""
    source = path.resolve()
    build = build_root().resolve()
    if build.is_relative_to(source):
        raise PermissionError(f"{source}: contains the configured build root ({build})")
    require_no_fixed_build_folders(source)


def gate_folder_lease_fields(path: Path, root: Path) -> dict[str, object]:
    """Read a lease under the gate root without acquiring a removal lock."""
    with build_folder_lock.folder_parent(path, root, create=False) as directory:
        return _read_folder_lease(path, directory)


@dataclass(frozen=True)
class CopyDirectoryIdentity:
    """The device and inode of a copy directory or its Git directory."""

    device: int
    inode: int

    @classmethod
    def from_stat(cls, status: os.stat_result) -> CopyDirectoryIdentity:
        if not stat.S_ISDIR(status.st_mode):
            raise ValueError("expected a directory")
        return cls(status.st_dev, status.st_ino)


@dataclass(frozen=True)
class NumberedCopySource:
    """The source commit and directory identities for one numbered copy."""

    path: Path
    source: Path
    commit: str
    checkout_identity: CopyDirectoryIdentity
    git_directory: Path
    git_identity: CopyDirectoryIdentity
    common_directory: Path
    common_identity: CopyDirectoryIdentity


@dataclass(frozen=True)
class SavedRegistrationRemoval:
    """Identify the registration stage and its original worktrees directory."""

    stage: StagedRemoval
    worktrees: CopyDirectoryIdentity
    phase: RegistrationRemovalPhase


class RegistrationRemovalPhase(Enum):
    AWAITING_RENAME = auto()
    READY_TO_UNLINK = auto()


class NumberedRegistrationRemoval(Enum):
    UNSTAGED = auto()
    REMOVED = auto()


@dataclass(frozen=True)
class NumberedCopyRemovalPending:
    """The copy owner has started deleting this exact copy."""

    copy: NumberedCopySource
    registration: NumberedRegistrationRemoval | SavedRegistrationRemoval = NumberedRegistrationRemoval.UNSTAGED
    checkout_stage: StagedRemoval | None = None


@dataclass(frozen=True)
class NoNumberedCopySource:
    """There is no numbered copy source record at this path."""


@dataclass(frozen=True)
class UnreadableNumberedCopySource:
    """The copy source record cannot establish the checkout's identity."""

    path: Path
    reason: str


NumberedSourceEvidence = NumberedCopySource | NumberedCopyRemovalPending | UnreadableNumberedCopySource
NumberedCopyRecord = NumberedSourceEvidence | NoNumberedCopySource


_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_CARGO_REMOVAL = "cargo_removal"


def _record_numbered_copy_path(path: Path) -> BuildCopy:
    form = parse_form(path)
    if isinstance(form, UnverifiedFolderPath):
        raise form.error
    if not isinstance(form, BuildCopy):
        raise ValueError(f"{path}: expected a numbered copy")
    if path.absolute() != copy_path(form.repo, form.unit, form.number).absolute():
        raise ValueError(f"{path}: expected the numbered copy's configured path")
    return form


def _recorded_directory(fields: Mapping[str, object], key: str) -> CopyDirectoryIdentity:
    device, inode = fields.get(key + "_device"), fields.get(key + "_inode")
    if type(device) is not int or type(inode) is not int:
        raise ValueError(f"missing {key} identity")
    return CopyDirectoryIdentity(device, inode)


def _recorded_path(fields: Mapping[str, object], key: str) -> Path:
    value = fields.get(key)
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f"missing {key} path")
    return Path(value)


def linked_build_checkout(path: Path, source: Path) -> git_files.Checkout:
    """Verify that a build checkout links to its source repository."""
    repository = git_files.at(source)
    return _copy_git_checkout(path, repository.common_dir, CopyDirectoryIdentity.from_stat(repository.common_dir_status))


def _copy_git_checkout(path: Path, common: Path, common_identity: CopyDirectoryIdentity) -> git_files.Checkout:
    checkout = git_files.at(path)
    if (not stat.S_ISREG((path / ".git").lstat().st_mode)
            or checkout.common_dir != common
            or checkout.git_dir.parent != common / "worktrees"
            or common.is_relative_to(checkout.toplevel)
            or CopyDirectoryIdentity.from_stat(checkout.common_dir_status) != common_identity):
        raise ValueError("copy Git directory identity changed")
    pointer = checkout.git_dir / "gitdir"
    descriptor = os.open(pointer, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("copy Git back-pointer is not a regular file")
        target = stream.read().strip()
    if not target or (checkout.git_dir / target).resolve() != checkout.toplevel / ".git":
        raise ValueError("copy Git back-pointer names a different checkout")
    return checkout


def _hold_copy_common(path: Path, identity: CopyDirectoryIdentity, opened: ExitStack) -> AuthorizedRemovalParent:
    parent = opened.enter_context(authorized_removal_parent(path, root=path.parent))
    common = opened.enter_context(parent.open_child(path.name, parent.check_entry(path.name)))
    if CopyDirectoryIdentity.from_stat(os.fstat(common.directory)) != identity:
        raise RemovalTreeChanged(f"{path}: the saved common Git directory changed")
    return common


def _hold_copy_worktrees(path: Path, common: AuthorizedRemovalParent, opened: ExitStack) -> AuthorizedRemovalParent:
    if path.parent != common.path / "worktrees":
        raise ValueError("copy Git directory is outside the source repository")
    return opened.enter_context(common.open_child("worktrees", common.check_entry("worktrees")))


def _hold_copy_registration(path: Path, common: AuthorizedRemovalParent, opened: ExitStack) -> AuthorizedRemovalParent:
    worktrees = _hold_copy_worktrees(path, common, opened)
    return opened.enter_context(worktrees.open_child(path.name, worktrees.check_entry(path.name)))


def check_copy_back_pointer(registration: AuthorizedRemovalParent, checkout: Path) -> None:
    target = registration.read_file("gitdir").strip()
    if not target or Path(os.path.normpath(registration.path / target)) != checkout / ".git":
        raise ValueError("copy Git back-pointer names a different checkout")


def _check_copy_git_links(tree: AuthorizedRemovalParent, registration: AuthorizedRemovalParent,
                          common: AuthorizedRemovalParent) -> None:
    location = registration.read_file("commondir").strip()
    if (not location or Path(os.path.normpath(registration.path / location)) != common.path
            or common.path.is_relative_to(tree.path)):
        raise ValueError("copy Git common directory changed")
    check_copy_back_pointer(registration, tree.path)


@dataclass(frozen=True)
class HeldNumberedCopyGit:
    """Keep the saved registration and its common directory open during removal."""

    common: AuthorizedRemovalParent
    registration: AuthorizedRemovalParent


@contextmanager
def hold_numbered_copy_worktrees(copy: NumberedCopySource) -> Generator[AuthorizedRemovalParent]:
    """Hold the saved common Git directory and its worktrees directory."""
    with ExitStack() as opened:
        common = _hold_copy_common(copy.common_directory, copy.common_identity, opened)
        worktrees = _hold_copy_worktrees(copy.git_directory, common, opened)
        worktrees.check_current(copy.git_directory)
        yield worktrees


@contextmanager
def hold_numbered_copy_git(copy: NumberedCopySource) -> Generator[HeldNumberedCopyGit]:
    with ExitStack() as opened:
        common = _hold_copy_common(copy.common_directory, copy.common_identity, opened)
        registration = _hold_copy_registration(copy.git_directory, common, opened)
        if CopyDirectoryIdentity.from_stat(os.fstat(registration.directory)) != copy.git_identity:
            raise RemovalTreeChanged(f"{copy.git_directory}: the saved Git registration changed")
        yield HeldNumberedCopyGit(common, registration)


def check_numbered_copy_git(copy: NumberedCopySource, parent: AuthorizedRemovalParent,
                            held: HeldNumberedCopyGit) -> None:
    status = parent.check_entry(copy.path.name)
    if CopyDirectoryIdentity.from_stat(status) != copy.checkout_identity:
        raise RemovalTreeChanged(f"{copy.path}: the numbered copy changed")
    with parent.scan_child(copy.path.name, status) as tree:
        if git_files.linked_registration_path(tree.path, tree.read_file(".git")) != held.registration.path:
            raise RemovalTreeChanged(f"{copy.path}: the Git registration changed")
        _check_copy_git_links(tree, held.registration, held.common)


def _registration_identity_fields(identity: CopyDirectoryIdentity) -> dict[str, int]:
    return {"device": identity.device, "inode": identity.inode}


def _numbered_registration_removal(copy: NumberedCopySource, fields: Mapping[str, object]) -> (
        NumberedRegistrationRemoval | SavedRegistrationRemoval):
    if fields.get("registration_removed") == _registration_identity_fields(copy.git_identity):
        return NumberedRegistrationRemoval.REMOVED
    if "registration_removal" not in fields:
        return NumberedRegistrationRemoval.UNSTAGED
    raw = fields["registration_removal"]
    if not isinstance(raw, dict):
        raise ValueError("invalid Git registration removal record")
    saved = cast(dict[str, object], raw)
    stage = StagedRemoval.read(saved)
    ready = saved.get("ready_to_unlink")
    if (stage is None or CopyDirectoryIdentity(stage.device, stage.inode) != copy.git_identity
            or type(ready) is not bool):
        raise ValueError("invalid Git registration removal record")
    phase = RegistrationRemovalPhase.READY_TO_UNLINK if ready else RegistrationRemovalPhase.AWAITING_RENAME
    return SavedRegistrationRemoval(stage, _recorded_directory(saved, "worktrees"), phase)


def _copy_identity_fields(fields: dict[str, object], copy: NumberedCopySource) -> None:
    fields.update(copy_path=str(copy.path.absolute()), source_path=str(copy.source),
                  copy_device=copy.checkout_identity.device, copy_inode=copy.checkout_identity.inode,
                  git_directory=str(copy.git_directory), git_device=copy.git_identity.device,
                  git_inode=copy.git_identity.inode, common_directory=str(copy.common_directory),
                  common_device=copy.common_identity.device, common_inode=copy.common_identity.inode)


def _numbered_copy_record(path: Path, form: BuildCopy, directory: int, *,
                          parent: AuthorizedRemovalParent | None = None) -> NumberedCopyRecord:
    try:
        fields = _read_folder_lease(path, directory, authorized=parent)
    except FileNotFoundError:
        return NoNumberedCopySource()
    return _validate_numbered_copy_record(path, form, directory, fields, parent=parent)


def _validate_numbered_copy_record(path: Path, form: BuildCopy, directory: int,
                                   fields: dict[str, object], *,
                                   parent: AuthorizedRemovalParent | None = None) -> NumberedCopyRecord:
    if "source_path" not in fields and "removing" not in fields:
        return NoNumberedCopySource()
    commit = fields.get("commit")
    if (fields.get("unit") != form.unit or fields.get("repository") != form.repo
            or not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit)
            or _recorded_path(fields, "copy_path") != path.absolute()):
        raise ValueError("copy source record has the wrong path or commit")
    source = _recorded_path(fields, "source_path")
    identity = _recorded_directory(fields, "copy")
    common = _recorded_path(fields, "common_directory")
    common_identity = _recorded_directory(fields, "common")
    removing = fields.get("removing") is True
    if removing:
        git_directory = _recorded_path(fields, "git_directory")
        if git_directory.parent != common / "worktrees" or common.is_relative_to(path.absolute()):
            raise ValueError("copy Git directory is outside the source repository")
        record = NumberedCopySource(path, source, commit, identity, git_directory,
                                    _recorded_directory(fields, "git"), common, common_identity)
        stage = StagedRemoval.read(fields)
        return NumberedCopyRemovalPending(record, _numbered_registration_removal(record, fields), stage)
    current = (os.stat(path.name, dir_fd=directory, follow_symlinks=False) if parent is None
               else parent.check_entry(path.name))
    if identity != CopyDirectoryIdentity.from_stat(current):
        raise ValueError("copy directory identity changed")
    if parent is None:
        checkout = _copy_git_checkout(path, common, common_identity)
        if git_files.at(source).common_dir != common:
            raise ValueError("copy source changed")
        git_directory = checkout.git_dir
        git_identity = CopyDirectoryIdentity.from_stat(checkout.git_dir_status)
    else:
        with ExitStack() as opened:
            child = opened.enter_context(parent.scan_child(path.name, current))
            git_directory = git_files.linked_registration_path(child.path, child.read_file(".git"))
            common_folder = _hold_copy_common(common, common_identity, opened)
            registration = _hold_copy_registration(git_directory, common_folder, opened)
            _check_copy_git_links(child, registration, common_folder)
            git_identity = CopyDirectoryIdentity.from_stat(os.fstat(registration.directory))
    if fields.get("ready") is not False or "git_directory" in fields:
        if (git_directory != _recorded_path(fields, "git_directory")
                or git_identity != _recorded_directory(fields, "git")):
            raise ValueError("copy Git directory identity changed")
    return NumberedCopySource(path, source, commit, identity, git_directory, git_identity, common, common_identity)


def numbered_copy_record(path: Path, *, parent: AuthorizedRemovalParent | None = None) -> NumberedCopyRecord:
    """Read the source or removal record for an exact numbered copy path."""
    try:
        form = _record_numbered_copy_path(path)
        if parent is not None:
            _check_removal_sidecars(path, parent)
            parent.check_current(path)
            result = _numbered_copy_record(path, form, parent.directory, parent=parent)
            parent.check_current(path)
            return result
        with build_folder_lock.folder_parent(path, build_root(), create=False) as directory:
            return _numbered_copy_record(path, form, directory)
    except FileNotFoundError as error:
        # The lease can remain after an interruption removes the checkout.
        if not os.path.lexists(lease_path(path)):
            return NoNumberedCopySource()
        return UnreadableNumberedCopySource(path, str(error))
    except (OSError, ValueError, RuntimeError) as error:
        return UnreadableNumberedCopySource(path, str(error))


@dataclass(frozen=True)
class AbsentCopyStores:
    """The Git folders that the lease of a numbered copy with no folder records."""

    path: Path
    source: Path
    common_directory: Path
    git_directory: Path | None


def absent_copy_stores(path: Path) -> AbsentCopyStores | None:
    """Read the recorded Git folders of a numbered copy whose folder is gone.

    A removal deletes the folder before its lease, and a failed removal can put the folder back.
    Until the lease goes, the copy can use only the Git folders that its lease records.
    Return None when the folder exists or the lease cannot prove its folders.
    """
    try:
        form = _record_numbered_copy_path(path)
        with build_folder_lock.folder_parent(path, build_root(), create=False) as directory:
            if _folder_exists(path, directory):
                return None
            fields = _read_folder_lease(path, directory)
            if (fields.get("unit") != form.unit or fields.get("repository") != form.repo
                    or _recorded_path(fields, "copy_path") != path.absolute()):
                return None
            git_directory = _recorded_path(fields, "git_directory") if "git_directory" in fields else None
            return AbsentCopyStores(path, _recorded_path(fields, "source_path"),
                                    _recorded_path(fields, "common_directory"), git_directory)
    except (OSError, ValueError, RuntimeError):
        return None


class NumberedCopyEnvrc(Enum):
    """The numbered copy requires byte proof for its envrc."""

    OUTSIDE_COPY = auto()
    TRUSTED = auto()
    NEEDS_APPROVAL = auto()


def numbered_copy_envrc(envrc: Path, *, trusted_source: Callable[[Path], bool]) -> NumberedCopyEnvrc:
    """Compare an envrc with the recorded commit in a trusted source checkout."""
    try:
        root = build_root()
        candidate = Path(os.path.abspath(envrc))
        physical_root = root.resolve()
        for directory, base in ((candidate.parent, root.absolute()),
                                (candidate.parent.resolve(), physical_root)):
            if not directory.is_relative_to(base):
                continue
            parts = directory.relative_to(base).parts
            if len(parts) >= 3 and parts[1] not in ("main", "ci") and re.fullmatch(r"[0-9]+", parts[2]):
                parent = root.joinpath(*parts[:3])
                break
        else:
            return NumberedCopyEnvrc.OUTSIDE_COPY
        exact = physical_root / parent.relative_to(root)
        if (candidate.name != ".envrc" or candidate.parent.resolve() != exact
                or len(parts) != 3):
            return NumberedCopyEnvrc.NEEDS_APPROVAL
        record = numbered_copy_record(parent)
        if not isinstance(record, NumberedCopySource) or not trusted_source(record.source):
            return NumberedCopyEnvrc.NEEDS_APPROVAL
        descriptor = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            identity = os.fstat(stream.fileno())
            if not stat.S_ISREG(identity.st_mode):
                return NumberedCopyEnvrc.NEEDS_APPROVAL
            command = ["git", "--git-dir", str(record.common_directory)]
            environment = checkout_git_environment()
            timeout = repository_git_timeout()
            entry = subprocess.run([*command, "ls-tree", record.commit, "--", ".envrc"],
                cwd=record.source, env=environment, capture_output=True, check=True, timeout=timeout)
            if not entry.stdout.startswith((b"100644 blob ", b"100755 blob ")):
                return NumberedCopyEnvrc.NEEDS_APPROVAL
            expected = subprocess.run(
                [*command, "cat-file", "blob", f"{record.commit}:.envrc"],
                cwd=record.source, env=environment, capture_output=True, check=True, timeout=timeout)
            if stream.read(len(expected.stdout) + 1) != expected.stdout:
                return NumberedCopyEnvrc.NEEDS_APPROVAL
            current = candidate.lstat()
            if (not os.path.samestat(identity, current) or identity.st_ctime_ns != current.st_ctime_ns
                    or identity.st_mtime_ns != current.st_mtime_ns
                    or record != numbered_copy_record(parent)):
                return NumberedCopyEnvrc.NEEDS_APPROVAL
        return NumberedCopyEnvrc.TRUSTED
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return NumberedCopyEnvrc.NEEDS_APPROVAL


def _copy_creation_fields(path: Path, info: os.stat_result, source: Path, fields: dict[str, object]) -> None:
    repository = git_files.at(source)
    fields.update(copy_path=str(path.absolute()), source_path=str(source),
                  copy_device=info.st_dev, copy_inode=info.st_ino,
                  common_directory=str(repository.common_dir),
                  common_device=repository.common_dir_status.st_dev, common_inode=repository.common_dir_status.st_ino)


def _prepare_copy_reuse(path: Path, directory: int, spec: BuildFolderSpec, fields: dict[str, object],
                        held: ExitStack) -> bool:
    form = BuildCopy(spec.repository, spec.unit, spec.number)
    if _copy_is_kept(path, directory):
        raise FileExistsError(f"{path}: numbered copy is kept")
    assert isinstance(spec.copy_checkout, CopyCheckout)
    try:
        lease = _read_folder_lease(path, directory)
        record = _validate_numbered_copy_record(path, form, directory, lease)
        if (not isinstance(record, NumberedCopySource) or record.source != spec.copy_checkout.source
                or not may_remove_folder_tree(path, record.git_directory)):
            raise ValueError("copy has no matching source record")
        target = path / "target"
        if (saved := _copy_cargo_stage(target, lease)) is not None:
            stage, stage_path = saved
            parent = held.enter_context(authorized_removal_parent(target))
            _ = held.enter_context(hold_removal_names(target, parent, stage_path))
            _recover_copy_cargo(target, parent, _recorded_directory(lease, "copy"), stage)
        _copy_identity_fields(fields, record)
        fields["commit"] = record.commit
        return True
    except git_files.NotACheckout as error:
        try:
            lease = _read_folder_lease(path, directory)
            repository = git_files.at(spec.copy_checkout.source)
            if (lease.get("ready") is False and "git_directory" not in lease
                    and _recorded_path(lease, "source_path") == spec.copy_checkout.source
                    and _recorded_path(lease, "common_directory") == repository.common_dir
                    and _recorded_directory(lease, "common") == CopyDirectoryIdentity.from_stat(repository.common_dir_status)
                    and not any(path.iterdir())
                    and may_remove_folder_tree(path)):
                return False
        except (OSError, ValueError, RuntimeError) as unreadable:
            raise FileExistsError(f"{path}: incomplete copy cannot be verified") from unreadable
        raise FileExistsError(f"{path}: incomplete copy retained") from error
    except (OSError, ValueError, RuntimeError) as error:
        raise FileExistsError(f"{path}: copy identity could not be verified") from error


def _current_copy_lock(path: Path, directory: int) -> None:
    try:
        descriptor = build_folder_lock_fd(path)
    except StopIteration:
        raise ValueError(f"{path}: the numbered copy lock is required") from None
    if not build_folder_lock.lock_current(path, directory, descriptor):
        raise ValueError(f"{path}: the numbered copy lock changed")


def _copy_cargo_stage(target: Path, fields: Mapping[str, object]) -> tuple[StagedRemoval, Path] | None:
    if _CARGO_REMOVAL not in fields:
        return None
    raw = fields[_CARGO_REMOVAL]
    if (not isinstance(raw, dict) or (stage := StagedRemoval.read(cast(dict[str, object], raw))) is None
            or (path := stage.path_for(target)) is None):
        raise ValueError(f"{target.parent}: invalid Cargo removal record")
    return stage, path


def _recover_copy_cargo(target: Path, parent: AuthorizedRemovalParent, identity: CopyDirectoryIdentity,
                        stage: StagedRemoval) -> None:
    if CopyDirectoryIdentity.from_stat(os.fstat(parent.directory)) != identity:
        raise ValueError(f"{target}: the numbered copy changed")
    if not stage.recover(target, parent=parent):
        raise FileExistsError(f"{target}: the staged Cargo output could not be removed")
    released = release_removed_folder(parent.canonical(target), parent=parent)
    if released not in (FolderPairRelease.RELEASED, FolderPairRelease.PAIR_ABSENT, FolderPairRelease.FOLDER_PRESENT):
        raise FileExistsError(f"{target}: the Cargo removal lock could not be released")


def reset_numbered_copy_cargo(path: Path, *, recreate: bool = False) -> bool:
    """Remove Cargo output and record its stage under the numbered copy lock."""
    root = build_root()
    target = path / "target"
    with (build_folder_lock.folder_parent(path, root, create=False) as directory,
          authorized_removal_parent(target) as parent, ExitStack() as names):
        _current_copy_lock(path, directory)
        fields = _read_folder_lease(path, directory)
        identity = _recorded_directory(fields, "copy")
        hidden = removal_stage_path(target)
        saved = _copy_cargo_stage(target, fields)
        stages = (hidden,) if saved is None else (hidden, saved[1])
        _ = names.enter_context(hold_removal_names(target, parent, *stages))
        if saved is not None:
            _recover_copy_cargo(target, parent, identity, saved[0])

        def record_stage(tree: CheckedRemovalTree) -> None:
            if (CopyDirectoryIdentity.from_stat(os.fstat(tree.parent)) != identity
                    or not build_folder_lock.parent_current(target, tree.parent)):
                raise ValueError(f"{target}: the numbered copy changed")
            fields[_CARGO_REMOVAL] = StagedRemoval.from_tree(tree).fields()
            _publish_lease(path, directory, fields)

        if not remove_build_folder(target, parent=parent, wait=False, before_stage=record_stage, reserved_stage=hidden):
            return False
        if _CARGO_REMOVAL in fields:
            del fields[_CARGO_REMOVAL]
            _publish_lease(path, directory, fields)
        if recreate:
            parent.recheck(target)
            os.mkdir(target.name, dir_fd=parent.directory)
        return True


def record_numbered_copy_source(path: Path, source: Path, commit: str) -> None:
    """Publish the prepared commit while the maker holds the numbered copy lock."""
    form = _record_numbered_copy_path(path)
    with build_folder_lock.folder_parent(path, build_root(), create=False) as directory:
        _current_copy_lock(path, directory)
        record = _numbered_copy_record(path, form, directory)
        if not isinstance(record, NumberedCopySource) or record.source != source.resolve(strict=True):
            raise ValueError(f"{path}: the prepared checkout does not match the lease")
        head = git_files.head(git_files.at(path))
        if not _COMMIT_ID.fullmatch(commit) or not isinstance(head, git_files.DetachedHead) or head.commit != commit:
            raise ValueError(f"{path}: the prepared checkout does not match the requested commit")
        fields = _read_folder_lease(path, directory)
        _copy_identity_fields(fields, record)
        fields.update(commit=commit, ready=True)
        _publish_lease(path, directory, fields)

def mark_numbered_copy_removal(copy: NumberedCopySource, *, parent: AuthorizedRemovalParent | None = None,
                               stage: StagedRemoval | None = None) -> None:
    """Record removal intent while the remover holds the numbered copy lock."""
    path = copy.path
    form = _record_numbered_copy_path(path)
    with ExitStack() as opened:
        if parent is None:
            parent = opened.enter_context(authorized_removal_parent(path))
        parent.check_current(path)
        _check_removal_sidecars(path, parent)
        directory = parent.directory
        _current_copy_lock(path, directory)
        current = _numbered_copy_record(path, form, directory, parent=parent)
        if isinstance(current, NumberedCopyRemovalPending) and stage is not None:
            current = current.copy
        if current != copy:
            raise ValueError(f"{path}: the numbered copy source changed")
        fields = _read_folder_lease(path, directory, authorized=parent)
        _copy_identity_fields(fields, copy)
        if stage is not None:
            if (stage.device, stage.inode) != (copy.checkout_identity.device, copy.checkout_identity.inode):
                raise ValueError(f"{path}: the numbered copy stage identity changed")
            fields.update(stage.fields())
        fields["removing"] = True
        _write_numbered_removal_lease(path, parent, fields)


def save_numbered_registration_removal(copy: NumberedCopySource, parent: AuthorizedRemovalParent,
                                      removal: SavedRegistrationRemoval | Literal[NumberedRegistrationRemoval.REMOVED]) -> None:
    """Sync the registration removal state while the copy lock is held."""
    path = copy.path
    parent.check_current(path)
    _current_copy_lock(path, parent.directory)
    fields = _read_folder_lease(path, parent.directory, authorized=parent)
    form = _record_numbered_copy_path(path)
    record = _validate_numbered_copy_record(path, form, parent.directory, fields, parent=parent)
    if not isinstance(record, NumberedCopyRemovalPending) or record.copy != copy:
        raise RemovalTreeChanged(f"{path}: the saved removal changed")
    if isinstance(removal, SavedRegistrationRemoval):
        fields["registration_removal"] = {
            **removal.stage.fields(), "worktrees_device": removal.worktrees.device,
            "worktrees_inode": removal.worktrees.inode,
            "ready_to_unlink": removal.phase is RegistrationRemovalPhase.READY_TO_UNLINK,
        }
    else:
        _ = fields.pop("registration_removal", None)
        fields["registration_removed"] = _registration_identity_fields(copy.git_identity)
    _write_numbered_removal_lease(path, parent, fields)


def _write_numbered_removal_lease(path: Path, parent: AuthorizedRemovalParent,
                                  fields: Mapping[str, object]) -> None:
    name = lease_path(path).name
    tracked = _removal_metadata.get().get((parent.directory, path.name))
    before_publish = None
    on_publish = None
    if tracked is not None:
        lease, expected = tracked

        def require_current() -> None:
            if lease.removal_metadata(parent) != expected:
                raise RemovalTreeChanged(f"{path}: the removal sidecars changed")

        def record_identity(info: os.stat_result) -> None:
            expected[name] = (info.st_dev, info.st_ino, info.st_ctime_ns)
            require_current()

        before_publish = require_current
        on_publish = record_identity
    write_checked_removal_text(parent, name, json.dumps(fields) + "\n",
                               before_publish=before_publish, on_publish=on_publish)


NUMBERED_COPY_LOCK_ENV = "NUMBERED_COPY_LOCK_FD"


@dataclass(frozen=True)
class NumberedCopyUseLease:
    """The reader holds the copy and can pass its descriptor to a child."""

    source: NumberedCopySource
    pass_fds: tuple[int, ...]

    @property
    def environment(self) -> Mapping[str, str]:
        return {NUMBERED_COPY_LOCK_ENV: str(self.pass_fds[0])}


@dataclass(frozen=True)
class NumberedCopyUseRefused:
    """The reader cannot hold this numbered copy."""

    reason: str


@contextmanager
def numbered_copy_use_lease(path: Path) -> Generator[NumberedCopyUseLease | NumberedCopyUseRefused]:
    """Hold a free copy for reading or reuse the inherited owner lock."""
    with ExitStack() as stack:
        try:
            form = _record_numbered_copy_path(path)
            floor = stack.enter_context(mac_numbered_copy_lease(form.repo))
            claims = stack.enter_context(build_folder_use(path))
            directory = stack.enter_context(build_folder_lock.folder_parent(path, build_root(), create=False))
            inherited = next((str(fd) for fd, held in _locks.items() if held == path),
                             os.environ.get(NUMBERED_COPY_LOCK_ENV, ""))
            descriptor = build_folder_lock.open_lock(path, directory, create=False)
            _ = stack.callback(os.close, descriptor)
            has_inherited_lock = False
            if inherited.isdecimal():
                with suppress(OSError, OverflowError):
                    if build_folder_lock.lock_current(path, directory, int(inherited)):
                        descriptor = os.dup(int(inherited))
                        _ = stack.callback(os.close, descriptor)
                        has_inherited_lock = True
            if not _take_lock(descriptor, fcntl.LOCK_EX, wait=False) or not build_folder_lock.lock_current(path, directory, descriptor):
                raise BlockingIOError(f"{path}: numbered copy is busy")
            record = _numbered_copy_record(path, form, directory)
            if (not isinstance(record, NumberedCopySource)
                    or (not has_inherited_lock and _copy_is_kept(path, directory))
                    or _read_folder_lease(path, directory).get("ready") is not True):
                raise ValueError(f"{path}: no available numbered copy source")
            result = NumberedCopyUseLease(record, (descriptor, *claims, *floor))
        except (OSError, ValueError, RuntimeError) as error:
            yield NumberedCopyUseRefused(str(error))
        else:
            yield result


@dataclass(frozen=True)
class KnownFolderLease:
    """A held copy has a complete owner record."""

    path: Path
    pid: int
    process_start: str
    start_time: datetime
    unit: str
    repository: str
    commit: str
    last_use: datetime


@dataclass(frozen=True)
class UnknownFolderLease:
    """A copy or its parent has an unknown lock state or owner."""

    path: Path
    reason: str


HeldFolderLease = KnownFolderLease | UnknownFolderLease


def _lease_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing lease time")
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise ValueError("lease time has no time zone")
    return date


def _copy_owner_record(path: Path, form: BuildCopy, fields: dict[str, object]) -> KnownFolderLease:
    pid = fields.get("pid")
    identity = fields.get("process_start")
    commit = fields.get("commit")
    if (type(pid) is not int or pid <= 0 or not isinstance(identity, str) or not identity
            or not isinstance(commit, str) or not _COMMIT_ID.fullmatch(commit)
            or fields.get("unit") != form.unit or fields.get("repository") != form.repo
            or fields.get("released") is not False):
        raise ValueError("incomplete owner record")
    return KnownFolderLease(path, pid, identity, _lease_time(fields.get("start_time")),
                            form.unit, form.repo, commit, _lease_time(fields.get("last_use")))


USER_REMOVAL_ROOTS = build_folder_lock.USER_REMOVAL_ROOTS
BUILD_ROOT_EXCEPTIONS = USER_REMOVAL_ROOTS | frozenset({
    _UNIT_LOCKS, _CLAIM_LOCKS, "sccache", "session", "lost+found", "old-cargo", "old-paths", "old-claude",
})


def excluded_build_root_child(name: str) -> bool:
    """Identify root entries that the copy inventories must skip."""
    return name in BUILD_ROOT_EXCEPTIONS or name.startswith("old-") or name in ("cargo", "paths", "hana-ci")


def copy_numbers(parent: Path) -> dict[int, bool]:
    """List copy numbers and whether each has a directory."""
    numbers: dict[int, bool] = {}
    with os.scandir(parent) as entries:
        for entry in entries:
            name = metadata_folder_name(entry.name)
            try:
                number = _parse_number(name)
            except ValueError:
                continue
            numbers[number] = numbers.get(number, False) or (name == entry.name and entry.is_dir(follow_symlinks=False))
    return numbers


def _copy_leases_in_unit(unit: Path, root: Path, timing: build_folder_lock.ProbeTiming) -> Iterator[HeldFolderLease]:
    try:
        numbers = copy_numbers(unit)
    except OSError as error:
        yield UnknownFolderLease(unit, str(error))
        return
    for number in sorted(numbers):
        path = unit / str(number)
        try:
            with build_folder_lock.folder_parent(path, root, create=False) as directory:
                descriptor = build_folder_lock.open_lock(path, directory, create=False)
                try:
                    free = build_folder_lock.take_lock(descriptor, fcntl.LOCK_EX, timing)
                    if not build_folder_lock.lock_current(path, directory, descriptor):
                        raise ValueError("lock changed during the read")
                    try:
                        entry = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        if not stat.S_ISDIR(entry.st_mode):
                            raise ValueError("copy is not a directory")
                    if free:
                        continue
                    form = BuildCopy(unit.parent.name, unit.name, number)
                    fields = _read_folder_lease(path, directory)
                    owner = _copy_owner_record(path, form, fields)
                finally:
                    os.close(descriptor)
            yield owner
        except (OSError, ValueError, RuntimeError) as error:
            yield UnknownFolderLease(path, str(error))


def copy_unit_folders(root: Path, *,
                      exclude_root_child: Callable[[str], bool] = BUILD_ROOT_EXCEPTIONS.__contains__
                      ) -> Iterator[Path | UnknownFolderLease]:
    """List unit directories or report the directory whose state is unreadable."""
    try:
        repositories = list(root.iterdir())
    except FileNotFoundError:
        return
    except OSError as error:
        yield UnknownFolderLease(root, str(error))
        return
    for repo in repositories:
        if exclude_root_child(repo.name) or is_temporary_build_folder(repo):
            continue
        try:
            if not stat.S_ISDIR(repo.lstat().st_mode):
                continue
            units = list(repo.iterdir())
        except OSError as error:
            yield UnknownFolderLease(repo, str(error))
            continue
        for unit in units:
            if unit.name in ("ci", "main") or is_temporary_build_folder(unit):
                continue
            try:
                mode = unit.lstat().st_mode
            except OSError as error:
                yield UnknownFolderLease(unit, str(error))
                continue
            if stat.S_ISDIR(mode):
                yield unit


def held_folder_leases() -> Iterator[HeldFolderLease]:
    """List held copies and paths whose lease state is unknown."""
    settings = _settings()
    root = Path(settings.text("roots.build")).expanduser()
    timing = _probe_timing(wait=False, settings=settings)
    for unit in copy_unit_folders(root):
        if isinstance(unit, UnknownFolderLease):
            yield unit
        else:
            yield from _copy_leases_in_unit(unit, root, timing)


def copy_folders(root: Path) -> Iterator[tuple[Path, BuildCopy]]:
    """List existing copy directories for the disk reports."""
    for unit in copy_unit_folders(root):
        if isinstance(unit, UnknownFolderLease):
            continue
        try:
            numbers = copy_numbers(unit)
        except OSError:
            continue
        for number, exists in numbers.items():
            if exists:
                yield unit / str(number), BuildCopy(unit.parent.name, unit.name, number)


@dataclass(frozen=True)
class KeptCopy:
    path: Path
    reason: str
    kept_since: datetime


@dataclass(frozen=True)
class Clear:
    pass


@dataclass(frozen=True)
class NotClear:
    reason: str


@dataclass(frozen=True)
class CheckFailed:
    reason: str


KeptCopyCheck = Clear | NotClear | CheckFailed


class CheckoutProcessScan(Protocol):
    def check_checkout(self, checkout: Path, /) -> KeptCopyCheck: ...


@contextmanager
def _open_copy_directory(path: str, parent: int) -> Generator[int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _kept_copy_metadata(path: Path, info: os.stat_result, *, list_unreadable: bool) -> KeptCopy:
    reason = ""
    regular = stat.S_ISREG(info.st_mode)
    if not regular or info.st_nlink != 1:
        reason = f"{copy_keep_file(path)}: the keep file must be a regular file with one link"
        if not list_unreadable or not regular or info.st_nlink < 2:
            raise ValueError(reason)
    elif info.st_size == 0:
        raise ValueError(f"{copy_keep_file(path)}: the keep file is empty")
    return KeptCopy(path, reason, datetime.fromtimestamp(info.st_mtime, timezone.utc))


def _read_kept_copy(path: Path, directory: int, *, list_unreadable: bool = False) -> KeptCopy:
    marker = copy_keep_file(path)
    info = os.stat(marker.name, dir_fd=directory, follow_symlinks=False)
    row = _kept_copy_metadata(path, info, list_unreadable=list_unreadable)
    if row.reason:
        return row
    try:
        descriptor = os.open(marker.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as error:
        if not list_unreadable:
            raise
        info = os.stat(marker.name, dir_fd=directory, follow_symlinks=False)
        row = _kept_copy_metadata(path, info, list_unreadable=True)
        return replace(row, reason=row.reason or f"the keep file could not be read: {error}")
    with os.fdopen(descriptor, encoding="utf-8") as reason:
        row = _kept_copy_metadata(path, os.fstat(reason.fileno()), list_unreadable=list_unreadable)
        if row.reason:
            return row
        try:
            text = reason.read().strip()
        except (OSError, UnicodeDecodeError) as error:
            if not list_unreadable:
                raise
            text = f"the keep file could not be read: {error}"
        return replace(row, reason=text)


def _kept_copies_in_unit(unit: Path, directory: int) -> Iterator[KeptCopy]:
    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.name.endswith(".keep") or not entry.is_file(follow_symlinks=False):
                continue
            name = entry.name.removesuffix(".keep")
            with suppress(OSError, ValueError, OverflowError):
                path = unit / _folder_number(_parse_number(name))
                if stat.S_ISDIR(os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mode):
                    yield _read_kept_copy(path, directory, list_unreadable=True)


def _kept_copy_directories(parent: Path, directory: int, *, repositories: bool = False) -> Iterator[str]:
    with os.scandir(directory) as entries:
        children = {entry.name: entry for entry in entries}
        for name, entry in children.items():
            if repositories and excluded_build_root_child(name):
                continue
            if is_temporary_build_folder(parent / name, directory_entries=children):
                continue
            if entry.is_dir(follow_symlinks=False):
                yield name


def kept_build_copies(root: Path) -> list[KeptCopy]:
    """List numbered copies with keep files under this build root."""
    root = Path(os.path.abspath(root))
    kept: list[KeptCopy] = []
    with suppress(OSError), build_folder_lock.open_folder_parent(root / "1", Path(root.anchor), create=False) as directory:
        for repo in _kept_copy_directories(root, directory, repositories=True):
            with suppress(OSError), _open_copy_directory(repo, directory) as repository:
                for name in _kept_copy_directories(root / repo, repository):
                    unit = root / repo / name
                    if not isinstance(parse_resolved_form(unit / "1", root), BuildCopy):
                        continue
                    with suppress(OSError), _open_copy_directory(name, repository) as unit_directory:
                        kept.extend(_kept_copies_in_unit(unit, unit_directory))
    return sorted(kept, key=lambda copy: copy.path)


def recheck_kept_copy(copy: KeptCopy, scan: CheckoutProcessScan) -> KeptCopyCheck:
    """Check a kept copy against the supplied scan while holding its folder lock."""
    path = copy.path
    try:
        with build_folder_lock.folder_parent(path, path.parents[2], create=False) as directory:
            descriptor = build_folder_lock.open_lock(path, directory, create=False)
            try:
                if not build_folder_lock.take_lock(descriptor, fcntl.LOCK_EX, build_folder_lock.NO_WAIT):
                    return CheckFailed("the folder lock is held")
                if not build_folder_lock.lock_current(path, directory, descriptor):
                    return CheckFailed("the folder lock file changed")
                folder = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISDIR(folder.st_mode) or _read_kept_copy(path, directory) != copy:
                    return CheckFailed("the kept copy changed")
                if not build_folder_lock.parent_current(path, directory):
                    return CheckFailed("the kept copy parent changed")
                return scan.check_checkout(path)
            finally:
                os.close(descriptor)
    except (OSError, ValueError, RuntimeError, OverflowError, IndexError) as error:
        return CheckFailed(str(error))


def removed_copy_pair(path: Path) -> bool:
    """Check that a numbered copy folder is gone, that no removal is pending, and that no process holds its lock.

    A removal of the folder by hand, or the end of a process that was killed, leaves the lock and lease pair.
    That copy uses no Git objects, so it is not a borrower. A maker holds the lock while it creates the copy.
    A pending removal keeps its record, because its Git directory can remain.
    """
    try:
        with build_folder_lock.folder_parent(path, build_root(), create=False) as directory:
            if _folder_exists(path, directory) or _read_folder_lease(path, directory).get("removing") is True:
                return False
            try:
                descriptor = build_folder_lock.open_lock(path, directory, create=False)
            except FileNotFoundError:
                return not _folder_exists(path, directory)
            try:
                return (_take_lock(descriptor, fcntl.LOCK_EX, wait=False)
                        and build_folder_lock.lock_current(path, directory, descriptor)
                        and not _folder_exists(path, directory))
            finally:
                os.close(descriptor)
    except (OSError, ValueError):
        return False


def remove_copy_pair(path: Path, *, parent: AuthorizedRemovalParent,
                     before_release: Callable[[Path], None] | None = None) -> bool:
    """Remove the pair of an absent copy without discarding a saved removal."""
    _ = _record_numbered_copy_path(path)

    def check_pending(path: Path) -> None:
        fields = leftover_lease_fields(path, parent=parent)
        if fields.get("removing") is True:
            raise RemovalTreeChanged(f"{path}: a numbered copy removal is pending")
        if before_release is not None:
            before_release(path)

    return release_removed_folder(path, parent=parent, before_release=check_pending) in (
        FolderPairRelease.RELEASED, FolderPairRelease.PAIR_ABSENT)


def numbered_copy_records() -> Iterator[NumberedSourceEvidence]:
    """List numbered copy records, including interrupted removals and unreadable entries."""
    for unit in copy_unit_folders(build_root()):
        if isinstance(unit, UnknownFolderLease):
            yield UnreadableNumberedCopySource(unit.path, unit.reason)
            continue
        try:
            numbers = copy_numbers(unit)
        except OSError as error:
            yield UnreadableNumberedCopySource(unit, str(error))
            continue
        for number in sorted(numbers):
            path = unit / str(number)
            if not numbers[number] and removed_copy_pair(path):
                continue
            record = numbered_copy_record(path)
            if not isinstance(record, NoNumberedCopySource):
                yield record
            elif numbers[number] and any(os.path.lexists(entry) for entry in (
                    lease_path(path), path.with_suffix(".lock"), path / ".git")):
                yield UnreadableNumberedCopySource(path, "numbered copy has no source record")


def _write_lease(path: Path, directory: int, spec: BuildFolderSpec, *, request: _AllocationRequest,
                 released: bool = False,
                 ready: bool = True, copy_fields: Iterable[tuple[str, object]] = (),
                 registration: FixedCheckoutRegistrationState = _FIXED_CHECKOUT_NOT_REGISTERED) -> None:
    now = datetime.now(timezone.utc).isoformat()
    record: dict[str, object] = {"showrunner": spec.showrunner, "unit": spec.unit or spec.owner,
              "work": spec.work, "purpose": spec.purpose, "pid": spec.owner_pid or os.getpid(),
              "start_time": now}
    if spec.kind == "fixed-repository":
        record.update(machine=spec.machine, repository=spec.repository)
        _set_fixed_lease_registration(record, registration)
    if isinstance(request, TestRunFolder):
        record.update(test_run=True, released=False)
        pid = spec.owner_pid or os.getpid()
        started = (process_start.proc_table_start(pid, Path("/proc")) if os.uname().sysname == "Linux"
                   else process_start.process_start(pid))
        if isinstance(started, process_start.Started):
            record["process_start"] = started.start
    if spec.kind == "copy" and isinstance(spec.copy_checkout, CopyCheckout):
        if released:
            record = _read_folder_lease(path, directory)
        else:
            started = process_start.process_start(spec.owner_pid or os.getpid())
            if isinstance(started, (process_start.Started, process_start.Zombie)):
                record["process_start"] = started.start
        record["released"] = released and not _copy_is_kept(path, directory)
        record.update(machine=spec.machine, repository=spec.repository, last_use=now)
        if not released:
            record.update(commit=spec.copy_checkout.commit, ready=ready)
            record.update(copy_fields)
    _publish_lease(path, directory, record)


def _publish_lease(path: Path, directory: int, record: Mapping[str, object]) -> None:
    import json
    import secrets

    name = path.name + ".lease.json"
    try:
        existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(existing.st_mode):
            raise OSError(errno.ELOOP, "a build folder lease cannot be a symbolic link", name)
        # A concurrent os.replace can unlink the lease after this lookup, so no link is not a fault.
        if not stat.S_ISREG(existing.st_mode) or existing.st_nlink > 1:
            raise ValueError("a build folder lease must be a regular file with one link")
    text = json.dumps(record) + "\n"
    temporary = name + "." + secrets.token_hex(8) + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "w") as output:
            _ = output.write(text)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


@dataclass(frozen=True)
class _TemporaryFolderRequest:
    """The temporary folder request retains its cleanup stack."""
    request: UniqueBuildFolder | BuildFolderSpec
    cleanup: ExitStack
    keep_on_exit: Callable[[], bool] | Literal["remove"]


@dataclass(frozen=True)
class _FixedRepositoryFolder:
    """Request a fixed folder with a form from the settings reader."""

    form: FixedRepositoryBuildFolders
    parent: Path
    repository: str
    unit: str
    checkout_source: FixedCheckoutSource | Literal["folder-only"]


_AllocationRequest = BuildFolderRequest | BuildFolderSpec | _TemporaryFolderRequest | _FixedRepositoryFolder


def _request_spec(request: _AllocationRequest) -> BuildFolderSpec:
    if isinstance(request, _TemporaryFolderRequest):
        return _request_spec(request.request)
    if isinstance(request, _FixedRepositoryFolder):
        return BuildFolderSpec(kind="fixed-repository", parent=request.parent, suffix_length=0,
                               repository=request.repository, machine=request.form.machine, owner=request.unit)
    if isinstance(request, BuildFolderSpec):
        if request.kind == "fixed-repository":
            raise InvalidFolderForm("a fixed repository folder needs a configured build folder form")
        return request
    if isinstance(request, MainOutput):
        return BuildFolderSpec(kind="main", parent=build_root(), repository=request.repo, suffix_length=0)
    if isinstance(request, (LinkedEditableRepository, RemoteEditableRepository)):
        path = request.path.expanduser().absolute()
        if isinstance(request, RemoteEditableRepository) and request.depth < 1:
            raise ValueError("an editable clone needs a positive depth")
        return BuildFolderSpec(kind="editable", parent=path.parent, purpose=path.name, suffix_length=0)
    else:
        stable = isinstance(request, StableOwnerFolder)
        name = request.name if isinstance(request, StableOwnerFolder) else request.prefix
        _check_name(name)
        if stable and not name:
            raise ValueError("a stable build folder needs an owner name")
        spec = BuildFolderSpec(kind="legacy-stable" if stable else "legacy-unique", parent=_parent(request.parent),
                               purpose=name, suffix_length=_settings().whole("names.suffix_length"))
        return spec


def _stable_folder(spec: BuildFolderSpec) -> bool:
    return spec.kind in ("standing", "editable", "main", "mirror", "target", "legacy-stable", "copy",
                         "fixed-repository")


FolderCreationNotice = Callable[[Path, os.stat_result], None] | Literal["untracked"]


def _linked_source_stores(source: Path) -> tuple[tuple[Path, int, int], ...]:
    source = source.expanduser().resolve()
    require_no_removal_mark(source)
    _reject_staged_allocation(source)
    try:
        checkout = git_files.locate(source)
    except git_files.NotACheckout:
        require_no_removal_mark(source)
        if (source / "HEAD").is_file() and (source / "objects").is_dir():
            info = source.stat()
            return ((source, info.st_dev, info.st_ino),)
        return ()
    return tuple((path, info.st_dev, info.st_ino) for path, info in (
        (checkout.git_dir, checkout.git_dir_status), (checkout.common_dir, checkout.common_dir_status)))


@dataclass(frozen=True)
class AllocateFolderOnly:
    """Allocate a folder for use by the caller."""


@dataclass(frozen=True)
class AllocateCommandFolder:
    """Keep the folder's publication hold through command execution."""


CommandFolderUse = AllocateFolderOnly | AllocateCommandFolder
ALLOCATE_FOLDER_ONLY = AllocateFolderOnly()


def create_build_folder(request: _AllocationRequest, *,
                        on_create: FolderCreationNotice = "untracked",
                        command_use: CommandFolderUse = ALLOCATE_FOLDER_ONLY) -> Path:
    """Allocate a unique folder or retain an owner's folder."""
    original = request.request if isinstance(request, _TemporaryFolderRequest) else request
    spec = _request_spec(original)
    with ExitStack() as source_locks:
        descriptors: tuple[int, ...] = ()
        stores: tuple[Path, ...] = ()
        if isinstance(original, LinkedEditableRepository):
            identities = _linked_source_stores(original.source)
            stores = tuple(path for path, _, _ in identities)
            _ = source_locks.enter_context(hold_path_changes(stores))
            descriptors = source_locks.enter_context(linked_source_locks(original.source))
            if _linked_source_stores(original.source) != identities:
                raise ValueError(f"{original.source}: the Git source changed before allocation")
        return _create_build_folder(request, spec, descriptors, stores, on_create, command_use)


def _create_build_folder(request: _AllocationRequest,
                         spec: BuildFolderSpec, source_descriptors: tuple[int, ...], source_stores: tuple[Path, ...],
                         on_create: FolderCreationNotice,
                         command_use: CommandFolderUse) -> Path:
    original = request.request if isinstance(request, _TemporaryFolderRequest) else request
    if isinstance(original, LinkedEditableRepository) and isinstance(original.branch, ExistingWorktreeBranch):

        branch = subprocess.run(["git", "-C", str(original.source), "show-ref", "--verify", "--quiet",
                                 f"refs/heads/{original.branch.name}"], capture_output=True,
                                 timeout=repository_git_timeout(), pass_fds=source_descriptors)
        if branch.returncode:
            raise ValueError(f"existing worktree branch {original.branch.name!r} does not exist in {original.source}")
    editable_repository = isinstance(original, (LinkedEditableRepository, RemoteEditableRepository))
    stable = _stable_folder(spec)
    exclusive_copy = spec.kind in ("copy", "fixed-repository")
    # Only a name with a random part gets a new name on a clash; a tool name is fixed per request.
    renamed = not stable and not (spec.suffix or spec.work) and spec.kind != "tool"
    descriptor = -1
    try:
        with ExitStack() as allocation_scope, ExitStack() as folder_use:
            parents = request.cleanup if isinstance(request, _TemporaryFolderRequest) else allocation_scope
            directories: dict[Path, AuthorizedRemovalParent] = {}
            retry_parent = False
            allocation: BuildFolderSpec = spec
            while True:
                if not retry_parent:
                    allocation = (replace(spec, work=_new_suffix(spec.suffix_length, _settings()))
                                  if spec.kind != "copy" and (spec.showrunner or spec.unit)
                                  and not spec.work else spec)
                path = (original.path.expanduser().absolute()
                        if isinstance(original, (LinkedEditableRepository, RemoteEditableRepository))
                        else build_folder_path(allocation))
                _reject_staged_allocation(path)
                folder_use.close()
                cleanup_stage = (None if isinstance(original, LinkedEditableRepository) or spec.kind == "copy"
                                 else removal_stage_path(path))
                mutation_names = (path,) if cleanup_stage is None else (path, cleanup_stage)
                gate = gate_root_for(path) or _standalone_gate_root(path, configured=True)
                if gate is None and (isinstance(original, GateSuiteFolder) or spec.kind == "gate"):
                    gate = gate_module_boundary(path.parent)
                keep_release_prefix = isinstance(request, _TemporaryFolderRequest) and isinstance(original, TestRunFolder)
                shared_names = path_change_names((path,), gate=gate) if keep_release_prefix else ()
                changed = (cleanup_stage,) if keep_release_prefix and cleanup_stage is not None else mutation_names
                changed_names = path_change_names(changed, gate=gate)
                if not any(name.root == gate for name in (*changed_names, *shared_names)):
                    gate = None
                if gate is not None:
                    _ = folder_use.enter_context(host_publications())
                prefix = folder_use.enter_context(ExitStack())
                _ = prefix.enter_context(hold_publication_names(
                    changed_names, shared=shared_names, extend=True,
                    wait=not exclusive_copy and not isinstance(original, UniqueBuildFolder)))
                claims = folder_use.enter_context(build_folder_creation(path, publish_lease=True))
                parent = directories.get(path.parent)
                if parent is None:
                    parent = parents.enter_context(authorized_removal_parent(path, root=gate or spec.parent,
                        create=stable or not isinstance(original, UniqueBuildFolder)))
                    directories[path.parent] = parent
                directory = parent.directory
                _check_removal_sidecars(path, parent)
                try:
                    descriptor = build_folder_lock.open_lock(path, directory, create=True)
                except FileNotFoundError:
                    if not retry_parent and not build_folder_lock.parent_current(path, directory):
                        del directories[path.parent]
                        retry_parent = True
                        continue
                    if spec.kind != "copy" or retry_parent:
                        raise
                    del directories[path.parent]
                    continue
                made_inode: os.stat_result | None = None
                allocated: os.stat_result | None = None
                new_folder = False
                registration: FixedCheckoutRegistrationState = FixedCheckoutNotRegistered()
                try:
                    if not _take_lock(descriptor, fcntl.LOCK_SH if stable and not exclusive_copy and not editable_repository else fcntl.LOCK_EX,
                                      wait=not exclusive_copy and not isinstance(original, UniqueBuildFolder)):
                        if renamed:
                            continue
                        raise BlockingIOError(errno.EWOULDBLOCK, "build folder is held", str(path))
                    build_folder_lock.mark_lock(descriptor)
                    if not allocation_parent_current(path, directory):
                        if retry_parent:
                            raise FileNotFoundError(errno.ENOENT, "the build folder parent changed", str(path.parent))
                        del directories[path.parent]
                        retry_parent = True
                        continue
                    retry_parent = False
                    if not build_folder_lock.lock_current(path, directory, descriptor):
                        if spec.kind == "fixed-repository":
                            raise BlockingIOError(errno.EWOULDBLOCK, "the build folder lock changed", str(path))
                        if spec.kind == "copy":
                            del directories[path.parent]
                        continue
                    if isinstance(original, _FixedRepositoryFolder):
                        try:
                            registration = fixed_lease_registration(path, _read_folder_lease(path, directory))
                        except FileNotFoundError:
                            pass
                        if isinstance(registration, FixedCheckoutRegistering):
                            _require_new_fixed_registration(path, registration.source, registration.common_dir, started=True)
                        _check_unregistered_fixed_checkout(path, original.checkout_source, registration)
                        if _copy_is_kept(path, directory):
                            raise BlockingIOError(errno.EWOULDBLOCK, "the build folder is kept for cleanup", str(path))
                    try:
                        existing = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        existing = None
                    if existing is not None:
                        if editable_repository:
                            if not (isinstance(original, LinkedEditableRepository) and original.allow_empty
                                    and _empty_editable_destination(path, directory, existing)):
                                raise FileExistsError(errno.EEXIST, "editable repository destination is occupied", str(path))
                        if not stable:
                            if not renamed:
                                raise FileExistsError(errno.EEXIST, "build folder already exists", str(path))
                            continue
                        if not stat.S_ISDIR(existing.st_mode):
                            raise FileExistsError(errno.EEXIST, "build folder is not a directory", str(path))
                    copy_fields: dict[str, object] = {}
                    checkout_ready = False
                    if spec.kind == "copy" and isinstance(spec.copy_checkout, CopyCheckout):
                        if existing is not None:
                            checkout_ready = _prepare_copy_reuse(path, directory, spec, copy_fields, folder_use)
                        else:
                            try:
                                lease = _read_folder_lease(path, directory)
                            except FileNotFoundError:
                                lease = {}
                            except (OSError, ValueError) as error:
                                raise FileExistsError(f"{path}: copy lease cannot be read") from error
                            if "source_path" in lease or "removing" in lease or _copy_is_kept(path, directory):
                                raise FileExistsError(f"{path}: a recorded copy checkout is missing")
                        if existing is None or not checkout_ready:
                            try:
                                source_descriptors = allocation_scope.enter_context(linked_source_locks(spec.copy_checkout.source))
                            except BlockingIOError as error:
                                raise CopySourceBusy(errno.EWOULDBLOCK, f"copy source is busy: {error}",
                                                     str(spec.copy_checkout.source)) from error
                    new_folder = existing is None
                    if spec.kind != "copy":
                        _write_lease(path, directory, allocation, request=original, registration=registration)
                    if existing is None:
                        mode = original.mode if isinstance(original, StableOwnerFolder) else 0o777 if stable and spec.kind != "main" else 0o700
                        try:
                            os.mkdir(path.name, mode=mode, dir_fd=directory)
                            made_inode = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                        except FileExistsError:
                            if not stable or editable_repository or exclusive_copy:
                                raise
                            if not stat.S_ISDIR(os.stat(path.name, dir_fd=directory, follow_symlinks=False).st_mode):
                                raise
                    allocated = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                    if isinstance(original, GateSuiteFolder):
                        if made_inode is None or not stat.S_ISDIR(allocated.st_mode) or not os.path.samestat(made_inode, allocated):
                            raise OSError(errno.ESTALE, "the gate suite folder changed during allocation", str(path))
                        original.owner.publish(path, directory, allocated)
                    if isinstance(original, (LinkedEditableRepository, RemoteEditableRepository)):

                        if isinstance(original, LinkedEditableRepository):
                            command = ["git", "-C", str(original.source), "worktree", "add"]
                            if isinstance(original.branch, DetachedWorktreeCommit):
                                command.extend(("--detach", "--lock", "--reason", original.branch.lock_reason,
                                                "--", str(path), original.branch.commit))
                            else:
                                command.extend((str(path), original.branch.name))
                        else:
                            command = ["git", "clone", "--depth", str(original.depth), "--branch", original.ref,
                                       "--", original.url, str(path)]
                        try:
                            if isinstance(original, LinkedEditableRepository) and isinstance(original.branch, NewWorktreeBranch):
                                with child_publication_descriptors((path, *source_stores), (*source_descriptors, *claims),
                                        repository=original.source) as inherited:
                                    _ = subprocess.run(["git", "-C", str(original.source), "branch", "--",
                                                        original.branch.name, original.branch.start_point], check=True,
                                                        capture_output=True, text=True, timeout=repository_git_timeout(),
                                                        pass_fds=inherited)
                            repository = original.source if isinstance(original, LinkedEditableRepository) else None
                            with child_publication_descriptors((path, *source_stores), (*source_descriptors, *claims),
                                    repository=repository) as inherited:
                                _ = subprocess.run(command, check=True, capture_output=True, text=True,
                                                   timeout=repository_git_timeout(), pass_fds=inherited)
                        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                            detail: str | bytes = (str(error) if isinstance(error, OSError)
                                                   else cast(str | bytes, error.stderr or str(error)))
                            if isinstance(detail, bytes):
                                detail = detail.decode(errors="replace")
                            raise OSError(errno.EIO, f"git repository creation failed: {detail.strip()}", str(path)) from error
                        if made_inode is not None and callable(on_create):
                            on_create(path, made_inode)
                        _publish_lease(path, directory, {**_read_folder_lease(path, directory), "released": True})
                        return path
                    if spec.kind == "copy" and isinstance(spec.copy_checkout, CopyCheckout):
                        if not checkout_ready:
                            _copy_creation_fields(path, allocated, spec.copy_checkout.source, copy_fields)
                        _write_lease(path, directory, allocation, request=original, ready=False, copy_fields=copy_fields.items())
                    if (spec.kind == "copy" and isinstance(spec.copy_checkout, CopyCheckout)
                            and (new_folder or not checkout_ready)):
                        locks = (descriptor, *held_build_folder_descriptors(), *source_descriptors, *claims)
                        with child_publication_descriptors((path,), locks, repository=spec.copy_checkout.source) as inherited:
                            _ = subprocess.run(["git", "-C", str(spec.copy_checkout.source), "worktree", "add",
                                                "--detach", str(path), spec.copy_checkout.commit], check=True,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               pass_fds=inherited, timeout=repository_git_timeout())
                        form = BuildCopy(spec.repository, spec.unit, spec.number)
                        record = _numbered_copy_record(path, form, directory)
                        if not isinstance(record, NumberedCopySource):
                            raise ValueError(f"{path}: copy registration has no source record")
                        fields = _read_folder_lease(path, directory)
                        _copy_identity_fields(fields, record)
                        _publish_lease(path, directory, fields)
                    if made_inode is not None and callable(on_create):
                        on_create(path, made_inode)
                    os.set_inheritable(descriptor, True)
                    _register_build_lock(descriptor, path)
                    if isinstance(request, _TemporaryFolderRequest):
                        test_run_owner = os.getpid() if isinstance(original, TestRunFolder) else "not-test-run"
                        release_hold = None
                        if keep_release_prefix:
                            # A child can keep the maker lock through the release write.
                            release_hold = request.cleanup.enter_context(prefix.pop_all())
                        elif isinstance(command_use, AllocateCommandFolder):
                            _ = request.cleanup.enter_context(prefix.pop_all())
                        retains_prefix = keep_release_prefix or isinstance(command_use, AllocateCommandFolder)
                        _ = request.cleanup.callback(_finish_temporary, path, parent, allocated,
                                                     descriptor=descriptor, temporary=not stable,
                                                     test_run_owner=test_run_owner,
                                                     release_hold=release_hold,
                                                     release_stage=cleanup_stage if retains_prefix else None,
                                                     keep_on_exit=request.keep_on_exit, gate=gate)
                    return path
                except BaseException:
                    _forget_build_lock(descriptor)
                    if isinstance(original, LinkedEditableRepository) or spec.kind == "copy":
                        if allocated is not None:
                            print(f"kept for a manual removal list: {path} (build_folders, checkout setup failed)",
                                  file=sys.stderr)
                    elif (cleanup_stage is not None
                          and (made_inode is not None or (new_folder and not stable))
                          and _take_lock(descriptor, fcntl.LOCK_EX)):
                        _remove_failed_allocation(path, parent, made_inode, descriptor, cleanup_stage)
                    raise
                finally:
                    if descriptor not in _locks:
                        closing = descriptor
                        descriptor = -1
                        os.close(closing)
    except BaseException:
        if descriptor >= 0:
            _release_build_folder(_locks[descriptor], descriptor=descriptor)
        raise


def _empty_editable_destination(path: Path, parent: int, expected: os.stat_result) -> bool:
    if not stat.S_ISDIR(expected.st_mode):
        return False
    descriptor = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        current = os.fstat(descriptor)
        return (current.st_dev, current.st_ino) == (expected.st_dev, expected.st_ino) and not os.listdir(descriptor)
    finally:
        os.close(descriptor)


def _remove_failed_allocation(path: Path, parent: AuthorizedRemovalParent, allocated: os.stat_result | None,
                              descriptor: int, stage: Path) -> None:
    try:
        parent.recheck(path)
        lease = HeldFolderRemovalLease(path, parent.directory, descriptor)
        metadata = lease.removal_metadata(parent)
        if allocated is not None:
            _ = _remove_folder(path, parent, allocated, repair_access=True, reserved_stage=stage)
        if not _folder_exists(path, parent.directory):
            lease.retire_removal_metadata(parent, metadata)
    except (OSError, ValueError) as error:
        print(f"kept for a manual removal list: {path} (build_folders, {error})", file=sys.stderr)


class RemovalTreeChanged(OSError):
    """The removal name no longer identifies the checked folder."""


@dataclass(frozen=True)
class AuthorizedRemovalParent:
    """Hold the root and the parent reached through it without crossing a mount."""

    root: Path
    root_descriptor: int
    path: Path
    directory: int
    mount: str
    build_root: Path
    protected_roots: tuple[int, ...]
    mounts: RemovalMountSnapshot

    def canonical(self, path: Path) -> Path:
        return self.path / path.name

    def for_target(self, path: Path) -> AuthorizedRemovalParent:
        """Use the held parent and scope its mount probes to this target."""
        target = self.canonical(path)
        mounts = replace(self.mounts, probe_regular_entries=any(
            point.is_relative_to(target) for point in self.mounts.linux_points))
        return replace(self, mounts=mounts)

    def protects(self, info: os.stat_result) -> bool:
        """Keep the build root, its ancestors and protected entries."""
        return ((info.st_dev, info.st_ino) in _directory_ancestors(self.protected_roots)
                or self.path in (self.build_root, Path("/build")) and info.st_uid != os.geteuid())

    def form(self, path: Path, *, scan_root: Path | None = None) -> ParsedFolder:
        """Read the checked layout without resolving the current pathname."""
        location = self.canonical(path) if scan_root is None else self.canonical(scan_root) / path.relative_to(scan_root)
        return parse_resolved_form(location, self.build_root)

    def check_current(self, path: Path) -> None:
        """Refuse a change to the selected parent name."""
        if not build_folder_lock.parent_current(self.canonical(path), self.directory):
            raise BuildFolderParentChanged(str(self.path))

    def recheck(self, path: Path) -> None:
        """Verify the path and mount of the held parent."""
        with authorized_removal_parent(path, root=self.root) as current:
            if (current.path != self.path or current.mount != self.mount
                    or not os.path.samestat(os.fstat(current.directory), os.fstat(self.directory))):
                raise RemovalTreeChanged(f"{path}: the removal parent changed")

    def check_linked_parent(self, enclosing: AuthorizedRemovalParent) -> None:
        """Check this parent from the directory that holds its outer lease."""
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", os.O_RDONLY)
        descriptor = os.open(self.path.name, flags, dir_fd=enclosing.directory)
        try:
            if (not os.path.samestat(os.fstat(self.directory), os.fstat(descriptor))
                    or self.mount != _removal_mount(descriptor)):
                raise RemovalTreeChanged(f"{self.path}: the mirror parent changed before the lease")
        finally:
            os.close(descriptor)

    def check_entry(self, name: str, *, probe_regular: bool = True) -> os.stat_result:
        """Read an entry without following links or crossing a mount."""
        _check_name(name)
        return _removal_entry(self.path / name, self.directory, self.mount, self.mounts, probe_regular=probe_regular)

    @contextmanager
    def open_child(self, name: str, expected: os.stat_result) -> Generator[AuthorizedRemovalParent]:
        """Hold a checked directory as the parent of its entries."""
        _check_name(name)
        path = self.path / name
        with ExitStack() as opened:
            descriptor = _open_removal_directory(path, self.directory, expected, opened, repair_access=False, mounts=self.mounts)
            yield replace(self, path=path, directory=descriptor)

    @contextmanager
    def scan_child(self, name: str, expected: os.stat_result) -> Generator[AuthorizedRemovalParent]:
        """Refuse a child directory that changes during inspection."""
        with self.open_child(name, expected) as child:
            yield child
            status = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
            if not os.path.samestat(expected, status):
                raise RemovalTreeChanged(f"{self.path / name}: directory changed during inspection")

    @contextmanager
    def enclosing_parent(self) -> Generator[AuthorizedRemovalParent]:
        """Hold the parent of this directory through the current descriptor."""
        if self.path == self.root:
            raise RemovalTreeChanged(f"{self.path}: the removal root is protected")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open("..", flags, dir_fd=self.directory)
        try:
            _check_removal_mount(self.path.parent, descriptor, self.mount, self.mounts)
            original = os.stat(self.path.name, dir_fd=descriptor, follow_symlinks=False)
            if not os.path.samestat(original, os.fstat(self.directory)):
                raise RemovalTreeChanged(f"{self.path}: the enclosing directory changed")
            mounts = replace(self.mounts, probe_regular_entries=any(
                point.is_relative_to(self.path) for point in self.mounts.linux_points))
            yield replace(self, path=self.path.parent, directory=descriptor, mounts=mounts)
        finally:
            os.close(descriptor)

    @contextmanager
    def open_file(self, name: str) -> Generator[int]:
        """Hold a regular file through the checked parent."""
        _check_name(name)
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise RemovalTreeChanged(f"{self.path / name}: expected a regular file")
            _check_removal_mount(self.path / name, descriptor, self.mount, self.mounts)
            yield descriptor
        finally:
            os.close(descriptor)

    def read_file(self, name: str) -> str:
        """Read a regular file through the checked parent."""
        with self.open_file(name) as descriptor, os.fdopen(descriptor, encoding="utf-8", closefd=False) as source:
            return source.read()

    def contains(self, name: str) -> bool:
        """Check for an entry through the held parent."""
        try:
            _ = self.check_entry(name)
        except FileNotFoundError:
            return False
        return True

    def unlink(self, name: str) -> None:
        """Remove an entry through the held parent. Ignore an absent entry."""
        _check_name(name)
        with suppress(FileNotFoundError):
            _ = self.check_entry(name)
            os.unlink(name, dir_fd=self.directory)


def _removal_mount(descriptor: int) -> str:
    from scripts.lib.removal_guard import Refused, mount_id

    try:
        return mount_id(descriptor)
    except (OSError, Refused) as error:
        raise RemovalTreeChanged("cannot verify the removal mount") from error


@dataclass(frozen=True)
class RemovalMountSnapshot:
    probe_regular_entries: bool
    linux_points: frozenset[Path]
    mac_points: frozenset[tuple[int, int]]


def _check_removal_mount(path: Path, descriptor: int, mount: str,
                         snapshot: RemovalMountSnapshot | None = None) -> None:
    if sys.platform == "linux":
        if _removal_mount(descriptor) != mount:
            raise RemovalTreeChanged(f"{path}: the removal crosses a mount")
    elif sys.platform == "darwin":
        info = os.fstat(descriptor)
        points = _removal_mount_points() if snapshot is None else snapshot.mac_points
        if (info.st_dev, info.st_ino) in points:
            raise RemovalTreeChanged(f"{path}: the removal crosses a mount")
    else:
        raise RemovalTreeChanged(f"{path}: cannot verify the removal mount")


def _removal_mount_points() -> frozenset[tuple[int, int]]:
    try:
        points = _mac_mount_points()
        if Path("/") not in points or any(not point.is_absolute() for point in points):
            raise ValueError("invalid mount table")
        return frozenset((info.st_dev, info.st_ino) for info in (point.stat() for point in points))
    except (OSError, ValueError) as error:
        raise RemovalTreeChanged("cannot verify the macOS mount table") from error


def _removal_entry(path: Path, directory: int, mount: str, snapshot: RemovalMountSnapshot | None = None, *,
                   probe_regular: bool = False) -> os.stat_result:
    info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    device = os.fstat(directory).st_dev
    if sys.platform == "linux":
        if (snapshot is not None and not probe_regular and not snapshot.probe_regular_entries
                and not stat.S_ISDIR(info.st_mode) and info.st_dev == device):
            return info
        descriptor = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
        try:
            _check_removal_mount(path, descriptor, mount, snapshot)
            return os.fstat(descriptor)
        finally:
            os.close(descriptor)
    points = _removal_mount_points() if snapshot is None else snapshot.mac_points
    if info.st_dev != device or (info.st_dev, info.st_ino) in points:
        raise RemovalTreeChanged(f"{path}: the removal crosses a mount")
    return info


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


_guest_removal_root: ContextVar[GuestRemovalRoot | NoGuestRemovalRoot] = ContextVar(
    "guest_removal_root", default=NoGuestRemovalRoot.UNSET)


@contextmanager
def use_guest_removal_root(root: GuestRemovalRoot) -> Generator[None]:
    """Allow the gate parent whose identity the guest launcher saved."""
    token = _guest_removal_root.set(root)
    try:
        yield
    finally:
        _guest_removal_root.reset(token)


@contextmanager
def verified_guest_removal_root(path: Path, identity: tuple[int, int], *,
                                host_root: HostGateRoot | None = None) -> Generator[None]:
    """Verify the guest bind and publish its mount ID to module subprocesses."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != identity:
            raise RemovalTreeChanged(f"{path}: the guest gate parent changed")
        root = GuestRemovalRoot(path, identity, _removal_mount(descriptor), host_root)
        fields = root.environment()
        previous = {name: os.environ[name] for name in fields if name in os.environ}
        os.environ.update(fields)
        try:
            with use_guest_removal_root(root):
                yield
        finally:
            for name in fields:
                _ = os.environ.pop(name, None)
            os.environ.update(previous)
    finally:
        os.close(descriptor)


def gate_module_boundary(path: Path, *, configured: bool = True) -> Path | None:
    """Select the shared boundary for a gate operation."""
    if path == _gate_publication_root.get():
        return path
    if (root := gate_root_for(path)) is not None:
        return root
    module = os.environ.get(GATE_MODULE_TEMP_DIR)
    run = active_test_run_folder()
    private = tuple(folder for folder in (Path(module) if module else None, run)
                    if folder is not None and path.is_relative_to(folder))
    if configured and not path.is_relative_to(build_root().resolve()):
        with suppress(Unusable):
            if "roots.gate" in _settings().keys():
                root = configured_gate_root().resolve()
                if path.is_relative_to(root) and not any(folder.is_relative_to(root) for folder in private):
                    return root
    root = _shared_gate_mount(path) or _mac_gate_test_runs_root(path)
    if root is not None and not any(folder.is_relative_to(root) for folder in private):
        return root
    return None


def _shared_gate_mount(path: Path) -> Path | None:
    root = gate_module_mount(path)
    if root is None or root not in (path, path.parent):
        return None
    module = os.environ.get(GATE_MODULE_TEMP_DIR)
    if module and Path(module).is_relative_to(root) and path.is_relative_to(module):
        return None
    return root


def _configured_removal_roots(*keys: str) -> tuple[Path, ...]:
    settings = _settings()
    values = (settings.value(f"roots.{key}", str, default="") for key in keys)
    return tuple(Path(value).expanduser().absolute() for value in values if value)


def _configured_change_roots() -> tuple[Path, ...]:
    configured = {root.resolve() for root in _configured_removal_roots("scratch", "session", "copies")}
    overrides = {Path(value).expanduser().resolve()
                 for key in ("SCRATCH_ROOT", "SESSION_TEMP_ROOT", "SCRATCH_COPIES_ROOT")
                 if (value := os.environ.get(key))}
    return tuple(sorted(configured | overrides, key=lambda root: (root not in configured, -len(root.parts), root)))


class _CopyRecordRoot(Protocol):
    def root(self) -> Path: ...


def _is_configured_scratch_root(path: Path) -> bool:
    # Load the reader here because copy_record imports build_folders.
    copy_record = cast(_CopyRecordRoot, cast(object, import_module("scripts.lib.copy_record")))
    try:
        return path == copy_record.root().absolute()
    except (OSError, Unusable, RuntimeError):
        return False


def _removal_roots(path: Path, requested: Path | UseConfiguredValue) -> tuple[Path, Path, Path]:
    """Choose a root from the path spelling before walking any target component."""
    configured = _configured_build_root(UseConfiguredValue.CURRENT).absolute()
    effective = _build_root_for_run(configured)
    pinned = _held_build_root.get()
    if pinned is not None and path.is_relative_to(pinned[0]):
        return pinned[0], pinned[0], pinned[0]
    build = effective.resolve()
    configured_root = configured.resolve()
    build_roots = ((effective, build), (build, build), (configured, configured_root),
                   (configured_root, configured_root))
    selected = max((pair for pair in build_roots if path.is_relative_to(pair[0])),
                   key=lambda pair: len(pair[0].parts), default=None)
    guest = _guest_removal_root.get()
    if isinstance(guest, GuestRemovalRoot) and path.is_relative_to(guest.path):
        if selected is None or guest.path not in selected[0].parents:
            if isinstance(requested, Path):
                alias = requested.absolute()
                if guest.path in alias.parents and alias in path.parents and _is_configured_scratch_root(alias):
                    real = alias.resolve()
                    if real != alias:
                        return alias, real, build
            return guest.path, guest.path, build
    _ = _root_for_paths(path)
    if selected is not None:
        alias, real = selected
        return alias, real, build
    if (gate := gate_root_for(path) or _standalone_gate_root(path)) is not None:
        return gate, gate, build
    if isinstance(requested, Path):
        root = requested.absolute()
        return root, root.resolve(), build
    roots = (inherited_temporary_parent(), Path.home(),
             *_configured_removal_roots("system", "scratch", "copies", "workspace", "session"))
    for alias in sorted(set(roots), key=lambda root: -len(root.parts)):
        alias = alias.absolute()
        if path.is_relative_to(alias) and path != alias:
            return alias, alias.resolve(), build
        real = alias.resolve()
        if path.is_relative_to(real) and path != real:
            return real, real, build
    raise RemovalTreeChanged(f"{path}: declare an authorized removal root")


def _open_protected_root(root: Path, opened: ExitStack) -> int:
    for existing in (root, *root.parents):
        try:
            descriptor = os.open(existing, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        _ = opened.callback(os.close, descriptor)
        return descriptor
    raise RemovalTreeChanged(f"{root}: cannot open an ancestor of the build root")


def _directory_ancestors(roots: tuple[int, ...]) -> set[tuple[int, int]]:
    """Read the current ancestry of the held directories."""
    identities: set[tuple[int, int]] = set()
    for root in roots:
        descriptor = os.dup(root)
        try:
            while True:
                info = os.fstat(descriptor)
                identity = info.st_dev, info.st_ino
                if identity in identities:
                    break
                identities.add(identity)
                upper = os.open("..", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = upper
        finally:
            os.close(descriptor)
    return identities


class RemovalArea(Enum):
    FOLDERS = auto()
    UNIT_LOCKS = auto()


@contextmanager
def _walk_removal_parent(start: Path, root: Path, parent: Path, *, create: bool,
                        check: Callable[[Path, int], None], pinned: int | None = None) -> Generator[tuple[int, int]]:
    """Keep the root and the parent open. Check each child before it can open another."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    search = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))

    def open_component(location: Path, directory: int) -> int:
        mode = flags | (os.O_RDONLY if location == parent else search)
        try:
            return os.open(location.name, mode, dir_fd=directory)
        except FileNotFoundError as error:
            if not create:
                raise FileNotFoundError(error.errno, error.strerror, str(location)) from error
        try:
            os.mkdir(location.name, dir_fd=directory)
        except FileExistsError:
            pass
        return os.open(location.name, mode, dir_fd=directory)

    location = Path(start.anchor) if pinned is None else start
    directory = (os.open(location, flags | (os.O_RDONLY if location == parent else search))
                 if pinned is None else os.dup(pinned))
    root_descriptor = -1
    try:
        for name in start.relative_to(location).parts:
            location /= name
            previous = directory
            directory = open_component(location, previous)
            os.close(previous)
        check(start, directory)
        if start == root:
            root_descriptor = directory
        for name in parent.relative_to(start).parts:
            location /= name
            previous = directory
            directory = open_component(location, previous)
            if previous != root_descriptor:
                os.close(previous)
            check(location, directory)
            if location == root:
                root_descriptor = directory
        assert root_descriptor >= 0
        yield root_descriptor, directory
    finally:
        if root_descriptor >= 0 and directory != root_descriptor:
            os.close(root_descriptor)
        os.close(directory)


@contextmanager
def authorized_removal_parent(path: Path, *, root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT,
                              create: bool = False, area: RemovalArea = RemovalArea.FOLDERS) -> Generator[AuthorizedRemovalParent]:
    """Open the removal root and walk to the parent without following links."""
    path = path.absolute()
    if ".." in path.parts:
        raise RemovalTreeChanged(f"{path}: a removal path cannot contain '..'")
    alias, real, build = _removal_roots(path, root)
    if not path.is_relative_to(alias):
        raise RemovalTreeChanged(f"{path}: the removal path is outside {alias}")
    canonical = real / path.relative_to(alias)
    in_lock_tree = any(canonical.is_relative_to(build / name) for name in (_UNIT_LOCKS, _CLAIM_LOCKS))
    if (canonical in (real, build, Path("/build")) or not canonical.name
            or in_lock_tree != (area is RemovalArea.UNIT_LOCKS)):
        raise RemovalTreeChanged(f"{path}: the removal path is protected")
    guest = _guest_removal_root.get()
    if (isinstance(guest, GuestRemovalRoot) and path.is_relative_to(guest.path)
            and not real.is_relative_to(guest.path)):
        raise RemovalTreeChanged(f"{path}: the removal alias leaves the guest root")
    start = guest.path if isinstance(guest, GuestRemovalRoot) and real.is_relative_to(guest.path) else real
    mount = ""
    device = -1
    try:
        if sys.platform == "linux":
            points = _linux_mount_points()
            if Path("/") not in points:
                raise ValueError("invalid mount table")
            snapshot = RemovalMountSnapshot(
                any(point.is_relative_to(canonical) for point in points), frozenset(points), frozenset())
        else:
            snapshot = RemovalMountSnapshot(False, frozenset(), _removal_mount_points())
    except (OSError, ValueError) as error:
        raise RemovalTreeChanged("cannot verify the removal mount table") from error

    def check(location: Path, child: int) -> None:
        nonlocal mount, device
        info = os.fstat(child)
        if location == start:
            mount = _removal_mount(child)
            if (isinstance(guest, GuestRemovalRoot) and start == guest.path
                    and ((info.st_dev, info.st_ino) != guest.identity or mount != guest.mount)):
                raise RemovalTreeChanged(f"{start}: the guest gate parent changed")
            device = info.st_dev
            return
        _check_removal_mount(location, child, mount, snapshot)
        if info.st_dev != device:
            raise RemovalTreeChanged(f"{location}: the removal crosses a mount")

    with ExitStack() as opened:
        held = _held_build_root.get()
        pinned = held[1] if held is not None and real == held[0] else None
        protected = tuple(pinned if candidate == real and pinned is not None else _open_protected_root(candidate, opened)
                          for candidate in (build, Path("/build").resolve()))
        base, parent = opened.enter_context(
            _walk_removal_parent(start, real, canonical.parent, create=create, check=check,
                                 pinned=pinned if start == real else None))
        authority = AuthorizedRemovalParent(real, base, canonical.parent, parent, mount, build, protected, snapshot)
        with suppress(FileNotFoundError):
            if authority.protects(authority.check_entry(canonical.name)):
                raise RemovalTreeChanged(f"{path}: the removal path contains the build root")
        yield authority
        if sys.platform == "darwin" and snapshot.mac_points != _removal_mount_points():
            raise RemovalTreeChanged(f"{path}: the removal mount table changed")


def _check_removal_sidecars(path: Path, parent: AuthorizedRemovalParent) -> None:
    for sidecar in (path.name + ".lock", path.name + ".lease.json", path.name + ".keep"):
        with suppress(FileNotFoundError):
            _ = parent.check_entry(sidecar)


def _same_removal_tree(path: Path, directory: int, expected: os.stat_result) -> bool:
    try:
        return os.path.samestat(expected, os.stat(path.name, dir_fd=directory, follow_symlinks=False))
    except FileNotFoundError:
        return False


def _check_preparation_mounts(path: Path, parent: AuthorizedRemovalParent, *, repair_access: bool) -> None:
    """Check mounts before preparation can delete a child."""
    if sys.platform == "linux" and not parent.mounts.probe_regular_entries:
        return

    def inspect(path: Path, directory: int) -> None:
        try:
            status = _removal_entry(path, directory, parent.mount, parent.mounts)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(status.st_mode):
            return
        with ExitStack() as opened:
            child = _open_removal_directory(path, directory, status, opened, repair_access=repair_access,
                                            mounts=parent.mounts)
            for name in os.listdir(child):
                inspect(path / name, child)

    inspect(path, parent.directory)


def _delete_renamed_folder(path: Path, directory: int, expected: os.stat_result, *,
                           repair_access: bool, mounts: RemovalMountSnapshot, metadata_last: Collection[str] = ()) -> None:
    """Delete contents through the checked directory descriptor."""
    with ExitStack() as opened:
        descriptor = _open_removal_directory(path, directory, expected, opened, repair_access=repair_access, mounts=mounts)
        inode = os.fstat(descriptor)
        permissions = stat.S_IMODE(inode.st_mode)
        if repair_access and inode.st_uid == os.geteuid() and permissions & 0o300 != 0o300:
            _ = opened.callback(os.fchmod, descriptor, permissions)
            os.fchmod(descriptor, permissions | 0o300)
        entries = os.listdir(descriptor)
        mount = _removal_mount(descriptor)
        if metadata_last:
            entries.sort(key=lambda name: name in metadata_last)
        for name in entries:
            try:
                child = _removal_entry(path / name, descriptor, mount, mounts)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(child.st_mode):
                _delete_renamed_folder(path / name, descriptor, child, repair_access=repair_access, mounts=mounts)
            else:
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=descriptor)
        if not _same_removal_tree(path, directory, expected):
            raise RemovalTreeChanged(f"{path}: the removal folder changed before rmdir")
        os.rmdir(path.name, dir_fd=directory)


def rename_exclusive(origin: int, source: str, target: int, destination: str) -> None:
    """Rename through checked parents and refuse an occupied destination."""
    import ctypes

    library = ctypes.CDLL(None, use_errno=True)
    try:
        if sys.platform == "linux":
            rename = cast(Callable[[int, bytes, int, bytes, int], int], library.renameat2)
            status = rename(origin, os.fsencode(source), target, os.fsencode(destination), _RENAME_NOREPLACE)
        elif sys.platform == "darwin":
            rename = cast(Callable[[int, bytes, int, bytes, int], int], library.renameatx_np)
            status = rename(origin, os.fsencode(source), target, os.fsencode(destination), _RENAME_EXCL)
        else:
            raise AttributeError("exclusive rename")
    except AttributeError as error:
        raise OSError(errno.ENOTSUP, "exclusive rename is unavailable", source) from error
    if status != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), source, None, destination)


def _rename_without_replacing(directory: int, source: str, destination: str) -> None:
    rename_exclusive(directory, source, directory, destination)


def rename_checked(source: Path, target: Path, expected: tuple[int, int], *, stage: Path | None = None) -> None:
    """Move one observed entry through checked parents."""
    source_parent, target_parent = source.parent.resolve(strict=True), target.parent.resolve(strict=True)
    with (authorized_removal_parent(source_parent / source.name, root=source_parent) as origin,
          authorized_removal_parent(target_parent / target.name, root=target_parent) as destination):
        current = origin.check_entry(source.name)
        if (current.st_dev, current.st_ino) != expected:
            raise RemovalTreeChanged(f"{source}: the move source changed")
        origin.recheck(source)
        destination.recheck(target)
        try:
            rename_exclusive(origin.directory, source.name, destination.directory, target.name)
        except OSError as error:
            if error.errno != errno.EXDEV or stage is None:
                raise
            _copy_checked_move(source, origin, target, destination, stage, current)
        os.fsync(destination.directory)
        os.fsync(origin.directory)


def _copy_checked_move(source: Path, origin: AuthorizedRemovalParent, target: Path,
                       destination: AuthorizedRemovalParent, stage: Path, expected: os.stat_result) -> None:
    import shutil

    if stage.parent != target.parent:
        raise ValueError(f"{stage}: the move stage must share the destination parent")
    os.mkdir(stage.name, mode=0o700, dir_fd=destination.directory)
    stage_status = destination.check_entry(stage.name)
    try:
        with (origin.open_child(source.name, expected) as opened,
              destination.open_child(stage.name, stage_status) as staged):
            source_path = git_files.child_directory_path(opened.directory)
            stage_path = git_files.child_directory_path(staged.directory)
            with (git_files.check_child_directory(source_path, opened.directory),
                  git_files.check_child_directory(stage_path, staged.directory)):
                _ = shutil.copytree(source_path, stage_path / "tree", symlinks=True)
            origin.recheck(source)
            destination.recheck(target)
            if not os.path.samestat(expected, origin.check_entry(source.name)):
                raise RemovalTreeChanged(f"{source}: the move source changed")
            rename_exclusive(staged.directory, "tree", destination.directory, target.name)
    finally:
        CheckedRemovalTree(destination.canonical(stage), destination, stage_status).remove(repair_access=True)
    CheckedRemovalTree(origin.canonical(source), origin, expected).remove(repair_access=True)



def _restore_removal(path: Path, hidden: Path, directory: int) -> None:
    try:
        _rename_without_replacing(directory, hidden.name, path.name)
    except FileNotFoundError:
        pass
    except OSError as error:
        print(f"kept for a manual removal list: {hidden} (build_folders, restore to {path} failed: {error})",
              file=sys.stderr)


@dataclass(frozen=True)
class CheckedRemovalTree:
    """Keep the parent descriptor and the checked identity for deletion."""

    path: Path
    authority: AuthorizedRemovalParent
    info: os.stat_result
    source: Path | UnrecordedRemovalSource = UnrecordedRemovalSource()
    child_lease_fds: tuple[int, ...] = ()

    @property
    def parent(self) -> int:
        return self.authority.directory

    def write_intent(self, name: str, record: Mapping[str, object]) -> None:
        """Sync the saved intent beside the checked tree."""
        import json

        write_checked_removal_text(self.authority, name, json.dumps(record) + "\n")

    def remove(self, *, repair_access: bool = False, metadata_last: Collection[str] = ()) -> None:
        check_fixed_removal(self.path, self.authority, source=self.source, repair_access=repair_access)
        _delete_renamed_folder(self.path, self.parent, self.info,
                               repair_access=repair_access, mounts=self.authority.mounts, metadata_last=metadata_last)


def write_checked_removal_text(parent: AuthorizedRemovalParent, name: str, text: str, *,
                                before_publish: Callable[[], None] | None = None,
                                on_publish: Callable[[os.stat_result], None] | None = None) -> None:
    """Publish a regular file through the held parent."""
    import secrets

    _check_name(name)
    mode = 0o600
    try:
        current = parent.check_entry(name)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            raise RemovalTreeChanged(f"{name}: invalid removal record file")
        mode = stat.S_IMODE(current.st_mode)
    temporary = f".{name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    directory = parent.directory
    descriptor = os.open(temporary, flags, mode, dir_fd=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            os.fchmod(output.fileno(), mode)
            _ = output.write(text)
            output.flush()
            os.fsync(output.fileno())
            if before_publish is not None:
                before_publish()
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            if on_publish is not None:
                on_publish(os.fstat(output.fileno()))
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


RemovalTreeAction = Callable[[CheckedRemovalTree], None]


@dataclass(frozen=True)
class StagedRemoval:
    """Identify a removal stage independently of the source path."""

    name: str
    device: int
    inode: int

    @classmethod
    def from_tree(cls, tree: CheckedRemovalTree) -> StagedRemoval:
        return cls(tree.path.name, tree.info.st_dev, tree.info.st_ino)

    @classmethod
    def read(cls, fields: Mapping[str, object]) -> StagedRemoval | None:
        if "removal_stage" not in fields:
            return None
        name = fields.get("removal_stage")
        device, inode = fields.get("copy_device"), fields.get("copy_inode")
        if not isinstance(name, str) or type(device) is not int or type(inode) is not int:
            raise ValueError("invalid removal stage")
        return cls(name, device, inode)

    def path_for(self, source: Path) -> Path | None:
        if _HIDDEN_REMOVAL.fullmatch(self.name) is None or self.name == source.name:
            return None
        return source.with_name(self.name)

    def fields(self) -> dict[str, object]:
        return {"removal_stage": self.name, "copy_device": self.device, "copy_inode": self.inode}

    def recover(self, source: Path, *, parent: AuthorizedRemovalParent | None = None,
                delete: RemovalTreeAction | None = None,
                check_absent: Callable[[], None] | None = None) -> bool:
        return recover_staged_folder(source, self.name, self.device, self.inode, parent=parent, delete=delete,
                                     check_absent=check_absent)


def _staging_identity(info: os.stat_result) -> dict[str, object]:
    return {"device": info.st_dev, "inode": info.st_ino}


def removal_publication_names(parent: AuthorizedRemovalParent, *paths: Path,
                              gate: Path | None = None) -> tuple[PublicationName, ...]:
    """Select names from the checked parent without following the targets."""
    if gate is None:
        location = parent.canonical(paths[0]) if paths else parent.path
        gate = gate_root_for(location) or _standalone_gate_root(location)
        guest = _guest_removal_root.get()
        if (gate is None and isinstance(guest, GuestRemovalRoot) and parent.root == guest.path
                and not any(location.is_relative_to(root) or root.is_relative_to(guest.path)
                            for root in _configured_change_roots())):
            gate = guest.path
        if gate is None and parent.root == gate_module_boundary(parent.path, configured=False):
            gate = parent.root
    return _path_change_names(map(parent.canonical, paths), build=parent.build_root, gate=gate)

@contextmanager
def hold_removal_names(path: Path, parent: AuthorizedRemovalParent, *stages: Path,
                       gate: Path | None = None, wait: bool = False) -> Generator[None]:
    """Reserve checked removal names through the caller's last write."""
    names = removal_publication_names(parent, path, *stages, gate=gate)
    location = parent.canonical(path)
    gate_root = gate or gate_root_for(location) or _standalone_gate_root(location)
    if gate_root is None and names and parent.root == gate_module_boundary(parent.path, configured=False):
        gate_root = parent.root
    publication = host_publications() if any(name.root == gate_root for name in names) else nullcontext()
    with publication, hold_publication_names(names, extend=True, wait=wait):
        if names:
            parent.recheck(path)
        yield


def removal_stage_path(path: Path) -> Path:
    """Select an unused name for a removal stage."""
    import secrets

    return path.with_name(f".removing-{os.getpid()}-{secrets.token_hex(8)}")


def _remove_folder(path: Path, parent: AuthorizedRemovalParent, allocated: os.stat_result, *,
                   wait: bool = True, repair_access: bool = False,
                   child_locks: tuple[int, ...] = (), delete: RemovalTreeAction | None = None,
                   before_stage: RemovalTreeAction | None = None,
                   review_temporary: bool = False, reserved_stage: Path | None = None) -> FolderRemovalResult:
    """Rename the checked tree, check for new leases, and delete it."""
    directory = parent.directory
    if not stat.S_ISDIR(allocated.st_mode) or parent.protects(allocated):
        return FolderRemovalResult.PROTECTED
    hidden = reserved_stage if reserved_stage is not None else removal_stage_path(path)
    held = {(inode.st_dev, inode.st_ino) for inode in map(os.fstat, child_locks)}
    review_root = path.absolute() if review_temporary else None
    with ExitStack() as leases:
        child_lease_fds: list[int] = []
        try:
            if reserved_stage is None:
                _ = leases.enter_context(hold_removal_names(path, parent, hidden))
            layout = FixedFolderRemovalLayout.checked(path, parent)
            refusal = hold_child_leases_at(path, directory, leases, layout, wait=wait, held=held,
                                           repair_access=repair_access, review_root=review_root,
                                           probe_fds=child_lease_fds)
            current = parent.check_entry(path.name)
            _check_removal_sidecars(hidden, parent)
        except (FixedBuildFolderRemovalRefused, RemovalTreeChanged):
            return FolderRemovalResult.PROTECTED
        except (OSError, ValueError):
            return FolderRemovalResult.CLEANUP_KEPT
        if isinstance(refusal, RefusedRemovalLease):
            return _removal_lease_refusal(refusal)
        if not os.path.samestat(current, allocated):
            return FolderRemovalResult.CLEANUP_KEPT
        stage = _hold_free_lease(hidden, directory, leases, wait=False, create=True, check_parent=False, mark=True,
                                 authorized=parent)
        if not isinstance(stage, HeldFolderRemovalLease):
            return _removal_lease_refusal(stage)
        moved = False
        removed = False
        keep_staging_record = False
        stage_sidecars: dict[str, SidecarIdentity] = {}
        try:
            stage_sidecars = stage.removal_metadata(parent)
            tree = CheckedRemovalTree(hidden, parent, allocated, source=path,
                                      child_lease_fds=(*child_locks, *child_lease_fds))
            _check_removal_sidecars(hidden, parent)
            _publish_lease(hidden, directory, _staging_identity(allocated))
            stage_sidecars = stage.removal_metadata(parent)
            if before_stage is not None:
                before_stage(tree)
            if stage.removal_metadata(parent) != stage_sidecars:
                return FolderRemovalResult.CLEANUP_KEPT
            if parent.protects(allocated):
                return FolderRemovalResult.PROTECTED
            try:
                _rename_without_replacing(directory, path.name, hidden.name)
            except (FileExistsError, FileNotFoundError):
                return FolderRemovalResult.CLEANUP_KEPT
            moved = True
            try:
                renamed = parent.check_entry(hidden.name)
                if not os.path.samestat(renamed, allocated):
                    return FolderRemovalResult.CLEANUP_KEPT
                refusal = hold_child_leases_at(
                    hidden, directory, leases, layout, wait=False, held=held, repair_access=repair_access,
                    review_root=review_root, legacy_stage=False, probe_fds=child_lease_fds)
            except (FixedBuildFolderRemovalRefused, RemovalTreeChanged):
                return FolderRemovalResult.PROTECTED
            except (OSError, ValueError):
                return FolderRemovalResult.CLEANUP_KEPT
            if isinstance(refusal, RefusedRemovalLease):
                return _removal_lease_refusal(refusal)
            if parent.protects(renamed):
                return FolderRemovalResult.PROTECTED
            try:
                if delete is None:
                    tree.remove(repair_access=repair_access)
                else:
                    delete(replace(tree, child_lease_fds=(*child_locks, *child_lease_fds)))
            except OSError:
                keep_staging_record = True
                raise
            removed = not _folder_exists(hidden, directory)
            if not removed:
                return FolderRemovalResult.FOLDER_PRESENT
            if stage.removal_metadata(parent) != stage_sidecars:
                return FolderRemovalResult.CLEANUP_KEPT
        finally:
            if moved and not removed and _same_removal_tree(hidden, directory, allocated):
                _restore_removal(path, hidden, directory)
                keep_staging_record = False
            if not keep_staging_record and not _folder_exists(hidden, directory):
                with suppress(OSError, ValueError):
                    _check_removal_sidecars(hidden, parent)
                    stage.retire_removal_metadata(parent, stage_sidecars)
        try:
            if _removal_metadata_exists(hidden, directory):
                return FolderRemovalResult.CLEANUP_KEPT
        except OSError:
            return FolderRemovalResult.CLEANUP_KEPT
        return FolderRemovalResult.REMOVED


def _folder_exists(path: Path, directory: int) -> bool:
    try:
        _ = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _removal_metadata_names(path: Path, directory: int) -> list[str]:
    temporary = re.compile(re.escape(path.name) + r"\.lease\.json\.[0-9a-f]{16}\.tmp")
    names = [name for name in os.listdir(directory) if temporary.fullmatch(name)]
    names.extend((path.name + ".lease.json", path.name + ".lock"))
    return names


def _removal_metadata_exists(path: Path, directory: int) -> bool:
    return any(_folder_exists(path.with_name(name), directory) for name in _removal_metadata_names(path, directory))


def temporary_allocation_entries(folder: Path) -> tuple[Path, ...]:
    """List the folder and its lease files that are still present."""
    try:
        return tuple(sorted(entry for entry in folder.parent.iterdir() if entry == folder or (
            (metadata := _METADATA.fullmatch(entry.name)) is not None and metadata[1] == folder.name)))
    except FileNotFoundError:
        return ()


def _parent_has_symlink(parent: Path) -> bool:
    absolute = parent.absolute()
    # A link before '..' can lead to the same parent as the absolute path.
    return (Path(os.path.abspath(absolute)) != absolute.resolve()
            or any(component.is_symlink() for component in (absolute, *absolute.parents)))


@dataclass(frozen=True)
class RefusedRemovalLease:
    """A lock or keep file prevents removal."""


@dataclass(frozen=True)
class KeptCopyRemovalLease(RefusedRemovalLease):
    """A keep file prevents removal of the numbered copy."""


@dataclass(frozen=True)
class RemovalLockHeld(RefusedRemovalLease):
    lock: Path


@dataclass(frozen=True, kw_only=True)
class FreeFolderRemovalLease:
    """Retain locks for a folder that is free for inspection."""

    child_locks: tuple[int, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class UnreservedRemovalFolder(FreeFolderRemovalLease):
    """The folder has no lock file to hold."""


SidecarIdentity = tuple[int, int, int]


@dataclass(frozen=True)
class HeldFolderRemovalLease(FreeFolderRemovalLease):
    """The descriptor reserves the folder name until lock removal."""

    folder: Path
    directory: int
    descriptor: int
    created: bool = field(default=False, repr=False, compare=False, kw_only=True)

    def _sidecar_identity(self, name: str) -> SidecarIdentity | None:
        try:
            inode = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
        except OSError:
            return None
        if stat.S_ISREG(inode.st_mode) and inode.st_nlink == 1:
            return inode.st_dev, inode.st_ino, inode.st_ctime_ns
        return None

    def sidecar_identities(self) -> dict[str, SidecarIdentity]:
        """Read the identities for this removal while the lock is held."""
        try:
            lock = os.fstat(self.descriptor)
        except OSError:
            return {}
        lock_name = self.folder.name + ".lock"
        lock_identity = (lock.st_dev, lock.st_ino, lock.st_ctime_ns)
        if self._sidecar_identity(lock_name) != lock_identity:
            return {}
        lease_name = self.folder.name + ".lease.json"
        lease_identity = self._sidecar_identity(lease_name)
        identities = {lease_name: lease_identity} if lease_identity is not None else {}
        identities[lock_name] = lock_identity
        return identities

    def removal_metadata(self, parent: AuthorizedRemovalParent) -> dict[str, SidecarIdentity]:
        """Read the lock and all lease files before source cleanup."""
        identities: dict[str, SidecarIdentity] = {}
        lock = os.fstat(self.descriptor)
        for name in _removal_metadata_names(self.folder, self.directory):
            try:
                info = parent.check_entry(name)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise RemovalTreeChanged(f"{self.folder}: a removal sidecar is not a private regular file")
            identities[name] = info.st_dev, info.st_ino, info.st_ctime_ns
        if identities.get(self.folder.name + ".lock") != (lock.st_dev, lock.st_ino, lock.st_ctime_ns):
            raise RemovalTreeChanged(f"{self.folder}: the removal lock changed")
        return identities

    def retire_removal_metadata(self, parent: AuthorizedRemovalParent, expected: dict[str, SidecarIdentity]) -> None:
        """Retire only the metadata that the source cleanup held."""
        lock = self.folder.name + ".lock"
        if self.removal_metadata(parent) != expected or not self._source_removed(checked_parent=True):
            raise RemovalTreeChanged(f"{self.folder}: the source or its removal sidecars changed")
        for name, identity in expected.items():
            if (self._sidecar_identity(name) != identity or self._sidecar_identity(lock) != expected[lock]
                    or not self._source_removed(checked_parent=True)):
                raise RemovalTreeChanged(f"{self.folder}: the source or its removal sidecars changed")
            if name == lock and any(other != lock for other in self.removal_metadata(parent)):
                raise RemovalTreeChanged(f"{self.folder}: removal sidecars remain")
            os.unlink(name, dir_fd=self.directory)

    def owner_state(self, *, allow_released: bool = False) -> LeaseOwnerState:
        """Read the state of the recorded owner."""
        return _lease_owner_state(self.folder, self.directory, allow_released=allow_released)

    def idle_sidecars(self) -> dict[str, SidecarIdentity]:
        """Read the sidecars only when the lock is current and no owner holds the lease."""
        expected = self.sidecar_identities()
        lease = lease_path(self.folder)
        if (not expected or not build_folder_lock.parent_current(self.folder, self.directory)
                or (_folder_exists(lease, self.directory)
                    and self.owner_state(allow_released=True) is not LeaseOwnerState.ENDED)
                or expected != self.sidecar_identities()):
            raise ValueError(f"{self.folder}: the build folder lock is held. Rerun when idle")
        return expected

    def release_moved_sidecars(self, expected: dict[str, SidecarIdentity]) -> None:
        """Release the old name or report that cleanup must be retried."""
        if expected == self.sidecar_identities():
            _ = self.unlink_matching_sidecars(expected, keep_lock_with_lease=True)
        if (not build_folder_lock.parent_current(self.folder, self.directory)
                or any(_folder_exists(self.folder.with_name(self.folder.name + suffix), self.directory)
                       for suffix in (".lease.json", ".lock"))):
            raise ValueError(f"{self.folder}: the build folder lock is held. Rerun when idle")

    def _source_removed(self, *, checked_parent: bool) -> bool:
        try:
            return ((checked_parent or os.path.samestat(os.fstat(self.directory), self.folder.parent.stat()))
                    and not _folder_exists(self.folder, self.directory))
        except OSError:
            return False

    def unlink_sidecars(self, expected: dict[str, SidecarIdentity]) -> None:
        """Remove the original sidecars after the source and marks are gone."""
        _ = self.unlink_matching_sidecars(expected)

    def unlink_matching_sidecars(self, expected: dict[str, SidecarIdentity], *,
                                 reject_parent_links: bool = False, keep_lock_with_lease: bool = False,
                                 checked_parent: bool = False) -> set[str]:
        """Remove sidecars with matching identities and return their names."""
        removed: set[str] = set()
        lock_name = self.folder.name + ".lock"
        lock_identity = expected.get(lock_name)
        if lock_identity is None:
            return removed
        lease = lease_path(self.folder)
        for name in (lease.name, lock_name):
            identity = expected.get(name)
            with suppress(OSError):
                if name == lock_name and keep_lock_with_lease and _folder_exists(lease, self.directory):
                    break
                if (identity is not None and self._source_removed(checked_parent=checked_parent)
                        and (not reject_parent_links or not _parent_has_symlink(self.folder.parent))
                        and self._sidecar_identity(name) == identity
                        and (name == lock_name or self._sidecar_identity(lock_name) == lock_identity)):
                    os.unlink(name, dir_fd=self.directory)
                    removed.add(name)
        return removed


@dataclass(frozen=True, kw_only=True)
class _HeldCheckedFolderLease(HeldFolderRemovalLease):
    """Read the lease owner through the checked parent."""

    owner_parent: AuthorizedRemovalParent = field(repr=False, compare=False)

    @override
    def owner_state(self, *, allow_released: bool = False) -> LeaseOwnerState:
        return _lease_owner_state(self.folder, self.directory, allow_released=allow_released,
                                  authorized=self.owner_parent)


@dataclass(frozen=True)
class AuthorizedFolderRemovalLease(FreeFolderRemovalLease):
    """Permit removal from the checked parent while retaining the folder locks."""

    folder: Path
    authorized: AuthorizedRemovalParent
    reservation: UnreservedRemovalFolder | HeldFolderRemovalLease

    def remove_tree(self, path: Path, expected: os.stat_result, *, wait: bool = True,
                    repair_access: bool = False, delete: RemovalTreeAction | None = None,
                    before_stage: RemovalTreeAction | None = None, reserved_stage: Path | None = None) -> bool:
        if path != self.folder:
            return False
        parent, lease = self.authorized, self.reservation
        if isinstance(lease, HeldFolderRemovalLease):
            if (lease.folder != path or _locks.get(lease.descriptor) != path
                    or not build_folder_lock.lock_current(path, lease.directory, lease.descriptor)):
                return False
            _check_removal_sidecars(path, parent)
            return _remove_folder(path, parent, expected, wait=wait, repair_access=repair_access,
                                  child_locks=lease.child_locks, delete=delete,
                                  before_stage=before_stage, reserved_stage=reserved_stage) is FolderRemovalResult.REMOVED
        return _remove_build_folder(path, parent=parent, wait=wait, expected=expected, repair_access=repair_access,
                                    child_locks=lease.child_locks, delete=delete, transient_lock=True,
                                    before_stage=before_stage, reserved_stage=reserved_stage) is FolderRemovalResult.REMOVED


FolderLeaseProbe = RefusedRemovalLease | UnreservedRemovalFolder | HeldFolderRemovalLease
FolderRemovalLease = FolderLeaseProbe | AuthorizedFolderRemovalLease


class BuildFolderParentChanged(FileNotFoundError):
    """The parent path stopped naming the open directory."""


def _hold_free_lease(path: Path, directory: int, stack: ExitStack, *, wait: bool = True,
                     create: bool = False, check_parent: bool = True,
                     transient_lock: bool = False, mark: bool = False,
                     authorized: AuthorizedRemovalParent | None = None,
                     layout: FixedFolderRemovalLayout | UseConfiguredValue = UseConfiguredValue.CURRENT) -> FolderLeaseProbe:
    """Hold the lock if it is free. The stack owns the descriptor."""
    if create and check_parent and mark:
        _reject_staged_allocation(path)
    created = False
    try:
        if transient_lock:
            try:
                descriptor = build_folder_lock.open_lock(path, directory, create=True, exclusive=True)
                created = True
            except FileExistsError:
                descriptor = build_folder_lock.open_lock(path, directory, create=False)
        else:
            descriptor = build_folder_lock.open_lock(path, directory, create=create)
    except FileNotFoundError:
        if create and check_parent and not build_folder_lock.parent_current(path, directory):
            raise BuildFolderParentChanged(str(path.parent)) from None
        if _folder_is_kept(path, directory, layout=layout):
            return KeptCopyRemovalLease()
        return UnreservedRemovalFolder()
    with ExitStack() as opened:
        _ = opened.callback(os.close, descriptor)
        if authorized is not None:
            _check_removal_mount(path, descriptor, authorized.mount, authorized.mounts)
        if isinstance(layout, UseConfiguredValue):
            acquired = _take_lock(descriptor, fcntl.LOCK_EX, wait=wait)
        else:
            timing = layout.rules.lock_timing if wait else build_folder_lock.NO_WAIT
            acquired = build_folder_lock.take_lock(descriptor, fcntl.LOCK_EX, timing)
        if acquired and (mark or created):
            build_folder_lock.mark_lock(descriptor)
        if create and check_parent:
            parent_check = allocation_parent_current if mark else build_folder_lock.parent_current
            if not parent_check(path, directory):
                raise BuildFolderParentChanged(str(path.parent))
        if not build_folder_lock.lock_current(path, directory, descriptor):
            return RefusedRemovalLease()
        if not acquired:
            return RemovalLockHeld(path.with_name(path.name + ".lock"))
        lease = (HeldFolderRemovalLease(path, directory, descriptor, created=created) if authorized is None
                 else _HeldCheckedFolderLease(path, directory, descriptor, created=created, owner_parent=authorized))
        if _folder_is_kept(path, directory, layout=layout):
            if created:
                _unlink_transient_lock(lease)
            return KeptCopyRemovalLease()
        _ = opened.callback(_forget_build_lock, descriptor)
        _register_build_lock(descriptor, path)
        _ = stack.enter_context(opened.pop_all())
    return lease


EXTERNAL_LINK_REASON = "the folder contains a symbolic link that can point outside the folder"
_LOOSE_OBJECT_HASH = re.compile(r"[0-9a-fA-F]+")


class TemporaryFolderReview(RuntimeError):
    """The temporary folder requires review before removal."""


def _link_can_leave_folder(root: Path, folder: Path, target: Path) -> bool:
    if target.is_absolute():
        if not target.is_relative_to(root):
            return True
        target = target.relative_to(root)
        folder = root
    depth = len(folder.relative_to(root).parts)
    entered = False
    for part in target.parts:
        if part == "..":
            # A preceding component can be a symbolic link.
            if entered or not depth:
                return True
            depth -= 1
        else:
            entered = True
    return False


def _check_removal_directory(path: Path, parent: int, directory: int, expected: os.stat_result,
                             mounts: RemovalMountSnapshot | None) -> None:
    if not os.path.samestat(os.fstat(directory), expected):
        raise RemovalTreeChanged(f"{path}: the removal folder changed before open")
    if expected.st_dev != os.fstat(parent).st_dev:
        raise RemovalTreeChanged(f"{path}: the removal crosses a mount")
    _check_removal_mount(path, directory, _removal_mount(parent), mounts)


def _open_removal_directory(path: Path, parent: int, expected: os.stat_result, opened: ExitStack, *,
                            repair_access: bool, mounts: RemovalMountSnapshot | None = None) -> int:
    permissions = stat.S_IMODE(expected.st_mode)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    if repair_access and expected.st_uid == os.geteuid() and permissions & 0o500 != 0o500:
        if sys.platform == "linux":
            # Check and repair the same directory, even if its name changes.
            handle = os.open(path.name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            _ = opened.callback(os.close, handle)
            _check_removal_directory(path, parent, handle, expected, mounts)
            entry = Path(f"/proc/self/fd/{handle}")
            _ = opened.callback(entry.chmod, permissions)
            entry.chmod(permissions | 0o500)
        else:
            current = _removal_entry(path, parent, _removal_mount(parent), mounts)
            if not os.path.samestat(expected, current):
                raise RemovalTreeChanged(f"{path}: cannot check the removal folder before access repair")

            def restore() -> None:
                if _same_removal_tree(path, parent, expected):
                    os.chmod(path.name, permissions, dir_fd=parent, follow_symlinks=False)

            _ = opened.callback(restore)
            os.chmod(path.name, permissions | 0o500, dir_fd=parent, follow_symlinks=False)
    directory = os.open(path.name, flags, dir_fd=parent)
    _ = opened.callback(os.close, directory)
    _check_removal_directory(path, parent, directory, expected, mounts)
    return directory


def hold_child_leases(path: Path, stack: ExitStack, *, rules: FixedFolderRemovalRules,
                      wait: bool = True, check_owners: bool = False,
                      review_temporary: bool = False, authorized: AuthorizedRemovalParent | None = None,
                      inspect: Callable[[Path, set[str], set[str]], None] | None = None) -> RefusedRemovalLease | None:
    """Check child leases and inspect a folder before a claim."""
    if authorized is not None:
        layout = CheckedFolderRemovalLayout(authorized.canonical(path), replace(rules, build=authorized.build_root),
                                            authorized)
        return hold_child_leases_at(path, authorized.directory, stack, layout,
                                    wait=wait, check_owners=check_owners,
                                    review_root=path.absolute() if review_temporary else None, inspect=inspect)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return hold_child_leases_at(path, parent, stack, FixedFolderRemovalLayout.from_open_parent(path, parent, rules),
                                    wait=wait, check_owners=check_owners,
                                    review_root=path.absolute() if review_temporary else None, inspect=inspect)
    finally:
        os.close(parent)


def hold_child_leases_at(path: Path, parent: int, stack: ExitStack, layout: FixedFolderRemovalLayout, *,
                        wait: bool = True, check_owners: bool = False,
                        probe_fds: list[int] | None = None, held: set[tuple[int, int]] | None = None,
                        repair_access: bool = False, review_root: Path | None = None,
                        inspect: Callable[[Path, set[str], set[str]], None] | None = None,
                        legacy_stage: bool = True) -> RefusedRemovalLease | None:
    """Hold child leases through the open parent. Skip inodes already held."""
    scan_root = path
    authorized = layout.authority if isinstance(layout, CheckedFolderRemovalLayout) else None
    layout.check_root(path, parent, legacy_stage=legacy_stage)

    def visit(path: Path, parent: int, original: Path, *, check_form: bool) -> RefusedRemovalLease | None:
        try:
            expected = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(expected.st_mode):
            return None
        if check_form and layout.rules.configured(original):
            raise FixedBuildFolderRemovalRefused(original)
        with ExitStack() as opened:
            try:
                directory = _open_removal_directory(
                    path, parent, expected, opened, repair_access=repair_access,
                    mounts=None if authorized is None else authorized.mounts)
            except FileNotFoundError:
                return None
            folders: set[str] = set()
            files: set[str] = set()
            links: set[str] = set()
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        folders.add(entry.name)
                        continue
                    if authorized is not None:
                        try:
                            _ = _removal_entry(path / entry.name, directory, authorized.mount, authorized.mounts)
                        except FileNotFoundError:
                            continue
                    if entry.name.endswith(".keep") and _folder_is_kept(
                            path / entry.name.removesuffix(".keep"), directory,
                            layout=replace(layout, source=original / entry.name.removesuffix(".keep"))):
                        return KeptCopyRemovalLease()
                    (links if entry.is_symlink() else files).add(entry.name)
            entries = files | links
            children = folders | links
            layout.check_leases(path, directory, entries | folders, original=original)
            if review_root is not None:
                review_path = review_root / path.relative_to(scan_root)
                if ("pack" in folders or git_files.has_git_storage(review_path, folders, entries)
                        or any(len(name) in (38, 40, 62, 64) and _LOOSE_OBJECT_HASH.fullmatch(name) for name in files)):
                    raise TemporaryFolderReview(git_files.GIT_STORAGE_REASON)
                for name in links:
                    target = Path(os.readlink(name, dir_fd=directory))
                    if _link_can_leave_folder(review_root, review_path, target):
                        raise TemporaryFolderReview(EXTERNAL_LINK_REASON)
            if inspect is not None:
                inspect(path, children, entries)
            for name in entries:
                stem = name.removesuffix(".lock")
                if not stem or stem == name:
                    continue
                paired = stem in children or stem + ".lease.json" in entries
                try:
                    lock = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    # Older allocations wrote an empty lock beside a folder or lease record.
                    legacy = paired and lock.st_size == 0
                    if not (legacy or (check_owners and paired)
                            or build_folder_lock.is_marked_lock(name, directory, lock)):
                        continue
                except FileNotFoundError:
                    continue
                key = (lock.st_dev, lock.st_ino)
                if held is not None and key in held:
                    continue
                child_parent = (None if authorized is None else replace(
                    authorized, path=authorized.canonical(scan_root) / path.relative_to(scan_root), directory=directory))
                lease = _hold_free_lease(path / stem, directory, stack, wait=wait, authorized=child_parent,
                                         layout=replace(layout, source=original / stem))
                if isinstance(lease, RefusedRemovalLease):
                    return lease
                if isinstance(lease, HeldFolderRemovalLease):
                    if held is not None:
                        locked = os.fstat(lease.descriptor)
                        held.add((locked.st_dev, locked.st_ino))
                    if probe_fds is not None:
                        probe_fds.append(lease.descriptor)
            if check_owners:
                for name in children:
                    child = path / name
                    if (name + ".lease.json" in entries
                            and _lease_owner_state(child, directory, authorized=authorized) is not LeaseOwnerState.ENDED):
                        return RemovalLockHeld(lease_path(child))
            for child in folders:
                refusal = visit(path / child, directory, original / child, check_form=True)
                if refusal is not None:
                    return refusal
        return None

    try:
        return visit(path, parent, layout.source, check_form=False)
    except TemporaryFolderReview:
        # Check the full tree for fixed folders before publishing a review reason.
        _require_no_fixed_build_folders_at(path, parent, layout, include_root=True,
                                          legacy_stage=legacy_stage, repair_access=repair_access,
                                          mounts=None if authorized is None else authorized.mounts)
        raise


@dataclass(frozen=True)
class SelectedRemovalParent:
    """Reuse the parent of one selected removal in its helper calls."""

    target: Path
    parent: AuthorizedRemovalParent


_selected_removal_parent: ContextVar[SelectedRemovalParent | None] = ContextVar(
    "selected_removal_parent", default=None)


@contextmanager
def use_selected_removal_parent(path: Path, parent: AuthorizedRemovalParent) -> Generator[None]:
    token = _selected_removal_parent.set(SelectedRemovalParent(path.absolute(), parent))
    try:
        yield
    finally:
        _selected_removal_parent.reset(token)


def selected_removal_parent(path: Path) -> AuthorizedRemovalParent | None:
    selected = _selected_removal_parent.get()
    if selected is not None and selected.target == path.absolute():
        return selected.parent
    return None


@contextmanager
def folder_removal_lease(path: Path, *, children: bool = False, wait: bool = True,
                         create: bool = False, root: Path | None = None,
                         probe_fds: list[int] | None = None,
                         transient_lock: bool = False, authorize_removal: bool = False,
                         parent: AuthorizedRemovalParent | None = None) -> Generator[FolderRemovalLease]:
    """Hold the collector's locks and return the reservation for a folder."""
    metadata = _METADATA.fullmatch(path.name)
    folder = path.with_name(metadata[1]) if metadata else path
    with ExitStack() as stack:
        authorized = None
        try:
            for attempt in range(2):
                authorized = None
                if parent is not None or authorize_removal:
                    authorized = parent if parent is not None else stack.enter_context(authorized_removal_parent(
                        folder, root=root if root is not None else UseConfiguredValue.CURRENT))
                    directory = authorized.directory
                    _check_removal_sidecars(folder, authorized)
                else:
                    directory = stack.enter_context(build_folder_lock.folder_parent(
                        folder, root or folder.parent, create=create and root is not None))
                try:
                    lease = _hold_free_lease(folder, directory, stack, wait=wait, create=create,
                                             mark=create and not transient_lock, transient_lock=transient_lock,
                                             check_parent=authorized is None, authorized=authorized)
                except BuildFolderParentChanged:
                    if attempt == 1:
                        raise
                else:
                    break
            else:
                raise AssertionError("the lease attempt must resolve")
            if isinstance(lease, HeldFolderRemovalLease) and lease.created:
                _ = stack.callback(_unlink_transient_lock, lease)
            if probe_fds is not None:
                probe_fds.append(directory)
                if isinstance(lease, HeldFolderRemovalLease):
                    probe_fds.append(lease.descriptor)
            if not isinstance(lease, RefusedRemovalLease):
                if metadata is not None:
                    lease = UnreservedRemovalFolder()
                elif children and authorized is None and not build_folder_lock.parent_current(folder, directory):
                    lease = RefusedRemovalLease()
                elif children:
                    child_locks: list[int] = []
                    layout = (FixedFolderRemovalLayout.from_open_parent(folder, directory, FixedFolderRemovalRules.read())
                              if authorized is None else FixedFolderRemovalLayout.checked(folder, authorized))
                    with suppress(FileNotFoundError):
                        refusal = hold_child_leases_at(folder, directory, stack, layout, wait=wait,
                                                       probe_fds=child_locks)
                        lease = refusal if refusal is not None else replace(lease, child_locks=tuple(child_locks))
                    if probe_fds is not None:
                        probe_fds.extend(child_locks)
        except BuildFolderParentChanged:
            lease = RefusedRemovalLease()
        except FileNotFoundError:
            lease = RefusedRemovalLease() if authorize_removal or parent is not None else UnreservedRemovalFolder()
        except (OSError, ValueError):
            lease = RefusedRemovalLease()
        if authorized is not None and metadata is None and not isinstance(lease, RefusedRemovalLease):
            yield AuthorizedFolderRemovalLease(folder, authorized, lease, child_locks=lease.child_locks)
        else:
            yield lease


@contextmanager
def hold_move_name(path: Path, root: Path) -> Generator[HeldFolderRemovalLease | UnreservedRemovalFolder]:
    """Hold the exact old name. Leave an absent parent absent."""
    with ExitStack() as locks:
        try:
            directory = locks.enter_context(build_folder_lock.open_folder_parent(path, root, create=False))
        except FileNotFoundError:
            yield UnreservedRemovalFolder()
            return
        lease = _hold_free_lease(path, directory, locks, wait=False, create=True, transient_lock=True)
        if not isinstance(lease, HeldFolderRemovalLease):
            raise ValueError(f"{path}: the build folder lock is held. Rerun when idle")
        if lease.created:
            _ = locks.callback(_unlink_transient_lock, lease)
        yield lease


@contextmanager
def collector_lease(path: Path, *, children: bool = False, wait: bool = True) -> Generator[bool]:
    """Hold a managed folder's lease lock while a collector judges and removes it.

    Yield False when an owner holds the lease. A folder without a lock file has no lease.
    Use build_folder_lock_fd while the collector holds the lock.
    A lock file or lease record is judged by its folder's lease. With children, also hold every lease below the folder; a held one, or an unreadable
    folder, is busy.
    """
    with folder_removal_lease(path, children=children, wait=wait) as lease:
        yield not isinstance(lease, RefusedRemovalLease)


@contextmanager
def leased_build_folder(spec: BuildFolderSpec | UniqueBuildFolder | MainOutput | _FixedRepositoryFolder, *,
                        on_create: FolderCreationNotice = "untracked") -> Generator[Path]:
    """Hold the maker lease while a persistent folder is in use."""
    path = create_build_folder(spec, on_create=on_create)
    try:
        yield path
    finally:
        _release_build_folder(path)


def check_fixed_repository_placement(
    repo: str, *, machine: str, checkout_source: FixedCheckoutSource | Literal["folder-only"] = "folder-only",
) -> Path:
    """Check the configured location of a fixed repository folder."""
    settings = _settings()
    form = build_folder_form(machine, settings=settings)
    if not isinstance(form, FixedRepositoryBuildFolders):
        raise InvalidFolderForm(f"forms.build.{machine}: the build folder form must be per-repository")
    root = build_root(settings=settings, form=form)
    repository = _form_name(repo)
    parent = root / repository
    if _check_fixed_build_root(parent, settings, checked_root=root) != parent:
        raise InvalidFixedBuildRoot(f"{parent}: the fixed checkout parent must not be a symbolic link")
    if _CI_ADMISSION_DIRECTORY.match(machine) or machine == "typecheck-venv":
        raise InvalidFixedBuildRoot(f"{parent / machine}: the fixed checkout cannot use a scratch directory name")
    checkout = parent / machine
    if isinstance(checkout_source, FixedCheckoutSource) and checkout.resolve() == checkout:
        try:
            registration = fixed_lease_registration(checkout, folder_lease_fields(checkout))
        except FileNotFoundError:
            registration = FixedCheckoutNotRegistered()
        _check_unregistered_fixed_checkout(checkout, checkout_source, registration)
    if _check_fixed_build_root(checkout, settings, allow_managed_checkout=True, checked_root=root) != checkout:
        raise InvalidFixedBuildRoot(f"{checkout}: the fixed checkout must not be a symbolic link")
    return checkout


@contextmanager
def fixed_repository_build_folder(
    repo: str, *, machine: str, unit: str,
    checkout_source: FixedCheckoutSource | Literal["folder-only"] = "folder-only",
) -> Generator[Path]:
    """Hold the fixed repository folder on the machine that runs the build."""
    checkout = check_fixed_repository_placement(repo, machine=machine, checkout_source=checkout_source)
    request = _FixedRepositoryFolder(FixedRepositoryBuildFolders(machine), checkout.parent.parent,
                                     checkout.parent.name, _unit_name(unit), checkout_source)
    changes: tuple[Path, ...] = ()
    if isinstance(checkout_source, FixedCheckoutSource):
        common = git_files.at(checkout_source.repository.resolve(strict=True)).common_dir
        changes = (checkout, common / checkout_source.registration.value,
                   *(common / name for name in ("worktrees", "objects", "refs", "logs")))
    with hold_path_changes(changes), leased_build_folder(request) as path:
        yield path


def _check_unregistered_fixed_checkout(
    checkout: Path, source: FixedCheckoutSource | Literal["folder-only"], registration: FixedCheckoutRegistrationState,
) -> None:
    if isinstance(source, FixedCheckoutSource) and isinstance(registration, FixedCheckoutNotRegistered):
        repository = source.repository.resolve(strict=True)
        source = FixedCheckoutSource(repository, source.registration)
        _require_new_fixed_registration(checkout, source, git_files.at(repository).common_dir)


def _worktree_registration_leftovers(
    checkout: Path, staging: Path, *, plan: FixedCheckoutRegistration,
) -> Iterator[FixedRegistrationFinding]:
    registry = staging.parent / "worktrees"
    try:
        parent = os.open(registry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError as error:
        yield FixedRegistrationReadFailure(registry, str(error))
        return
    try:
        with os.scandir(parent) as entries:
            for entry in sorted(entries, key=lambda entry: entry.name):
                registration = registry / entry.name
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError as error:
                    yield FixedRegistrationReadFailure(registration, str(error))
                    continue
                try:
                    target = git_files.worktree_back_pointer(registration, parent=parent)
                except (OSError, ValueError, RuntimeError) as error:
                    yield FixedRegistrationReadFailure(registration / "gitdir", str(error))
                else:
                    legacy_stage = target.parent.parent
                    if not (
                        target in (checkout / ".git", staging / "checkout/.git")
                        or (plan is FixedCheckoutRegistration.MAC_SMOKE and target.name == ".git"
                            and legacy_stage.parent == checkout.parent and legacy_stage.name.startswith(".smoke-git-"))
                    ):
                        continue
                yield FixedRegistrationLeftover("worktree registration", registration)
    except OSError as error:
        yield FixedRegistrationReadFailure(registry, str(error))
    finally:
        os.close(parent)


def _fixed_registration_leftover(entry: FixedRegistrationLeftover) -> Iterator[FixedRegistrationFinding]:
    try:
        if _entry_exists(entry.path):
            yield entry
    except OSError as error:
        yield FixedRegistrationReadFailure(entry.path, str(error))


_FIXED_LEASE_TEMPORARY = re.compile(r"[0-9a-f]{16}\.tmp")


def _fixed_registration_siblings(
    checkout: Path, *, plan: FixedCheckoutRegistration,
) -> Iterator[FixedRegistrationFinding]:
    lease_prefix = lease_path(checkout).name + "."
    try:
        with os.scandir(checkout.parent) as entries:
            for entry in sorted(entries, key=lambda entry: entry.name):
                if plan is FixedCheckoutRegistration.MAC_SMOKE and entry.name.startswith(".smoke-git-"):
                    yield FixedRegistrationLeftover("staging folder", checkout.parent / entry.name)
                if entry.name.startswith(lease_prefix) and _FIXED_LEASE_TEMPORARY.fullmatch(
                    entry.name.removeprefix(lease_prefix)
                ):
                    yield FixedRegistrationLeftover("temporary file", checkout.parent / entry.name)
    except FileNotFoundError:
        pass
    except OSError as error:
        yield FixedRegistrationReadFailure(checkout.parent, str(error))
    try:
        with os.scandir(checkout) as entries:
            for entry in sorted(entries, key=lambda entry: entry.name):
                if atomic_file.temporary_target(entry.name) == ".git":
                    yield FixedRegistrationLeftover("temporary file", checkout / entry.name)
    except FileNotFoundError:
        pass
    except OSError as error:
        yield FixedRegistrationReadFailure(checkout, str(error))


def _require_new_fixed_registration(
    checkout: Path, source: FixedCheckoutSource, common_dir: Path, *, started: bool = False,
) -> None:
    staging = common_dir / source.registration.value
    findings: list[FixedRegistrationFinding] = []
    if started:
        findings.append(FixedRegistrationLeftover("registration start mark", lease_path(checkout)))
    findings.extend(_fixed_registration_leftover(FixedRegistrationLeftover(".git entry", checkout / ".git")))
    findings.extend(_fixed_registration_leftover(FixedRegistrationLeftover("staging folder", staging)))
    findings.extend(_fixed_registration_siblings(checkout, plan=source.registration))
    findings.extend(_worktree_registration_leftovers(checkout, staging, plan=source.registration))
    if findings:
        raise IncompleteFixedRegistration(checkout, source.repository, findings)


def _register_fixed_build_checkout(source: Path, checkout: Path, commit: str, staging: Path) -> None:
    """Link the fixed folder to its source and preserve existing files."""
    timeout = repository_git_timeout()
    common = staging.parent

    def git(*words: str) -> None:
        with checked_git_child(
            source, (checkout, staging), held_build_folder_descriptors(),
            git_changes=(common / "worktrees",),
        ) as (_, locks):
            _ = subprocess.run(["git", "-C", str(source), *words], check=True, capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, pass_fds=locks, timeout=timeout)

    if not any(checkout.iterdir()):
        git("worktree", "add", "--detach", str(checkout), commit)
        return

    try:
        staging.mkdir(mode=0o700)
    except FileExistsError as error:
        raise IncompleteFixedRegistration(
            checkout, source, (FixedRegistrationLeftover("staging folder", staging),),
        ) from error
    temporary = staging / "checkout"
    git("worktree", "add", "--detach", "--no-checkout", str(temporary), commit)
    directory = linked_build_checkout(temporary, source).git_dir
    pointer = checkout / ".git"
    atomic_file.write_text_atomic(directory / "gitdir", str(pointer) + "\n")
    atomic_file.write_text_atomic(pointer, f"gitdir: {directory}\n")
    # Keep the staging files inside the registration.
    _ = (temporary / ".git").rename(staging / "pointer")
    _ = staging.rename(directory / "registration-stage")


@contextmanager
def fixed_build_checkout_preparation(
    source: Path, path: Path, commit: str, *, registration: FixedCheckoutRegistration,
) -> Generator[git_files.Checkout]:
    """Verify the checkout and record its source after the first preparation."""
    source = source.resolve(strict=True)
    with build_folder_lock.folder_parent(path, build_root(), create=False) as directory:
        _current_copy_lock(path, directory)
        lease = _read_folder_lease(path, directory)
        if lease.get("machine") != path.name or lease.get("repository") != path.parent.name or "last_use" in lease:
            raise ValueError(f"{path}: the fixed build folder lease changed")
        state = fixed_lease_registration(path, lease)
        checkout_source = FixedCheckoutSource(source, registration)
        if isinstance(state, FixedCheckoutRegistering):
            _require_new_fixed_registration(path, state.source, state.common_dir, started=True)
        checkout_identity = CopyDirectoryIdentity.from_stat(path.stat())
        repository = git_files.at(source)
        common_identity = CopyDirectoryIdentity.from_stat(repository.common_dir_status)
        if isinstance(state, FixedCheckoutNotRegistered):
            if not may_remove_folder_tree(path):
                raise ValueError(f"{path}: cannot verify the fixed checkout source")
            require_no_fixed_build_folders(path, include_root=False)
            common_dir = repository.common_dir
            _require_new_fixed_registration(path, checkout_source, common_dir)
            _set_fixed_lease_registration(lease, FixedCheckoutRegistering(checkout_source, common_dir))
            _publish_lease(path, directory, lease)
            _register_fixed_build_checkout(source, path, commit, common_dir / registration.value)
        try:
            checkout = linked_build_checkout(path, source)
        except git_files.NotACheckout as error:
            raise ValueError(f"{path}: cannot verify the fixed checkout source") from error
        if not may_remove_folder_tree(path, checkout.git_dir):
            raise ValueError(f"{path}: the fixed checkout contains a mount")
        git_identity = CopyDirectoryIdentity.from_stat(checkout.git_dir_status)
        identity = FixedCheckoutIdentity(path.absolute(), source, checkout_identity, repository.common_dir,
                                         common_identity, checkout.git_dir, git_identity)
        if isinstance(state, FixedCheckoutRegistered) and state.identity != identity:
            raise ValueError(f"{path}: the fixed checkout source changed")
        yield checkout
        if isinstance(state, FixedCheckoutNotRegistered):
            _set_fixed_lease_registration(lease, FixedCheckoutRegistered(identity))
            _publish_lease(path, directory, lease)


def cargo_target_argument(words: Sequence[str]) -> str:
    """Read the last Cargo target directory before the test arguments."""
    target = "target"
    boundary = words.index("--") if "--" in words else len(words)
    for index, word in enumerate(words[:boundary]):
        if word == "--target-dir" and index + 1 < boundary:
            target = words[index + 1]
        elif word.startswith("--target-dir="):
            target = word.partition("=")[2]
    return target


def fixed_cargo_folder(checkout: Path, output: Path | str = "target") -> Path:
    """Keep the Cargo output in the fixed folder."""
    root = checkout.resolve()
    candidate = root / output
    target = candidate.resolve()
    if (candidate.is_symlink() or target == root or not target.is_relative_to(root)
            or (target.exists() and not target.is_dir())):
        raise InvalidFolderForm(f"{target}: the Cargo output must be a directory inside the build folder")
    return target


@dataclass(frozen=True)
class HeldFixedFolderCleanup:
    """The saved attempt owns the keep file while this lease is held."""
    checkout: Path
    directory: int

    def clear_keep(self) -> None:
        os.unlink(copy_keep_file(self.checkout).name, dir_fd=self.directory)


@dataclass(frozen=True)
class FixedFolderKeepAbsent:
    """This attempt has no keep file to clear."""


def read_fixed_folder_keep(path: Path) -> KeptCopy | FixedFolderKeepAbsent:
    """Read the keep reason for a fixed folder."""
    try:
        with build_folder_lock.open_folder_parent(path, path.parent, create=False) as directory:
            return _read_kept_copy(path, directory)
    except FileNotFoundError:
        return FixedFolderKeepAbsent()


@contextmanager
def fixed_folder_cleanup_lease(path: Path, record: Path) -> Generator[HeldFixedFolderCleanup | FixedFolderKeepAbsent]:
    """Lock the exact folder of a saved attempt for cleanup."""
    with ExitStack() as locks:
        try:
            directory = locks.enter_context(build_folder_lock.open_folder_parent(path, path.parent, create=False))
            descriptor = build_folder_lock.open_lock(path, directory, create=False)
        except FileNotFoundError:
            try:
                _ = copy_keep_file(path).lstat()
            except FileNotFoundError:
                yield FixedFolderKeepAbsent()
                return
            raise
        _ = locks.callback(os.close, descriptor)
        if (not _take_lock(descriptor, fcntl.LOCK_EX, wait=False)
                or not build_folder_lock.lock_current(path, directory, descriptor)):
            raise BlockingIOError(errno.EWOULDBLOCK, "the build folder is still held", str(path))
        try:
            owner = _read_kept_copy(path, directory).reason.partition("\n")[0]
        except FileNotFoundError:
            owner = ""
        if owner == str(record):
            _ = locks.enter_context(inherit_build_lock(descriptor))
            yield HeldFixedFolderCleanup(path, directory)
        else:
            yield FixedFolderKeepAbsent()


@contextmanager
def copy_build_folder(spec: BuildFolderSpec) -> Generator[Path]:
    """Keep the checkout locked and record its last use before release."""
    path = create_build_folder(spec)
    try:
        yield path
    finally:
        try:
            if spec.kind == "copy":
                mark_folder_use(path)
            with build_folder_lock.folder_parent(path, spec.parent, create=False) as directory:
                if spec.kind == "copy" and not _copy_is_kept(path, directory):
                    with suppress(FileNotFoundError):
                        os.unlink(copy_keep_file(path).name, dir_fd=directory)
                _write_lease(path, directory, spec, request=spec, released=True)
        finally:
            _release_build_folder(path)


def _unlink_transient_lock(lease: HeldFolderRemovalLease, *, require_current_parent: bool = False) -> None:
    if require_current_parent and (not build_folder_lock.parent_current(lease.folder, lease.directory)
                                   or _parent_has_symlink(lease.folder.parent)):
        return
    if build_folder_lock.lock_current(lease.folder, lease.directory, lease.descriptor):
        os.unlink(lease.folder.name + ".lock", dir_fd=lease.directory)


def _finish_transient_removal(lease: HeldFolderRemovalLease, parent: AuthorizedRemovalParent,
                              expected: dict[str, SidecarIdentity]) -> None:
    with suppress(OSError):
        if lease.removal_metadata(parent) == expected:
            _unlink_transient_lock(lease)


class FolderRemovalResult(Enum):
    REMOVED = "removed the folder"
    PROTECTED = "the folder is protected"
    LOCK_HELD = "the folder lock is held"
    LOCK_CHANGED = "the folder lock file changed"
    KEPT = "the folder has a keep file"
    REVIEW_ONLY = "the folder requires review"
    CLEANUP_KEPT = "the cleanup kept the folder"
    FOLDER_PRESENT = "the folder still exists after cleanup"


_removal_metadata: ContextVar[dict[tuple[int, str], tuple[HeldFolderRemovalLease, dict[str, SidecarIdentity]]]] = (
    ContextVar("removal_metadata", default={}))


def _removal_lease_refusal(lease: FolderRemovalLease) -> FolderRemovalResult:
    if isinstance(lease, RemovalLockHeld):
        return FolderRemovalResult.LOCK_HELD
    if isinstance(lease, KeptCopyRemovalLease):
        return FolderRemovalResult.KEPT
    return FolderRemovalResult.LOCK_CHANGED


def remove_build_folder(path: Path, *, temporary: bool = True, parent: AuthorizedRemovalParent | None = None,
                        wait: bool = True, expected: os.stat_result | None = None,
                        repair_access: bool = False, prepare: Callable[[], bool] | None = None,
                        child_locks: tuple[int, ...] = (), delete: RemovalTreeAction | None = None,
                        transient_lock: bool = False, before_stage: RemovalTreeAction | None = None,
                        prepare_locked: Callable[[HeldFolderRemovalLease], bool] | None = None,
                        before_release: Callable[[Path], None] | None = None, reserved_stage: Path | None = None) -> bool:
    """Remove a free folder through its checked parent."""
    return _remove_build_folder(path, temporary=temporary, parent=parent, wait=wait, expected=expected,
                                repair_access=repair_access, prepare=prepare, child_locks=child_locks,
                                delete=delete, transient_lock=transient_lock, before_stage=before_stage,
                                prepare_locked=prepare_locked, before_release=before_release,
                                reserved_stage=reserved_stage) is FolderRemovalResult.REMOVED


def remove_build_folder_result(path: Path, *, wait: bool, temporary: bool = True,
                               parent: AuthorizedRemovalParent | None = None, expected: os.stat_result | None = None,
                               delete: RemovalTreeAction | None = None,
                               before_stage: RemovalTreeAction | None = None,
                               prepare_locked: Callable[[HeldFolderRemovalLease], bool] | None = None,
                               before_release: Callable[[Path], None] | None = None) -> FolderRemovalResult:
    """Remove a folder through its checked parent and report the result."""
    return _remove_build_folder(path, wait=wait, temporary=temporary, parent=parent, expected=expected,
                                delete=delete, before_stage=before_stage, prepare_locked=prepare_locked,
                                before_release=before_release, detailed_refusal=True)


def _remove_build_folder(path: Path, *, temporary: bool = True, parent: AuthorizedRemovalParent | None = None,
                         wait: bool = True, expected: os.stat_result | None = None,
                         repair_access: bool = False, prepare: Callable[[], bool] | None = None,
                         child_locks: tuple[int, ...] = (), delete: RemovalTreeAction | None = None,
                         transient_lock: bool = False, before_stage: RemovalTreeAction | None = None,
                         owner_finished: bool = False,
                         prepare_locked: Callable[[HeldFolderRemovalLease], bool] | None = None,
                         before_release: Callable[[Path], None] | None = None,
                         detailed_refusal: bool = False, reserved_stage: Path | None = None) -> FolderRemovalResult:
    with ExitStack() as parents:
        if parent is None:
            try:
                parent = parents.enter_context(authorized_removal_parent(path))
            except FileNotFoundError:
                if expected is None and prepare_locked is None and (prepare is None or prepare() is not False):
                    return FolderRemovalResult.REMOVED
                return FolderRemovalResult.CLEANUP_KEPT
            except (RemovalTreeChanged, NotADirectoryError):
                return FolderRemovalResult.PROTECTED
        directory = parent.directory
        hidden = reserved_stage if reserved_stage is not None else removal_stage_path(path)
        try:
            _ = parents.enter_context(hold_removal_names(path, parent, hidden))
            _check_removal_sidecars(path, parent)
            layout = FixedFolderRemovalLayout.checked(path, parent)
            layout.check_root(path, directory, legacy_stage=False)
            with suppress(FileNotFoundError):
                if parent.protects(parent.check_entry(path.name)):
                    return FolderRemovalResult.PROTECTED
            lease = _hold_free_lease(path, directory, parents, wait=wait, create=True,
                                     check_parent=False, transient_lock=transient_lock, authorized=parent, layout=layout)
        except (OSError, ValueError):
            return FolderRemovalResult.PROTECTED
        if not isinstance(lease, HeldFolderRemovalLease):
            refusal = _removal_lease_refusal(lease)
            if refusal is FolderRemovalResult.KEPT and not detailed_refusal:
                return FolderRemovalResult.PROTECTED
            return refusal
        try:
            metadata = lease.removal_metadata(parent) if temporary or lease.created else {}
        except OSError:
            return FolderRemovalResult.LOCK_CHANGED
        if lease.created:
            _ = parents.callback(_finish_transient_removal, lease, parent, metadata.copy())
        if metadata:
            token = _removal_metadata.set({**_removal_metadata.get(), (directory, path.name): (lease, metadata)})
            _ = parents.callback(_removal_metadata.reset, token)

        def retire() -> bool:
            if before_release is not None:
                before_release(path)
            try:
                lease.retire_removal_metadata(parent, metadata)
            except RemovalTreeChanged:
                return False
            return True
        if prepare is not None or prepare_locked is not None:
            try:
                _check_preparation_mounts(path, parent, repair_access=repair_access)
                check_fixed_removal(path, parent, repair_access=repair_access)
            except (RemovalTreeChanged, FixedBuildFolderRemovalRefused):
                return FolderRemovalResult.PROTECTED
        if prepare_locked is not None and not prepare_locked(lease):
            return FolderRemovalResult.CLEANUP_KEPT
        try:
            allocated = parent.check_entry(path.name)
        except RemovalTreeChanged:
            return FolderRemovalResult.PROTECTED
        except FileNotFoundError:
            if expected is not None:
                return FolderRemovalResult.CLEANUP_KEPT
            if temporary and not retire():
                return FolderRemovalResult.LOCK_CHANGED
            if prepare is None or prepare() is not False:
                return FolderRemovalResult.REMOVED
            return FolderRemovalResult.CLEANUP_KEPT
        if expected is not None and not os.path.samestat(expected, allocated):
            return FolderRemovalResult.CLEANUP_KEPT
        if prepare is not None and not prepare():
            return FolderRemovalResult.CLEANUP_KEPT
        canonical = parent.canonical(path)
        review_temporary = (_TEMPORARY_BUILD_NAME.fullmatch(path.name) is not None
                            and parent.build_root in (canonical.parent, canonical.parent.parent)
                            and _folder_exists(lease_path(path), directory)
                            and (owner_finished or lease.owner_state() is LeaseOwnerState.ENDED))
        try:
            result = _remove_folder(path, parent, allocated, wait=wait, repair_access=repair_access,
                                    child_locks=child_locks, delete=delete, before_stage=before_stage,
                                    review_temporary=review_temporary, reserved_stage=hidden)
            if result is not FolderRemovalResult.REMOVED:
                return result if detailed_refusal else FolderRemovalResult.CLEANUP_KEPT
        except TemporaryFolderReview:
            return FolderRemovalResult.REVIEW_ONLY
        if _folder_exists(path, directory):
            return FolderRemovalResult.FOLDER_PRESENT
        if temporary and not retire():
            return FolderRemovalResult.LOCK_CHANGED
        return FolderRemovalResult.REMOVED


def remove_folder(path: Path) -> None:
    """Remove a free folder and repair its permissions when needed."""
    removal = _remove_build_folder(path, repair_access=True)
    if removal is not FolderRemovalResult.REMOVED:
        raise PermissionError(f"{path}: {removal.value}")


def _form_children(parent: Path) -> Iterator[Path]:
    """List real child directories without following links."""
    with os.scandir(parent) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield Path(entry.path)


def form_folders(root: Path, protected: Container[str]) -> Iterator[tuple[Path, FolderForm]]:
    """List each folder with a form under the repository folders of the build root.

    Skip the root exceptions, the protected names, old-* folders and links. Report an unverified path.
    """
    for repo in sorted(_form_children(root)):
        if repo.name in BUILD_ROOT_EXCEPTIONS or repo.name in protected or repo.name.startswith("old-"):
            continue
        yield from repository_folder_forms(repo)


def repository_folder_forms(repo: Path) -> Iterator[tuple[Path, FolderForm]]:
    """List the build forms in one repository folder."""
    for entry in _form_children(repo):
        for path in (entry,) if entry.name == "main" else _form_children(entry):
            form = parse_form(path)
            if isinstance(form, (WorktreeOutput, BuildCopy, MainOutput, CiOutput)):
                yield path, form
            elif isinstance(form, UnverifiedFolderPath):
                print(f"build folders: {path}: {form.error}", file=sys.stderr)


def expired_folder(path: Path, *, cutoff: float, parent: AuthorizedRemovalParent | None = None) -> bool:
    """Check the folder's age, lease, staff home and process use."""
    with ExitStack() as selected:
        if parent is not None:
            _ = selected.enter_context(use_selected_removal_parent(path, parent))
        if not _folder_has_old_use(path, cutoff):
            return False
    location = path if parent is None else parent.canonical(path)
    root = build_root().resolve() if parent is None else parent.build_root
    return bool(_output_folder_protection().unprotected_output_folders((location,), root))


def staff_home_output_use(path: Path, root: Path) -> str:
    return _output_folder_protection().staff_home_output_use(path, root)


def copy_removal_use(paths: tuple[Path, ...], root: Path, held: ExitStack, ignored_fds: frozenset[int]) -> str:
    """Check use after the numbered copy removal leases are held."""
    return _output_folder_protection().copy_removal_use(paths, root, held, ignored_fds)


class _OutputFolderProtection(Protocol):
    def recorded_output_names(self, checkout: Path, /, *, verify_assignments: bool = False) -> tuple[Path, ...]: ...
    def managed_move_names(self) -> Iterator[PublicationName]: ...
    def unprotected_output_folders(self, paths: tuple[Path, ...], root: Path, /) -> tuple[Path, ...]: ...
    def staff_home_output_use(self, path: Path, root: Path, /) -> str: ...
    def copy_removal_use(self, paths: tuple[Path, ...], root: Path, held: ExitStack,
                         ignored_fds: frozenset[int], /) -> str: ...


def _output_folder_protection() -> _OutputFolderProtection:
    return cast(_OutputFolderProtection, cast(object, import_module("scripts.lib.finished_output")))


def folders_with_old_use(paths: Iterable[Path], *, cutoff: float) -> tuple[Path, ...]:
    """Select folders that pass the age and lease checks."""
    return tuple(path for path in paths if _folder_has_old_use(path, cutoff))


def _folder_has_old_use(path: Path, cutoff: float) -> bool:
    parent = selected_removal_parent(path)
    form = parse_form(path) if parent is None else parent.form(path)
    if not isinstance(form, (WorktreeOutput, MainOutput, BuildCopy)):
        return False
    if parent is not None:
        with folder_removal_lease(path, wait=False, parent=parent) as lease:
            return (isinstance(lease, AuthorizedFolderRemovalLease)
                    and _folder_has_expired(path, parent.directory, cutoff, form, parent=parent))
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(build_folder_lock.folder_parent(path, build_root(), create=False))
            lease = _hold_free_lease(path, directory, stack, wait=False, create=False)
            return (not isinstance(lease, RefusedRemovalLease)
                    and _folder_has_expired(path, directory, cutoff, form))
        except FileNotFoundError:
            return False


def _folder_has_expired(path: Path, directory: int, cutoff: float, form: FolderForm, *,
                        parent: AuthorizedRemovalParent | None = None) -> bool:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    folder = os.open(path.name, flags, dir_fd=directory)
    try:
        info = os.fstat(folder)
        if info.st_dev != os.fstat(directory).st_dev:
            return False
        if parent is not None:
            _check_removal_mount(path, folder, parent.mount, parent.mounts)
        try:
            stamp = os.stat(COPY_USE_STAMP, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            if not isinstance(form, BuildCopy):
                return False
            try:
                fields = _read_folder_lease(path, directory, authorized=parent)
                return (fields.get("ready") is False
                        and _lease_time(fields.get("last_use")).timestamp() <= cutoff
                        and isinstance(_numbered_copy_record(path, form, directory, parent=parent), NumberedCopySource))
            except (OSError, ValueError, RuntimeError):
                return False
        return stat.S_ISREG(stamp.st_mode) and stamp.st_mtime <= cutoff
    finally:
        os.close(folder)


class FolderPairRelease(Enum):
    RELEASED = "released the build folder pair"
    PAIR_ABSENT = "the build folder pair is absent"
    PARTIAL = "only part of the build folder pair was released"
    PAIR_KEPT = "the lease record and lock could not be removed"
    FOLDER_PRESENT = "the folder path still exists"
    LOCK_HELD = "the build folder lock is held or changed"
    PARENT_ABSENT = "the parent folder is absent"
    PARENT_LINK = "the parent path contains a symbolic link"


def release_removed_folder(path: Path, *, parent: AuthorizedRemovalParent,
                           before_release: Callable[[Path], None] | None = None) -> FolderPairRelease:
    """Release the lease and lock through the checked parent."""
    try:
        with hold_publication_names(removal_publication_names(parent, path), extend=True):
            return _release_held_folder(path, parent, before_release)
    except PublicationNameHeld:
        return FolderPairRelease.LOCK_HELD


def _release_held_folder(path: Path, parent: AuthorizedRemovalParent,
                         before_release: Callable[[Path], None] | None) -> FolderPairRelease:
    path = path.absolute()
    _check_removal_sidecars(path, parent)
    check_fixed_removal(path, parent)
    directory = parent.directory
    if _folder_exists(path, directory):
        return FolderPairRelease.FOLDER_PRESENT
    lock_name = path.name + ".lock"
    names = (path.name + ".lease.json", lock_name)
    present = {name for name in names if _folder_exists(path.with_name(name), directory)}
    if not present:
        return FolderPairRelease.PAIR_ABSENT
    if _parent_has_symlink(path.parent):
        return FolderPairRelease.PAIR_KEPT
    try:
        parent.recheck(path)
    except (FileNotFoundError, RemovalTreeChanged):
        return FolderPairRelease.PAIR_KEPT
    with ExitStack() as locks:
        lease = _hold_free_lease(path, directory, locks, wait=False, create=True,
                                 check_parent=False, authorized=parent, transient_lock=True)
        if not isinstance(lease, HeldFolderRemovalLease):
            return FolderPairRelease.LOCK_HELD
        if lease.created:
            _ = locks.callback(_unlink_transient_lock, lease, require_current_parent=True)
        if not build_folder_lock.parent_current(path, directory) or _parent_has_symlink(path.parent):
            return FolderPairRelease.PAIR_KEPT
        identities = lease.sidecar_identities()
        if before_release is not None:
            before_release(path)
        _check_removal_sidecars(path, parent)
        removed = lease.unlink_matching_sidecars(identities, reject_parent_links=True)
        if present <= removed and lock_name in removed:
            return FolderPairRelease.RELEASED
        if removed:
            return FolderPairRelease.PARTIAL
        if _folder_exists(path, directory):
            return FolderPairRelease.FOLDER_PRESENT
        return FolderPairRelease.PAIR_KEPT


@dataclass(frozen=True)
class NamedFolderPair:
    """The lock and lease that a removed worktree or output can leave."""

    path: Path
    unit: str


@dataclass(frozen=True)
class DirectTestRunPair:
    """A direct test run under a worktree output, or its remaining pair."""

    path: Path
    unit: str


@dataclass(frozen=True)
class GateTestRunPair:
    """A gate test run or its remaining pair, with its gate parent."""

    path: Path
    unit: str
    parent: GateTestRunsParent


LeftoverPair = NamedFolderPair | DirectTestRunPair | GateTestRunPair


@dataclass(frozen=True)
class CopyTestRunsParent:
    """The gate test runs parent and the numbered copy that uses it."""

    path: Path
    copy: Path
    unit: str


@dataclass(frozen=True)
class NamedTestRunsParent:
    """The gate test runs parent for a named worktree output."""

    path: Path
    output: Path
    unit: str


GateTestRunsParent = CopyTestRunsParent | NamedTestRunsParent


@dataclass(frozen=True)
class BuildUnitParent:
    """The parent of a unit's numbered copies and worktree outputs."""

    path: Path
    unit: str


def gate_test_runs_parent(output: Path, root: Path) -> GateTestRunsParent | None:
    """Identify the gate parent from the copy or output path."""
    form = parse_resolved_form(output, root)
    if isinstance(form, (BuildCopy, WorktreeOutput)):
        parent = root / TEST_RUNS_NAME / output.relative_to(root)
        if isinstance(form, BuildCopy):
            return CopyTestRunsParent(parent, output, form.unit)
        return NamedTestRunsParent(parent, output, form.unit)
    return None


def leftover_pair(path: Path) -> LeftoverPair | GateTestRunsParent | BuildUnitParent | None:
    """Identify a folder pair, a test run, or a parent that can be pruned."""
    absolute = path.absolute()
    try:
        if absolute.parent.resolve() != absolute.parent:
            return None
        build = build_root().resolve()
        if absolute.is_relative_to(build):
            parts = absolute.relative_to(build).parts
            if len(parts) in (4, 5) and parts[0] == TEST_RUNS_NAME:
                parent = gate_test_runs_parent(build.joinpath(*parts[1:4]), build)
                if len(parts) == 4:
                    return parent
                if parent is not None:
                    return GateTestRunPair(absolute, parent.unit, parent)
                return None
            if len(parts) == 2 and parts[0] != TEST_RUNS_NAME and not excluded_build_root_child(parts[0]):
                directory = unit_folder(*parts, root=build)
                return BuildUnitParent(directory, directory.name)
            if len(parts) == 5 and parts[3] == TEST_RUNS_NAME:
                output = parse_resolved_form(absolute.parent.parent, build)
                if isinstance(output, WorktreeOutput):
                    return DirectTestRunPair(absolute, output.unit)
            form = parse_resolved_form(absolute, build)
            return NamedFolderPair(absolute, form.unit) if isinstance(form, WorktreeOutput) else None
        workspace = Path(_settings().text("roots.workspace")).expanduser().resolve()
        if absolute.is_relative_to(workspace) and len(parts := absolute.relative_to(workspace).parts) == 3:
            _ = _form_name(parts[0]), _short_name(parts[2])
            return NamedFolderPair(absolute, _unit_name(parts[1]))
    except (OSError, ValueError, RuntimeError):
        return None
    return None


class TestRunsParentPrune(Enum):
    ABSENT = "the test-run copy parent is absent"
    NOT_EMPTY = "the test-run copy parent is not empty"
    BUSY = "the test-run copy parent is busy"
    COPY_PRESENT = "the numbered copy or its lock exists"
    COPY_CLAIMED = "the numbered copy claim is held"
    WORKTREE_OUTPUT_PRESENT = "its worktree output exists"
    WORKTREE_OUTPUT_CLAIMED = "its worktree output claim is held"


@dataclass(frozen=True)
class PrunedTestRunsParents:
    paths: tuple[Path, ...]


class EmptyParentPrune(Enum):
    """The record before an empty parent removal or after its failure."""

    INTENT = "intent"
    FAILED = "failed"


def _rmdir_with_current_parent(path: Path, parent: AuthorizedRemovalParent,
                               record_prune: Callable[[Path, EmptyParentPrune], None] | None, *,
                               expected: os.stat_result | None = None) -> None:
    """Remove an empty folder through its checked parent."""
    names = removal_publication_names(parent, path)
    with hold_publication_names(names, extend=True):
        try:
            parent.recheck(path)
        except RemovalTreeChanged as error:
            raise BuildFolderParentChanged(str(path.parent)) from error
        _rmdir_held_parent(path, parent, record_prune, expected=expected)


def _rmdir_held_parent(path: Path, parent: AuthorizedRemovalParent,
                      record_prune: Callable[[Path, EmptyParentPrune], None] | None, *,
                      expected: os.stat_result | None) -> None:
    if not build_folder_lock.parent_current(parent.canonical(path), parent.directory):
        raise BuildFolderParentChanged(str(path.parent))
    info = parent.check_entry(path.name)
    if expected is not None and not os.path.samestat(expected, info):
        raise BuildFolderParentChanged(str(path))
    with parent.open_child(path.name, info) as child:
        if os.listdir(child.directory):
            raise OSError(errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), path)
        if record_prune is not None:
            record_prune(path, EmptyParentPrune.INTENT)
        try:
            if not os.path.samestat(info, parent.check_entry(path.name)):
                raise BuildFolderParentChanged(str(path))
            os.rmdir(path.name, dir_fd=parent.directory)
        except OSError:
            if record_prune is not None:
                record_prune(path, EmptyParentPrune.FAILED)
            raise


def _prune_test_runs_unit(unit: Path, directory: AuthorizedRemovalParent,
                          record_prune: Callable[[Path, EmptyParentPrune], None] | None) -> bool:
    """Remove the same unit directory if it is still empty."""
    try:
        with directory.enclosing_parent() as repository:
            _rmdir_with_current_parent(unit, repository, record_prune, expected=os.fstat(directory.directory))
    except (BuildFolderParentChanged, PublicationNameHeld):
        return False
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EBUSY):
            print(f"kept {unit}: {error}", file=sys.stderr)
        return False
    return True


def prune_test_runs_parents(parent: GateTestRunsParent, *,
                            record_prune: Callable[[Path, EmptyParentPrune], None] | None = None
                            ) -> PrunedTestRunsParents | TestRunsParentPrune:
    """Prune empty gate parents while the copy or worktree output is absent."""
    path = parent.path
    root = build_root().resolve()
    pruned: list[Path] = []
    try:
        with authorized_removal_parent(path) as directory, ExitStack() as claims:
            _ = claims.enter_context(hold_removal_names(path, directory))
            if isinstance(parent, CopyTestRunsParent):
                _ = claims.enter_context(build_folder_claim_lock(parent.copy, root, exclusive=True))
                try:
                    with build_folder_lock.folder_parent(parent.copy, Path(path.anchor), create=False) as copy_directory:
                        if (_folder_exists(parent.copy, copy_directory)
                                or _folder_exists(parent.copy.with_name(parent.copy.name + ".lock"), copy_directory)):
                            return TestRunsParentPrune.COPY_PRESENT
                except FileNotFoundError:
                    pass
            else:
                _ = claims.enter_context(build_folder_claim_lock(parent.output, root, exclusive=True))
                with (suppress(FileNotFoundError),
                      build_folder_lock.folder_parent(parent.output, root, create=False) as output_directory):
                    if _folder_exists(parent.output, output_directory):
                        return TestRunsParentPrune.WORKTREE_OUTPUT_PRESENT
            try:
                _rmdir_with_current_parent(path, directory, record_prune)
            except BuildFolderParentChanged:
                raise
            except FileNotFoundError:
                pass
            else:
                pruned.append(path)
            claims.close()
            if _prune_test_runs_unit(path.parent, directory, record_prune):
                pruned.append(path.parent)
    except BuildFolderClaimHeld:
        if isinstance(parent, CopyTestRunsParent):
            return TestRunsParentPrune.COPY_CLAIMED
        return TestRunsParentPrune.WORKTREE_OUTPUT_CLAIMED
    except PublicationNameHeld:
        return TestRunsParentPrune.BUSY
    except FileNotFoundError:
        return TestRunsParentPrune.ABSENT
    except OSError as error:
        if error.errno == errno.ENOTEMPTY:
            return TestRunsParentPrune.NOT_EMPTY
        if error.errno == errno.EBUSY:
            return TestRunsParentPrune.BUSY
        raise
    return PrunedTestRunsParents(tuple(pruned)) if pruned else TestRunsParentPrune.ABSENT


def prune_build_unit(parent: BuildUnitParent, *, record_prune: Callable[[Path, EmptyParentPrune], None] | None = None) -> None:
    """Remove an empty unit folder while the allocation lock prevents new copies."""
    path = parent.path
    with (authorized_removal_parent(path) as directory,
          hold_publication_names(removal_publication_names(directory, path), extend=True),
          unit_allocation_lock(path, root=build_root().resolve(), exclusive=True)):
        _rmdir_with_current_parent(path, directory, record_prune)


@dataclass(frozen=True)
class _OpenUnitLockEntry:
    path: Path
    parent: AuthorizedRemovalParent
    descriptor: int
    created: bool = False

    def recheck(self) -> os.stat_result:
        self.parent.check_current(self.path)
        held = os.fstat(self.descriptor)
        current = self.parent.check_entry(self.path.name)
        if not os.path.samestat(held, current) or (not stat.S_ISDIR(held.st_mode) and held.st_nlink != 1):
            raise ValueError(f"{self.path}: the unit lock tree changed")
        return held

    def unlink(self) -> None:
        _ = self.recheck()
        os.unlink(self.path.name, dir_fd=self.parent.directory)


@contextmanager
def _hold_unit_removal_lock(path: Path, parent: AuthorizedRemovalParent, *,
                            create: bool = False) -> Generator[_OpenUnitLockEntry]:
    lock = path.with_suffix("")
    directory = parent.directory
    try:
        descriptor = build_folder_lock.open_lock(lock, directory, create=create, exclusive=True)
    except FileExistsError:
        descriptor = build_folder_lock.open_lock(lock, directory, create=False)
        created = False
    else:
        created = create
    try:
        _check_removal_mount(path, descriptor, parent.mount, parent.mounts)
        if not build_folder_lock.take_lock(descriptor, fcntl.LOCK_EX, build_folder_lock.NO_WAIT):
            raise BlockingIOError(f"{path}: the lock is held")
        entry = _OpenUnitLockEntry(path, parent, descriptor, created)
        _ = entry.recheck()
        try:
            yield entry
        except BaseException:
            if created:
                with suppress(OSError, ValueError):
                    entry.unlink()
            raise
    finally:
        os.close(descriptor)


def _hold_unit_claim_tree(path: Path, parent: AuthorizedRemovalParent, held: ExitStack) -> Iterator[_OpenUnitLockEntry]:
    folder = held.enter_context(parent.open_child(path.name, parent.check_entry(path.name)))
    for name in sorted(os.listdir(folder.directory)):
        child = path / name
        inode = folder.check_entry(name)
        if stat.S_ISDIR(inode.st_mode):
            yield from _hold_unit_claim_tree(child, folder, held)
        elif stat.S_ISREG(inode.st_mode) and child.suffix == ".lock":
            yield held.enter_context(_hold_unit_removal_lock(child, folder))
        else:
            raise ValueError(f"{child}: expected a regular lock file or directory")
    yield _OpenUnitLockEntry(path, parent, folder.directory)


def _recheck_unit_claim_tree(claim_tree: Path, parent: AuthorizedRemovalParent,
                            entries: Sequence[_OpenUnitLockEntry]) -> None:
    """Check every opened inode and directory before any unlink."""
    children: dict[Path, set[str]] = {}
    for entry in entries:
        children.setdefault(entry.path.parent, set()).add(entry.path.name)
    if parent.contains(claim_tree.name) != bool(entries):
        raise ValueError(f"{claim_tree}: the unit lock tree changed")
    for entry in entries:
        if stat.S_ISDIR(entry.recheck().st_mode) and set(os.listdir(entry.descriptor)) != children.get(entry.path, set()):
            raise ValueError(f"{entry.path}: the unit lock tree changed")


def remove_gone_unit_locks(parent: BuildUnitParent, *, require_authority: Callable[[], str],
                           record_removal: Callable[[Path, str], None]) -> bool:
    """Check authority and remove locks. Return whether a pre-existing lock was removed."""
    path = parent.path
    root = build_root().resolve()
    repo, unit = path.relative_to(root).parts
    if (parent.unit != unit or path != unit_folder(repo, unit, root=root)
            or excluded_build_root_child(repo) or repo == TEST_RUNS_NAME):
        raise ValueError(f"{path}: expected a build unit path")
    relative = path.relative_to(root)
    claim_tree = root / _CLAIM_LOCKS / relative
    claim_file = claim_tree.with_name(claim_tree.name + ".lock")
    allocation_file = root / _UNIT_LOCKS / relative.with_name(relative.name + ".lock")
    _ = require_authority()
    with ExitStack() as held:
        _ = held.enter_context(hold_publication_names((PublicationName(root, path),), extend=True))
        # Check both parent walks before creating either coordination lock.
        allocation_parent = held.enter_context(
            authorized_removal_parent(allocation_file, create=True, area=RemovalArea.UNIT_LOCKS))
        claims_parent = held.enter_context(
            authorized_removal_parent(claim_tree, create=True, area=RemovalArea.UNIT_LOCKS))
        allocation = held.enter_context(_hold_unit_removal_lock(allocation_file, allocation_parent, create=True))
        claim = held.enter_context(_hold_unit_removal_lock(claim_file, claims_parent, create=True))
        entries = list(_hold_unit_claim_tree(claim_tree, claims_parent, held)) if claims_parent.contains(claim_tree.name) else []
        caller = require_authority()
        with suppress(FileNotFoundError), authorized_removal_parent(path) as unit_parent:
            if unit_parent.contains(path.name):
                raise ValueError(f"{path}: the unit folder exists")
        _recheck_unit_claim_tree(claim_tree, claims_parent, entries)
        _ = claim.recheck()
        _ = allocation.recheck()
        removed_lock = False
        # Remove the allocation lock last. A new copy can start after that unlink.
        for entry in (*entries, claim, allocation):
            if stat.S_ISDIR(entry.recheck().st_mode):
                os.rmdir(entry.path.name, dir_fd=entry.parent.directory)
            else:
                if not entry.created:
                    record_removal(entry.path, caller)
                entry.unlink()
                removed_lock |= not entry.created
        return removed_lock


def leftover_lease_fields(path: Path, *, parent: AuthorizedRemovalParent | None = None) -> dict[str, object]:
    """Read the lease of a leftover pair; a lone lock has no lease, so it has no fields."""
    try:
        if parent is not None:
            return folder_lease_fields(path, parent=parent)
        with build_folder_lock.folder_parent(path, Path(path.anchor), create=False) as directory:
            return _read_folder_lease(path, directory)
    except FileNotFoundError:
        return {}


class _ScratchBorrowerCheck(Protocol):
    def build_folder_has_borrowers(self, path: Path) -> bool: ...


def _publish_test_run_release(path: Path, parent: AuthorizedRemovalParent, allocated: os.stat_result,
                              maker: os.stat_result) -> None:
    parent.check_current(path)
    if (not os.path.samestat(maker, parent.check_entry(path.name + ".lock"))
            or not os.path.samestat(allocated, parent.check_entry(path.name))):
        raise RemovalTreeChanged(f"{path}: the test run changed before release")
    fields = _read_folder_lease(path, parent.directory, authorized=parent)
    _publish_lease(path, parent.directory, {**fields, "released": True})


def _finish_temporary(path: Path, parent: AuthorizedRemovalParent, allocated: os.stat_result, *,
                      descriptor: int, temporary: bool,
                      test_run_owner: int | Literal["not-test-run"],
                      release_hold: ExitStack | None = None,
                      release_stage: Path | None = None,
                      keep_on_exit: Callable[[], bool] | Literal["remove"] = "remove",
                      gate: Path | None = None) -> None:
    if _locks.get(descriptor) != path:
        return
    retry_release: os.stat_result | None = None
    try:
        stage = release_stage if release_stage is not None else removal_stage_path(path)
        if test_run_owner == os.getpid():
            release_names = removal_publication_names(parent, path, gate=gate)
            stage_names = removal_publication_names(parent, stage, gate=gate)
            maker = os.fstat(descriptor)
            if not build_folder_lock.lock_current(path, parent.directory, descriptor):
                return
            try:
                publication = host_publications() if gate is not None else nullcontext()
                with publication, hold_publication_names(stage_names, extend=True, shared=release_names):
                    _publish_test_run_release(path, parent, allocated, maker)
            except PublicationNameHeld:
                retry_release = maker
    except (FileNotFoundError, RemovalTreeChanged, BuildFolderParentChanged):
        return
    finally:
        _release_build_folder(path, descriptor=descriptor)
        if release_hold is not None:
            release_hold.close()
    with ExitStack() as claim:
        if gate is not None:
            _ = claim.enter_context(host_publications())
        try:
            if retry_release is not None:
                with hold_publication_names(
                    removal_publication_names(parent, stage, gate=gate), extend=True, wait=True,
                    shared=removal_publication_names(parent, path, gate=gate),
                ):
                    _publish_test_run_release(path, parent, allocated, retry_release)
            _ = claim.enter_context(hold_removal_names(path, parent, stage, gate=gate))
            if not os.path.samestat(allocated, parent.check_entry(path.name)):
                return
        except (PublicationNameHeld, FileNotFoundError, RemovalTreeChanged):
            return
        if callable(keep_on_exit) and keep_on_exit():
            return
        root = parent.build_root
        location = parent.canonical(path)
        canonical = (location if _TEMPORARY_BUILD_NAME.fullmatch(path.name) is not None
                     and root in (location.parent, location.parent.parent)
                     and _folder_exists(lease_path(path), parent.directory) else None)
        if canonical is not None:
            try:
                _ = claim.enter_context(build_folder_claim_lock(canonical, root, exclusive=True))
            except BuildFolderClaimHeld:
                return

        def prepare() -> bool:
            if canonical is None:
                return True
            scratch = cast(_ScratchBorrowerCheck, cast(object, import_module("scripts.lib.scratch")))
            return not scratch.build_folder_has_borrowers(canonical)

        _ = _remove_build_folder(path, temporary=temporary, parent=parent, expected=allocated,
                                 repair_access=True, prepare=prepare, owner_finished=True, reserved_stage=stage)


def recover_staged_folder(source: Path, name: str, device: int, inode: int, *,
                          parent: AuthorizedRemovalParent | None = None,
                          delete: RemovalTreeAction | None = None,
                          check_absent: Callable[[], None] | None = None) -> bool:
    """Resolve the staging folder recorded in the source removal intent."""
    if _HIDDEN_REMOVAL.fullmatch(name) is None or name == source.name:
        return False
    path = source.with_name(name)
    if parent is not None:
        return _recover_staged_folder(path, parent, wait=False, identity=(device, inode), source=source, delete=delete,
                                      check_absent=check_absent)
    with ExitStack() as parents:
        try:
            parent = parents.enter_context(authorized_removal_parent(path))
        except (FileNotFoundError, RemovalTreeChanged, NotADirectoryError):
            return False
        return _recover_staged_folder(path, parent, wait=False, identity=(device, inode), source=source, delete=delete,
                                      check_absent=check_absent)


def _recover_staged_folder(path: Path, parent: AuthorizedRemovalParent, *, wait: bool,
                           identity: tuple[int, int] | None = None, source: Path | None = None,
                           delete: RemovalTreeAction | None = None,
                           check_absent: Callable[[], None] | None = None) -> bool:
    """Hold the staging lock through deletion of the matching folder."""
    parent = parent.for_target(path)
    directory = parent.directory
    with ExitStack() as leases:
        original: os.stat_result | None = None
        child_lease_fds: list[int] = []
        try:
            _ = leases.enter_context(hold_removal_names(source or path, parent, *((path,) if source else ())))
            parent.recheck(source or path)
            _check_removal_sidecars(path, parent)
            stage = _hold_free_lease(path, directory, leases, wait=wait, authorized=parent)
            if isinstance(stage, UnreservedRemovalFolder):
                if _folder_exists(path, directory) or _removal_metadata_exists(path, directory):
                    return False
                if check_absent is not None:
                    check_absent()
                return True
            if not isinstance(stage, HeldFolderRemovalLease):
                return False
            lock_name = path.name + ".lock"
            lock = os.fstat(stage.descriptor)
            if lock.st_uid != os.geteuid() or not build_folder_lock.is_marked_lock(lock_name, directory, lock):
                return False
            try:
                recorded = _read_folder_lease(path, directory, allow_empty=True, authorized=parent)
            except FileNotFoundError:
                recorded = {}
            if _folder_exists(path, directory):
                original = parent.check_entry(path.name)
                if not stat.S_ISDIR(original.st_mode) or parent.protects(original):
                    return False
                if identity is not None and identity != (original.st_dev, original.st_ino):
                    return False
                _check_preparation_mounts(path, parent, repair_access=True)
                if not recorded and identity is None:
                    _publish_lease(path, directory, _staging_identity(original))
                elif recorded != _staging_identity(original):
                    return False
            elif identity is not None and recorded and recorded != {"device": identity[0], "inode": identity[1]}:
                return False
            expected = stage.removal_metadata(parent)
            if original is not None:
                layout = FixedFolderRemovalLayout.checked(source or path, parent)
                refusal = hold_child_leases_at(path, directory, leases, layout, wait=wait, repair_access=True,
                                               legacy_stage=source is None, probe_fds=child_lease_fds)
                if isinstance(refusal, RefusedRemovalLease):
                    return False
                if stage.removal_metadata(parent) != expected:
                    return False
        except (OSError, ValueError):
            return False
        if original is not None:
            try:
                source_record = source if source is not None else UnrecordedRemovalSource()
                tree = CheckedRemovalTree(path, parent, original, source=source_record,
                                          child_lease_fds=tuple(child_lease_fds))
                if delete is None:
                    tree.remove(repair_access=True)
                else:
                    delete(tree)
            except (FixedBuildFolderRemovalRefused, RemovalTreeChanged, ValueError):
                return False
        if (_folder_exists(path, directory)
                or not build_folder_lock.lock_current(path, directory, stage.descriptor)):
            return False
        if original is None and check_absent is not None:
            check_absent()
        try:
            _check_removal_sidecars(path, parent)
            stage.retire_removal_metadata(parent, expected)
            return not _removal_metadata_exists(path, directory)
        except (OSError, ValueError):
            return False


def sweep_temporary_build_folders(parent: Path, *, wait: bool = True) -> None:
    """Remove free allocations in a parent reserved for temporary maker folders.
    With wait False, a held folder costs one lock try, not the probe wait."""
    try:
        root: Path | UseConfiguredValue = UseConfiguredValue.CURRENT
        if parent.name == TEST_RUNS_NAME:
            inherited = inherited_temporary_parent().resolve()
            test_root = _test_run_temporary_root(inherited)
            if test_root != inherited and parent.absolute() == test_root / TEST_RUNS_NAME:
                # Open the direct test parent through the shared root to check for mounts.
                root = test_root
        with authorized_removal_parent(parent / "entry", root=root) as authorized:
            directory = authorized.directory
            names: set[str] = set()
            for entry in os.listdir(directory):
                match = _METADATA.fullmatch(entry)
                if match is None:
                    continue
                name = match[1]
                if _HIDDEN_REMOVAL.fullmatch(name) is None or entry == name + ".lock":
                    names.add(name)
            for name in sorted(names):
                path = parent / name
                if _HIDDEN_REMOVAL.fullmatch(name) is not None:
                    _ = _recover_staged_folder(path, authorized, wait=wait)
                else:
                    _ = remove_build_folder(path, parent=authorized.for_target(path), wait=wait)
    except (FileNotFoundError, RemovalTreeChanged, NotADirectoryError):
        pass


@contextmanager
def temporary_build_folder(request: UniqueBuildFolder | BuildFolderSpec, *,
                           keep_on_exit: Callable[[], bool] | Literal["remove"] = "remove",
                           command_use: CommandFolderUse = ALLOCATE_FOLDER_ONLY) -> Generator[Path]:
    """Remove private work on exit unless the caller keeps it for the next sweep."""
    with ExitStack() as cleanup:
        allocation = _TemporaryFolderRequest(request, cleanup, keep_on_exit)
        if isinstance(command_use, AllocateCommandFolder):
            yield create_build_folder(allocation, command_use=command_use)
        else:
            yield create_build_folder(allocation)


def _claim_tool_folder(tool: str, parent: Path | None, allocate: Callable[[BuildFolderSpec], Path], *,
                       owner_pid: int = 0) -> Path:
    """Allocate <parent>/<tool>, or <tool>-2 and up while another run holds a name.

    A folder whose lock is free and whose lease names an ended process is a stopped run's leftover:
    it is removed and its name reused. Any other folder is passed over.
    """
    root = parent if parent is not None else inherited_temporary_parent()
    number = 1
    while True:
        spec = BuildFolderSpec(kind="tool", parent=root, purpose=tool, suffix=f"-{number}" if number > 1 else "",
                               suffix_length=0, owner_pid=owner_pid)
        try:
            return allocate(spec)
        except BuildFolderClaimHeld:
            raise
        except PublicationNameHeld as error:
            path = build_folder_path(spec)
            names = path_change_names((path, removal_stage_path(path)))
            if not any(_publication_name(name).key.contains(error.key) for name in names):
                raise
            number += 1
        except BlockingIOError:
            number += 1
        except FileExistsError:
            path = build_folder_path(spec)
            leftover = remove_build_folder(path, wait=False,
                                           prepare_locked=lambda lease: lease.owner_state() is LeaseOwnerState.ENDED)
            if not leftover:
                number += 1


class LeaseOwnerState(Enum):
    ENDED = "ended"
    ACTIVE = "active"
    UNKNOWN = "unknown"


def _lease_owner_state(path: Path, directory: int, *, allow_released: bool = False,
                       authorized: AuthorizedRemovalParent | None = None) -> LeaseOwnerState:
    """Check the recorded owner PID. Accept a release only when the caller permits it."""
    try:
        fields = _read_folder_lease(path, directory, authorized=authorized)
    except (OSError, ValueError):
        return LeaseOwnerState.UNKNOWN
    if allow_released and fields.get("released") is True:
        return LeaseOwnerState.ENDED
    pid = fields.get("pid")
    if type(pid) is not int or pid <= 0:
        return LeaseOwnerState.UNKNOWN
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return LeaseOwnerState.ENDED
    except PermissionError:
        return LeaseOwnerState.ACTIVE
    except (OSError, OverflowError):
        return LeaseOwnerState.UNKNOWN
    return LeaseOwnerState.ACTIVE


@contextmanager
def tool_folder(tool: str, parent: Path | None = None, *,
                command_use: CommandFolderUse = ALLOCATE_FOLDER_ONLY) -> Generator[Path]:
    """Give one tool run its own folder in the session folder, and remove it when the run ends.

    The parent is the caller's temporary parent unless the caller names one.
    """
    with ExitStack() as cleanup:
        yield _claim_tool_folder(tool, parent, lambda spec: cleanup.enter_context(
            temporary_build_folder(spec, command_use=command_use)))


def explicit_target_directory(command: Sequence[str]) -> str:
    """Read the target directory before Cargo's argument separator."""
    arguments = iter(command[1:])
    for word in arguments:
        if word == "--":
            break
        if word == "--target-dir":
            return next(arguments, "")
        if word.startswith("--target-dir="):
            return word.removeprefix("--target-dir=")
    return ""


class CommandPublicationRefused(ValueError):
    """The command cannot use its checkout or output."""


def check_command_output_links(path: Path, environment: Mapping[str, str], command: Sequence[str]) -> None:
    """Refuse symbolic links in explicit Cargo output paths."""
    outputs = (explicit_target_directory(command) or environment.get("CARGO_TARGET_DIR"),
               environment.get("CARGO_BUILD_BUILD_DIR"))
    for value in outputs:
        if value is None:
            continue
        output = path / value
        if output.is_symlink() or output.resolve() != Path(os.path.abspath(output)):
            raise CommandPublicationRefused(f"{output}: the Cargo output path uses a symbolic link")


@dataclass(frozen=True)
class AcquireCommandPublication:
    """Acquire the changed names before starting the command."""


ACQUIRE_COMMAND_PUBLICATION = AcquireCommandPublication()


def command_publication_hold(paths: Iterable[Path]) -> PublicationHold:
    """Return the active exclusive hold for the changed names."""
    hold = _publication_hold.get() or EmptyPublicationHold()
    if any(not hold.covers(_publication_name(name).key) for name in path_change_names(paths)):
        raise CommandPublicationRefused("the command publication hold does not cover every changed name")
    return hold


def command_publication_descriptors(paths: Iterable[Path], descriptors: Iterable[int],
                                    hold: PublicationHold) -> tuple[int, ...]:
    """Check the active hold before passing its descriptors to a child."""
    current = command_publication_hold(paths)
    if hold is not current and hold != EmptyPublicationHold():
        raise CommandPublicationRefused("the command publication hold is no longer active")
    if not hold.keys and current.keys:
        raise CommandPublicationRefused("the command must use the active publication hold")
    for descriptor in hold.descriptors:
        _ = os.fstat(descriptor)
    return tuple(dict.fromkeys((*descriptors, *hold.descriptors)))


def run_build_command(command: Sequence[str], *, path: Path, environment: Mapping[str, str],
                      pass_fds: Sequence[int],
                      publication: PublicationHold | AcquireCommandPublication = ACQUIRE_COMMAND_PUBLICATION) -> int:
    """Keep the caller until the command and its descendants stop."""
    from scripts.lib.descendants import adopt_descendants

    if not command:
        raise ValueError("run needs a command after --")
    paths = (path,)
    scope = (hold_publication_names(path_change_names(paths), extend=True)
             if isinstance(publication, AcquireCommandPublication) else nullcontext(publication))
    with scope as hold:
        descriptors = command_publication_descriptors(paths, pass_fds, hold)
        check_command_output_links(path, environment, command)
        if sys.platform == "darwin":
            child = subprocess.Popen(command, cwd=path, env=environment,
                                     pass_fds=descriptors, start_new_session=True)
        else:
            _ = adopt_descendants()
            child = subprocess.Popen(command, cwd=path, env=environment,
                                     pass_fds=descriptors, process_group=os.getpgrp())
        return _finish_build_command(child)


def _finish_build_command(child: subprocess.Popen[bytes]) -> int:
    """Wait until the command process group has stopped."""
    from scripts.lib.process_group import send_process_group

    pid = os.getpid()
    try:
        status = child.wait()
    finally:
        try:
            child.kill()
        except ProcessLookupError:
            pass
        _ = child.wait()
        if sys.platform == "darwin":
            # A descendant outside the group still holds the folder if it inherits the lock descriptor.
            try:
                send_process_group(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            while True:
                try:
                    send_process_group(child.pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
        else:
            while True:
                children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
                for descendant in children:
                    try:
                        os.kill(int(descendant), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                try:
                    _ = os.waitpid(-1, 0)
                except ChildProcessError:
                    break
    return status if status >= 0 else 128 - status


def run_build(owner: str, name: str, command: Sequence[str], *, showrunner: str = "", unit: str = "",
              work: str = "") -> int:
    """Keep the folder until the command and its descendants stop."""
    import json

    from scripts.lib.removal_guard import OWNER_MARKER

    settings = _settings()
    root = Path(os.path.expandvars(settings.text("roots.temporary").replace("${TMPDIR}", str(inherited_temporary_parent())))).expanduser().resolve()
    spec = BuildFolderSpec(kind="temporary", parent=root, repository=repository_key(Path.cwd()),
                           owner=owner, purpose=name, suffix_length=settings.whole("names.suffix_length"),
                           showrunner=showrunner, unit=unit, work=work)

    environment = dict(os.environ)
    with temporary_build_folder(spec, command_use=AllocateCommandFolder()) as path:
        pid = os.getpid()
        start_time = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        information = path.stat()
        marker = {"owner": owner, "pid": pid, "start_time": start_time, "boot_id": boot_identity(),
                  "copy_path": str(path.resolve()), "copy_device": information.st_dev, "copy_inode": information.st_ino}
        _ = (path / OWNER_MARKER).write_text(json.dumps(marker) + "\n")
        descriptor = build_folder_lock_fd(path)
        return run_build_command(command, path=path,
                                 environment={**environment, "BUILD_FOLDER": str(path),
                                              "BUILD_FOLDER_LOCK_FD": str(descriptor)},
                                 pass_fds=(descriptor,),
                                 publication=command_publication_hold((path,)))


def create_verify_pin(parent_path: Path, owner: int, repository: Path, commit: str) -> tuple[str, str] | None:
    """Create and fill the script copy under a checked hold."""
    path = parent_path / f"verify-scripts.{_new_suffix(8, _settings())}"
    with authorized_removal_parent(path, root=parent_path) as parent, hold_removal_names(path, parent):
        os.mkdir(path.name, mode=0o700, dir_fd=parent.directory)
        info = parent.check_entry(path.name)
        try:
            with parent.open_child(path.name, info) as pin:
                with subprocess.Popen(["git", "-C", str(repository), "archive", commit, "scripts"],
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as archive:
                    assert archive.stdout is not None
                    with archive.stdout:
                        # Use local timestamps so future commit dates do not trigger a helper reload.
                        with child_publication_descriptors((path,), (pin.directory,)) as descriptors:
                            extract = subprocess.run(["tar", "-mxf", "-", "-C", f"/proc/self/fd/{pin.directory}"],
                                                     stdin=archive.stdout, stderr=subprocess.DEVNULL,
                                                     pass_fds=descriptors, check=False)
                    if archive.wait() or extract.returncode:
                        raise OSError("cannot copy the Verify scripts")
                for name in ("scripts/direct/verify.sh", "scripts/lib/py"):
                    if not os.access(name, os.X_OK, dir_fd=pin.directory):
                        raise OSError(f"{name}: the Verify script is not executable")
                for name, contents in (
                    (".verify-owner", f"{owner}\n".encode()), (".sweep-lock", b""),
                    (".verify-source", os.fsencode(repository) + b"\0" + os.fsencode(commit) + b"\0"),
                ):
                    mark = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                   0o600, dir_fd=pin.directory)
                    with os.fdopen(mark, "wb") as output:
                        _ = output.write(contents)
                parent.check_current(path)
                pin.check_linked_parent(parent)
                return path.name, f"{info.st_dev}:{info.st_ino}"
        except (OSError, ValueError):
            with suppress(OSError, ValueError):
                CheckedRemovalTree(path, parent, info).remove(repair_access=True)
            return None


def _verify_pin_info(parent: AuthorizedRemovalParent, path: Path, identity: tuple[int, int]) -> os.stat_result:
    info = parent.check_entry(path.name)
    if (info.st_dev, info.st_ino) != identity or info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode):
        raise RemovalTreeChanged(f"{path}: the Verify pin changed")
    return info


def _move_verify_owner(parent: AuthorizedRemovalParent, pin: AuthorizedRemovalParent, marker_name: str,
                       owner: int | None = None) -> None:
    owner_fd = os.open(".verify-owner", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=pin.directory)
    with os.fdopen(owner_fd, "rb") as marker:
        info = os.fstat(owner_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise RemovalTreeChanged(f"{pin.path}: invalid Verify pin owner mark")
        recorded = marker.read(32)
        if re.fullmatch(rb"[1-9][0-9]*\n", recorded) is None or (
                owner is not None and recorded != f"{owner}\n".encode()):
            raise RemovalTreeChanged(f"{pin.path}: the Verify pin owner changed")
        if not os.path.samestat(info, pin.check_entry(".verify-owner")):
            raise RemovalTreeChanged(f"{pin.path}: the Verify pin owner mark changed")
        parent.check_current(pin.path)
        pin.check_linked_parent(parent)
        _rename_without_replacing(pin.directory, ".verify-owner", marker_name)


def detach_verify_pin(path: Path, identity: tuple[int, int]) -> None:
    """Give the checked script copy to the detached supervisor."""
    if not path.is_absolute() or not path.name.startswith("verify-scripts."):
        raise ValueError(f"{path}: invalid Verify pin name")
    with (authorized_removal_parent(path, root=path.parent) as parent,
          hold_removal_names(path, parent, wait=True),
          parent.open_child(path.name, _verify_pin_info(parent, path, identity)) as pin):
        _move_verify_owner(parent, pin, ".detached")


def remove_verify_pin(path: Path, owner: int, identity: tuple[int, int], *,
                      phase: Literal["attached", "setup", "sweep", "detached"] = "attached") -> None:
    """Remove the script copy through its checked parent and sweep lock."""
    if not path.is_absolute() or not path.name.startswith("verify-scripts."):
        raise ValueError(f"{path}: invalid Verify pin name")
    with (authorized_removal_parent(path, root=path.parent) as parent,
          hold_removal_names(path, parent, wait=phase == "sweep")):
        if not parent.contains(path.name):
            return
        info = _verify_pin_info(parent, path, identity)
        with parent.open_child(path.name, info) as pin:
            if phase == "attached":
                try:
                    _move_verify_owner(parent, pin, ".removing", owner)
                except FileNotFoundError:
                    # The detached supervisor took the owner mark.
                    return
            elif phase == "setup":
                if pin.contains(".detached") or pin.contains(".removing"):
                    return
            else:
                marker_name = ".detached" if phase == "detached" else ".removing"
                if not pin.contains(marker_name) or not stat.S_ISREG(pin.check_entry(marker_name).st_mode):
                    return

            def open_lock(name: str, flags: int) -> int:
                return os.open(name, flags | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                               dir_fd=pin.directory)

            with open(".sweep-lock", "rb", opener=open_lock) as lock_file:
                lock = lock_file.fileno()
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    raise RemovalTreeChanged(f"{path}: invalid Verify sweep lock")
                if phase == "attached":
                    # The command locks the same open file description.
                    status = subprocess.run(["flock", "-x", "-n", "-E", "75", "-F", str(lock)],
                                            pass_fds=(lock,), check=False).returncode
                    if status == 75:
                        return
                    if status != 0:
                        raise OSError(f"{path}: cannot lock the Verify pin")
                else:
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                pin.check_linked_parent(parent)
                if not os.path.samestat(os.fstat(lock), pin.check_entry(".sweep-lock")):
                    raise RemovalTreeChanged(f"{path}: the Verify sweep lock changed")
                CheckedRemovalTree(path, parent, info).remove(repair_access=True)


def main(argv: Sequence[str]) -> int:
    # verify_helper.py runs main in its long-lived process. A lock kept past the call loses its
    # owner when the helper reloads this module, and a later remove cannot take that lock.
    # Thus each call releases the locks it took, as a process that exits does.
    held = set(_locks.items())
    try:
        return _command(argv)
    finally:
        for descriptor, path in list(_locks.items()):
            if (descriptor, path) not in held:
                _release_build_folder(path, descriptor=descriptor)


def _command(argv: Sequence[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    unique = commands.add_parser("unique")
    prefix = unique.add_mutually_exclusive_group(required=True)
    _ = prefix.add_argument("--prefix")
    _ = prefix.add_argument("--kind", choices=tuple(FOLDER_PREFIXES))
    _ = unique.add_argument("--owner", default="")
    unique_parent = unique.add_mutually_exclusive_group()
    _ = unique_parent.add_argument("--parent", type=Path)
    _ = unique_parent.add_argument("--system-temp", action="store_true")
    stable = commands.add_parser("stable")
    stable_destination = stable.add_mutually_exclusive_group()
    _ = stable_destination.add_argument("--path", type=Path)
    _ = stable_destination.add_argument("--run-temp", type=Path)
    _ = stable.add_argument("--name", default="")
    stable_parent = stable.add_mutually_exclusive_group()
    _ = stable_parent.add_argument("--parent", type=Path)
    _ = stable_parent.add_argument("--unit-root", action="store_true")
    editable = commands.add_parser("editable-repository")
    _ = editable.add_argument("--path", type=Path, required=True)
    source = editable.add_mutually_exclusive_group(required=True)
    _ = source.add_argument("--source", type=Path)
    _ = source.add_argument("--url")
    branch = editable.add_mutually_exclusive_group()
    _ = branch.add_argument("--new-branch")
    _ = branch.add_argument("--existing-branch")
    _ = editable.add_argument("--start-point")
    _ = editable.add_argument("--ref")
    _ = editable.add_argument("--depth", type=int)
    tool = commands.add_parser("tool")
    _ = tool.add_argument("--tool", required=True)
    _ = tool.add_argument("--parent", type=Path)
    _ = tool.add_argument("--owner-pid", type=int, required=True)
    remove = commands.add_parser("remove")
    _ = remove.add_argument("path", type=Path)
    _ = remove.add_argument("--root", type=Path)
    create_pin = commands.add_parser("create-verify-pin")
    _ = create_pin.add_argument("parent", type=Path)
    _ = create_pin.add_argument("owner", type=int)
    _ = create_pin.add_argument("repository", type=Path)
    _ = create_pin.add_argument("commit")
    pin = commands.add_parser("remove-verify-pin")
    _ = pin.add_argument("path", type=Path)
    _ = pin.add_argument("owner", type=int)
    _ = pin.add_argument("identity")
    _ = pin.add_argument("--phase", choices=("attached", "setup", "sweep"), default="attached")
    run_temp = commands.add_parser("run-temp-path")
    _ = run_temp.add_argument("run", type=Path)
    per_unit = commands.add_parser("require-per-unit")
    _ = per_unit.add_argument("machine")
    run = commands.add_parser("run")
    _ = run.add_argument("--owner", default="")
    _ = run.add_argument("--showrunner", default="")
    _ = run.add_argument("--unit", default="")
    _ = run.add_argument("--work", default="")
    _ = run.add_argument("--name", required=True)
    _ = run.add_argument("argv", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    request: BuildFolderRequest
    command = cast(str, args.command)
    try:
        if command == "create-verify-pin":
            created = create_verify_pin(cast(Path, args.parent), cast(int, args.owner),
                                        cast(Path, args.repository), cast(str, args.commit))
            if created is None:
                return 3
            print(*created)
            return 0
        if command == "remove-verify-pin":
            device, inode = cast(str, args.identity).split(":")
            remove_verify_pin(cast(Path, args.path), cast(int, args.owner), (int(device), int(inode)),
                              phase=cast(Literal["attached", "setup", "sweep"], args.phase))
            return 0
        if command == "require-per-unit":
            machine = cast(str, args.machine)
            if not isinstance(build_folder_form(machine), PerUnitBuildFolders):
                raise InvalidFolderForm(f"forms.build.{machine}: the build folder form must be per-unit")
            return 0
        if command == "editable-repository":
            path = cast(Path, args.path)
            source_path = cast(Path | None, args.source)
            new_branch = cast(str | None, args.new_branch)
            existing_branch = cast(str | None, args.existing_branch)
            start = cast(str | None, args.start_point)
            ref = cast(str | None, args.ref)
            depth = cast(int | None, args.depth)
            if source_path is not None:
                if ref is not None or depth is not None:
                    raise ValueError("a linked worktree does not use --ref or --depth")
                selection: NewWorktreeBranch | ExistingWorktreeBranch
                if new_branch is not None and start is not None:
                    selection = NewWorktreeBranch(new_branch, start)
                elif existing_branch is not None and start is None:
                    selection = ExistingWorktreeBranch(existing_branch)
                else:
                    raise ValueError("a linked worktree needs --new-branch and --start-point, or --existing-branch")
                request = LinkedEditableRepository(path, source_path, selection)
            else:
                if new_branch is not None or existing_branch is not None or start is not None:
                    raise ValueError("a remote clone does not use worktree branch flags")
                if ref is None or depth is None:
                    raise ValueError("a remote clone needs --ref and --depth")
                request = RemoteEditableRepository(path, cast(str, args.url), ref, depth)
            print(create_build_folder(request))
            return 0
        if command == "run":
            arguments = cast(list[str], args.argv)
            owner = cast(str, args.owner) or cast(str, args.unit)
            if not owner:
                raise ValueError("run needs --owner or --unit")
            return run_build(owner, cast(str, args.name), arguments[1:] if arguments[:1] == ["--"] else arguments,
                             showrunner=cast(str, args.showrunner), unit=cast(str, args.unit), work=cast(str, args.work))
        if command == "tool":
            print(_claim_tool_folder(cast(str, args.tool), cast(Path | None, args.parent), create_build_folder,
                                     owner_pid=cast(int, args.owner_pid)))
            return 0
        if command == "remove":
            path = cast(Path, args.path)
            root = cast(Path | None, args.root)
            _release_build_folder(path)
            if root is None:
                removal = _remove_build_folder(path)
            else:
                with authorized_removal_parent(path, root=root) as authorized:
                    removal = _remove_build_folder(path, parent=authorized)
            if removal is not FolderRemovalResult.REMOVED:
                print(f"build folders: {path}: {removal.value}", file=sys.stderr)
                return 1
            return 0
        if command == "run-temp-path":
            from scripts.lib import unit_runs

            print(unit_runs.run_temp_path(cast(Path, args.run)))
            return 0
        if command == "stable":
            path = cast(Path | None, args.path)
            run = cast(Path | None, args.run_temp)
            if run is not None:
                from scripts.lib import unit_runs

                path = unit_runs.run_temp_path(run)
            if path is not None:
                request = StableOwnerFolder(path.name, ExplicitBuildParent(path.parent))
            else:
                parent: BuildFolderParent = UnitRunParent() if cast(bool, args.unit_root) else ExplicitBuildParent(cast(Path, args.parent))
                if not cast(bool, args.unit_root) and cast(Path | None, args.parent) is None:
                    raise ValueError("a stable folder needs --path, --run-temp, or a parent and name")
                request = StableOwnerFolder(cast(str, args.name), parent)
        else:
            unique_choice: BuildFolderParent = InheritedTemporaryParent()
            explicit_parent = cast(Path | None, args.parent)
            if cast(bool, args.system_temp):
                unique_choice = SystemTemporaryParent()
            elif explicit_parent is not None:
                unique_choice = ExplicitBuildParent(explicit_parent)
            kind = cast(str | None, args.kind)
            name = FOLDER_PREFIXES[kind].format(owner=cast(str, args.owner)) if kind else cast(str, args.prefix)
            request = UniqueBuildFolder(name, unique_choice)
        print(create_build_folder(request))
    except (OSError, ValueError) as error:
        print(f"build folders: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
