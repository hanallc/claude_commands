"""Check and remove finished build output."""
from __future__ import annotations

from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
import errno
from functools import cache, lru_cache, partial
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Literal, TypeGuard, cast, overload, override

from scripts.agents import staff_folders
from scripts.buildlog.filesystem import folder_file_blocks as folder_file_blocks
from scripts.buildlog.repository import LINT_COPY_FOLDER_STEM
from scripts.lib import (
    build_copies, build_folder_lock, build_folders, checkout_safety, conf, copy_record, git_files, machines, removal_guard,
)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.cargo_output import (
    CARGO_PROFILES, CARGO_TARGET_DIRS, CARGO_TARGET_FILES, CARGO_TARGET_TRIPLE, FINGERPRINT_DIR as FINGERPRINT_DIR,
    NEXTEST_HANG_WRAPPER, RUSTC_INFO as RUSTC_INFO, build_trees,
    find_build_trees as find_build_trees, is_cargo_target as is_cargo_target,
)
from scripts.lib.cargo_target_config import (
    NoCargoManifest, cargo_build_folder, cargo_folder_settings, cargo_home_folder, cargo_workspace_manifest,
)
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.display_text import display_field
from scripts.lib.output_sweep_request import (
    ALL_SWEEP_FOLDERS as ALL_SWEEP_FOLDERS,
    AllSweepFolders as AllSweepFolders,
    MergedWorktreeSweep as MergedWorktreeSweep,
    RepositorySweep as RepositorySweep,
    SweepScope as SweepScope,
    submit_unused_folder_sweep as submit_unused_folder_sweep,
)
from scripts.lib.process_start import ProcessStart, proc_table_start
from scripts.lib.sizes import gib
from scripts.lib.target_units import LOCK_NAMES as LOCK_NAMES
from scripts.mac_test.mirror_root import MacMirrorRoot
from scripts.worktree import worktree_records

if TYPE_CHECKING:
    from scripts.build_queue import admission_records
    from scripts.lib.removal_approval import SweepCause
    from scripts.lint import tmp_sweep


FINISHED_REASON = "finished build folder"
RETIRED_BUILD_REASON = "the build folder belongs to a retired unit"
# The worktree still exists, and no build used its output for folders.unused_days (List 6356).
IDLE_WORKTREE_OUTPUT_REASON = "unused output of an open worktree"
# The same two rules for an output that holds test repositories of cargo-berth (removal_guard.TEST_REPOSITORIES).
FINISHED_BERTH_REASON = "finished build folder with test repositories of cargo-berth"
IDLE_BERTH_REASON = "unused output of an open worktree, with test repositories of cargo-berth"
FINISHED_REASONS = (FINISHED_REASON, FINISHED_BERTH_REASON)
BERTH_REASONS = {FINISHED_REASON: FINISHED_BERTH_REASON, IDLE_WORKTREE_OUTPUT_REASON: IDLE_BERTH_REASON}
LINT_COPY_REASON = "the folder holds a lint copy"
UNKNOWN_NAMES_REASON = "no build tool makes these names"
# The hang recorder of the Hana repository makes this folder.
HANG_RECORDS_NAME = "hang-records"
TEST_RUN_NAME = re.compile(rf"r{build_folders.MKDTEMP_SUFFIX_PATTERN}(?:\.lock|\.lease\.json)?")
# The first bytes of an ELF, Mach-O, Windows or WebAssembly program, of an archive and of Rust metadata.
COMPILED_FILE_STARTS = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"MZ", b"\0asm", b"!<arch>\n", b"rust\0")
NO_RETIRED_NAMES: frozenset[str] = frozenset()
PROC_DIR = "/proc"
DELETED_SUFFIX = " (deleted)"
NEXTEST_ARG = "nextest"
BUILDING_PROGRAMS = frozenset(("cargo", "rustc", "rustdoc", "clippy-driver", "cargo-mend", "mend"))
MAC_BUILD_PS = ("ps", "-axww", "-o", "pid=,ppid=,args=")
MAC_BUILD_PS_TIMEOUT = 10
MAC_TARGET_ARGUMENT = re.compile(r"(?:^|\s)--target-dir(?:=|\s+)(\S+)")
DOC_DIR = "doc"
DOC_LOCK_NAME = ".lock"
HASHED_DIRS = (".fingerprint", "build", "deps", "examples")
INCREMENTAL_DIR = "incremental"
DAY_SECONDS = 86_400


class SweepFailureKind(Enum):
    GUARD_REFUSAL = "the removal guard refused the folder"
    INCOMPLETE_REMOVAL = "removal did not complete"
    ROOT_KEPT = "the sweep kept the whole build root"


@dataclass(frozen=True)
class SweepFailure:
    kind: SweepFailureKind
    detail: str = ""


def ignore_sweep_failure(_path: Path, _failure: SweepFailure) -> None:
    """Discard failure data when the caller makes no sweep notices."""


def ignore_sweep_path(_path: Path) -> None:
    """Discard path data when the caller makes no sweep notices."""


@dataclass(frozen=True)
class UnobservedHolderStart:
    """The target record does not contain a process start identity."""


@dataclass(frozen=True)
class TargetUse:
    """A live process using a target directory, and how."""

    pid: int
    how: str
    start: ProcessStart | UnobservedHolderStart = field(default=UnobservedHolderStart(), compare=False)


@dataclass(frozen=True)
class TargetOwner:
    target: str


@dataclass(frozen=True)
class OutsideTargets:
    """No scanned target owns this path."""


class TargetOwnerIndex(Sequence[str]):
    """One pass's resolved targets and memo of the deepest owner of each path."""

    def __init__(self, targets: Sequence[str], *, identify_holders: bool = False) -> None:
        self.targets: tuple[str, ...] = tuple(targets)
        self.checked_targets: tuple[str, ...] = self.targets
        self.rechecking: bool = False
        self.identify_holders: bool = identify_holders
        self.by_path: dict[str, TargetOwner] = {
            os.path.realpath(target): TargetOwner(target) for target in targets
        }
        self.prefixes: tuple[str, ...] = tuple(path.rstrip(os.sep) + os.sep for path in self.by_path)
        self.path_owners: dict[str, TargetOwner | OutsideTargets] = dict(self.by_path)
        self.source_owners: dict[str, TargetOwner | OutsideTargets] = {}

    @overload
    def __getitem__(self, index: int) -> str: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[str, ...]: ...

    @override
    def __getitem__(self, index: int | slice) -> str | tuple[str, ...]:
        return self.targets[index]

    @override
    def __len__(self) -> int:
        return len(self.targets)

    def owner(self, path: str) -> TargetOwner | OutsideTargets:
        """Resolve a path from a build tree or another source once per pass."""
        owner = self.source_owners.get(path)
        if owner is None:
            owner = self.process_owner(os.path.realpath(path))
            self.source_owners[path] = owner
        return owner

    def process_owner(self, path: str) -> TargetOwner | OutsideTargets:
        """Use a kernel-resolved /proc path directly; look up each distinct path once."""
        owner = self.path_owners.get(path)
        if owner is not None:
            return owner
        if not path.startswith(self.prefixes):
            owner = OutsideTargets()
            self.path_owners[path] = owner
            return owner
        parent = path
        while True:
            owner = self.by_path.get(parent)
            if owner is not None:
                self.path_owners[path] = owner
                return owner
            parent = os.path.dirname(parent)


def mapped_files(maps: bytes) -> Iterator[str]:
    """Read each named file from a process's maps once, including paths with spaces."""
    for line in maps.splitlines():
        fields = line.split(None, 5)
        if len(fields) == 6 and fields[5].startswith(b"/"):
            yield fields[5].decode(errors="replace")


class BuildRunner(Enum):
    VERIFY = "verify.sh"
    NEXTEST = "cargo-nextest"
    OTHER = ""


def build_runner(argv: Sequence[str]) -> BuildRunner:
    if not argv:
        return BuildRunner.OTHER
    command = os.path.basename(argv[0])
    if command == BuildRunner.VERIFY.value:
        return BuildRunner.VERIFY
    if command in ("bash", "sh", "zsh", "dash") and os.path.basename(
            next((arg for arg in argv[1:] if not arg.startswith("-")), "")) == BuildRunner.VERIFY.value:
        return BuildRunner.VERIFY
    if command == BuildRunner.NEXTEST.value or NEXTEST_ARG in argv[1:2]:
        return BuildRunner.NEXTEST
    return BuildRunner.OTHER


def process_uses(targets: Sequence[str], proc: str = PROC_DIR, *,
                 read_start: Callable[[int, Path], ProcessStart] = proc_table_start) -> dict[str, TargetUse]:
    """Find one live process that uses each target, with one scan of /proc.

    A process uses a target when its executable, working directory, or a mapped file lies under it.
    A cargo-nextest or verify.sh process also uses the targets of its workspace.
    This keeps targets busy between test binaries and while verify.sh waits in the build queue.
    Without /proc, as on the Mac, the scan finds no use.

    Ignore executable and mapped paths that end with "(deleted)".
    Their blocks remain until the process exits, and the sweep cannot remove or damage those files.
    A process with only deleted files under a target does not keep it busy if its working directory is outside.
    """
    owners = targets if isinstance(targets, TargetOwnerIndex) else TargetOwnerIndex(targets)
    found: dict[str, TargetUse] = {}
    checked = owners.checked_targets
    restricted = owners.rechecking
    prefixes = tuple(path.rstrip(os.sep) + os.sep for path, owner in owners.by_path.items()
                     if owner.target in checked) if restricted else ()
    exact_roots = tuple(prefix[:-1] for prefix in prefixes)
    encoded_prefixes = tuple(os.fsencode(prefix) for prefix in prefixes)
    proc_root = Path(proc)

    try:
        names = [name for name in os.listdir(proc) if name.isdigit()]
    except OSError:
        return found

    for name in names:
        if len(found) == len(checked):
            break
        pid = int(name)
        start = read_start(pid, proc_root) if owners.identify_holders else UnobservedHolderStart()
        base = os.path.join(proc, name)
        try:
            exe = os.readlink(os.path.join(base, "exe"))
            cwd = os.readlink(os.path.join(base, "cwd"))
            with open(os.path.join(base, "maps"), "rb") as handle:
                maps = handle.read()
            with open(os.path.join(base, "cmdline"), "rb") as handle:
                argv = [arg.decode(errors="replace") for arg in handle.read().split(b"\0") if arg]
        except OSError:
            continue
        for path, how in ((exe, "runs"), (cwd, "works in")):
            if path.endswith(DELETED_SUFFIX) and how == "runs":
                continue
            if restricted and path not in exact_roots and not path.startswith(prefixes):
                continue
            owner = owners.process_owner(path)
            if isinstance(owner, TargetOwner) and owner.target in checked:
                _ = found.setdefault(owner.target, TargetUse(pid, f"{how} {path}", start))
        matching_maps = not restricted or any(prefix in maps for prefix in encoded_prefixes)
        for path in mapped_files(maps) if matching_maps else ():
            if path.endswith(DELETED_SUFFIX):
                continue
            owner = owners.process_owner(path)
            if isinstance(owner, TargetOwner) and owner.target in checked:
                _ = found.setdefault(owner.target, TargetUse(pid, f"maps {path}", start))
        runner = build_runner(argv)
        if runner is not BuildRunner.OTHER:
            for target in workspace_targets(
                    argv, cwd, os.path.join(base, "environ"), owners, verify_runner=runner is BuildRunner.VERIFY):
                if target in checked:
                    _ = found.setdefault(target, TargetUse(pid, f"runs {runner.value} in {cwd}", start))
    return {target: found[target] for target in owners if target in found}


def workspace_targets(argv: list[str], cwd: str, environ: str, targets: Sequence[str], *,
                      verify_runner: bool, numbered_copies: bool = False) -> list[str]:
    """Resolve Cargo's artifact and intermediate folders through one busy check."""
    try:
        with open(environ, "rb") as handle:
            entries = handle.read().decode(errors="replace").split("\0")
    except OSError:
        entries = []
    environment = dict(entry.split("=", 1) for entry in entries if "=" in entry)
    settings = cargo_folder_settings(argv, cwd, environment)
    cargo_home = cargo_home_folder(cwd, environment)
    try:
        chosen = {cargo_build_folder(setting, argv, cwd, cargo_home) if key == "build-dir"
                  else os.path.realpath(setting.base / setting.value) for key, setting in settings.items()}
    except NoCargoManifest:
        return [] if verify_runner else list(targets)
    except (OSError, ValueError):
        return list(targets)
    if numbered_copies and "target-dir" not in settings:
        try:
            manifest = cargo_workspace_manifest(argv, cwd, cargo_home)
            chosen.add(str((manifest.parent / "target").resolve()))
        except NoCargoManifest:
            pass
        except (OSError, ValueError, RuntimeError):
            return list(targets)
    owners = targets if isinstance(targets, TargetOwnerIndex) else TargetOwnerIndex(targets)
    chosen_owners = {owner.target for path in chosen
                     if isinstance(owner := owners.process_owner(path), TargetOwner)}
    return [owner.target for path, owner in owners.by_path.items() if owner.target in chosen_owners
            or (not numbered_copies and "target-dir" not in settings
                and (cwd + os.sep).startswith(os.path.dirname(path) + os.sep))]


@dataclass(frozen=True)
class BuildProcessScanUnavailable:
    reason: str


@dataclass(frozen=True)
class NoBuildProcessUse:
    """No process names this target."""


@dataclass(frozen=True)
class MacProcess:
    parent_pid: int
    arguments: str


MacProcessTable = Mapping[int, MacProcess]


def mac_build_process_use(path: Path) -> TargetUse | BuildProcessScanUnavailable | NoBuildProcessUse:
    """Find the folder path in the Mac process list."""
    return mac_process_table_use(read_mac_process_table(), path)


def read_mac_process_table() -> MacProcessTable | BuildProcessScanUnavailable:
    """Read the Mac process list once."""
    try:
        result = subprocess.run(MAC_BUILD_PS, capture_output=True, text=True, check=True,
                                timeout=MAC_BUILD_PS_TIMEOUT)
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        return BuildProcessScanUnavailable(f"cannot read the Mac process list: {removal_guard.single_line(error)}")
    processes: dict[int, MacProcess] = {}
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) != 3 or any(not re.fullmatch(r"[0-9]{1,10}", value) for value in fields[:2]):
            return BuildProcessScanUnavailable("invalid Mac process list from ps")
        pid = int(fields[0])
        if pid in processes:
            return BuildProcessScanUnavailable("duplicate PID in the Mac process list from ps")
        processes[pid] = MacProcess(int(fields[1]), fields[2])
    if not processes:
        return BuildProcessScanUnavailable("empty Mac process list from ps")
    return processes


def mac_process_table_use(processes: MacProcessTable | BuildProcessScanUnavailable,
                          path: Path) -> TargetUse | BuildProcessScanUnavailable | NoBuildProcessUse:
    """Find the folder path in one read of the Mac process list."""
    if isinstance(processes, BuildProcessScanUnavailable):
        return processes
    caller = os.getpid()
    excluded = {caller}
    caller_row = processes.get(caller)
    parent = caller_row.parent_pid if caller_row is not None else os.getppid()
    while parent and parent not in excluded:
        excluded.add(parent)
        ancestor = processes.get(parent)
        if ancestor is None:
            break
        parent = ancestor.parent_pid

    # ps can print paths with spaces without quotes.
    folder = str(path).casefold()
    target = re.compile(re.escape(folder) + r"(?=$|[/ ])")
    for pid, process in processes.items():
        if pid in excluded:
            continue
        if target.search(process.arguments.casefold()):
            return TargetUse(pid, "names this folder in its arguments")
        for token in process.arguments.split():
            argument = token.partition("=")[2] if token.startswith("--") else token
            argument = argument.strip("\"'")
            if not os.path.isabs(argument):
                continue
            normalized = os.path.normpath(argument).casefold()
            if normalized == folder or normalized.startswith(folder + "/"):
                return TargetUse(pid, "names this folder in its arguments")
            if os.path.exists(argument):
                resolved = os.path.realpath(argument).casefold()
                if resolved == folder or resolved.startswith(folder + "/"):
                    return TargetUse(pid, "names this folder in its arguments")
        # ps does not report the working folder for a relative target.
        for argument in MAC_TARGET_ARGUMENT.finditer(process.arguments):
            named = argument[1].lstrip("\"'")
            if named and not named.startswith("/"):
                return BuildProcessScanUnavailable(f"Mac process {pid} names a relative target with an unknown working folder")
    return NoBuildProcessUse()


@dataclass(frozen=True)
class TargetLocksAcquired:
    held: list[int]


@dataclass(frozen=True)
class TargetLockBusy:
    path: str


def target_lock_paths(trees: list[str]) -> list[str]:
    """Cargo's locks and the style lock held between Cargo commands."""
    from scripts.lib import scratch

    paths = [os.path.join(tree, name) for tree in trees for name in LOCK_NAMES]
    style_targets = {parent for tree in trees for parent in (Path(tree), *Path(tree).parents)
                     if parent.name == scratch.STYLE_TARGET_NAME}
    paths.extend(str(target / scratch.STYLE_LOCK_NAME) for target in sorted(style_targets))
    return paths


def lock_trees(trees: list[str]) -> TargetLocksAcquired | TargetLockBusy:
    """Take every regular build folder lock without waiting."""
    held: list[int] = []
    with ExitStack() as acquired:
        for path in target_lock_paths(trees):
            try:
                if not stat.S_ISREG(os.lstat(path).st_mode):
                    return TargetLockBusy(path)
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            except OSError:
                return TargetLockBusy(path)
            _ = acquired.callback(os.close, fd)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return TargetLockBusy(path)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return TargetLockBusy(path)
            held.append(fd)
        _ = acquired.pop_all()
    return TargetLocksAcquired(held)


def hold_idle_target(target: Path, held: ExitStack) -> frozenset[int] | str:
    """Hold the Cargo locks in the target folder or report a busy lock."""
    # Skip output folders and stop at each Cargo build folder.
    skipped = {*HASHED_DIRS, INCREMENTAL_DIR, DOC_DIR}
    trees: list[str] = []
    for folder, children, files in os.walk(target):
        if any(name in files for name in LOCK_NAMES):
            trees.append(folder)
            children.clear()
        else:
            children[:] = [child for child in children if child not in skipped]
    locks = lock_trees(sorted(trees))
    if isinstance(locks, TargetLockBusy):
        return f"kept: {locks.path} held"
    _ = held.callback(release, locks.held)
    return frozenset(locks.held)


def release(held: list[int]) -> None:
    for fd in held:
        os.close(fd)


def try_lock(path: str, *, create: bool = True) -> int | None:
    """An exclusive lock on path, created if missing, without waiting; None when
    another process holds it."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def finite_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def target_deletes_path() -> Path:
    from scripts.lint import tmp_sweep

    return tmp_sweep.state_dir() / tmp_sweep.TARGET_DELETES_NAME


def read_target_deletes(path: Path, now: float) -> dict[str, float]:
    try:
        raw = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {root: float(at) for root, at in cast(dict[str, object], raw).items()
            if finite_number(at) and now - DAY_SECONDS <= at <= now}


def record_deleted_targets(roots: Collection[str]) -> None:
    if not roots:
        return
    path = target_deletes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time()
        deleted = read_target_deletes(path, now)
        deleted.update(dict.fromkeys(roots, now))
        write_text_atomic(path, json.dumps(deleted) + "\n")


@dataclass(frozen=True)
class BuildHoldTarget:
    """A target reserved for a named build hold holder, including between steps."""

    holder: str


def hold_trees(root: str, depth: int, settings: conf.ConfigRead) -> list[str]:
    return find_build_trees(root, depth, lint_settings=settings, check_cancelled=lambda: None)


def build_hold_targets(targets: Sequence[str], known_trees: dict[str, list[str]], *,
    lint_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    proc: str = PROC_DIR,
    mapped_workspaces: Callable[[Path], tuple[Path, ...]] = lambda _: (),
    read_trees: Callable[[str, int, conf.ConfigRead], list[str]] = hold_trees,
) -> dict[str, BuildHoldTarget]:
    """Protect session workspaces and recently written build trees without reading build output."""
    from scripts.build_hold import build_hold
    from scripts.herdr import herdr
    from scripts.lib import models_registry, scratch
    from scripts.message import sessions
    from scripts.production import staff

    if isinstance(lint_settings, UseConfiguredValue):
        lint_settings = conf.read("lint")
    state = build_hold.read_holders(build_hold.holder_directory())
    if isinstance(state, build_hold.NoHolders):
        return {}
    records = sessions.live_sessions()
    membership = staff.initial_snapshot()
    own_deletes = read_target_deletes(target_deletes_path(), time.time())
    protected: dict[str, BuildHoldTarget] = {}
    lookback = lint_settings.number("sweep_holder_lookback_seconds")
    delete_grace = lint_settings.number("sweep_delete_stamp_grace_seconds")
    tree_depth = lint_settings.whole("sweep_max_tree_depth")
    for holder in state.holders:
        folders: list[Path] = []
        member = membership.by_id(staff.StaffId(holder.key))
        session = member.current_session if member is not None else holder.key
        pids = [record["pid"] for record in records if record["sessionId"] == session]
        if member is not None and models_registry.conversation_family(member) == "codex":
            observed = herdr.read_conversation(session, "codex")
            if isinstance(observed, herdr.UnknownConversation):
                # The working folder is not known, so each target can be in it.
                print(f"lint sweep: {holder.name} holds {machines.this_machine()} builds; {observed.reason}")
                return protected | {root: BuildHoldTarget(holder.name) for root in targets if root not in protected}
            if isinstance(observed, herdr.LiveConversation):
                pids.extend(observed.pids)
        for pid in pids:
            try:
                folder = Path(os.readlink(Path(proc) / str(pid) / "cwd")).resolve(strict=True)
            except OSError:
                continue
            if folder.is_dir():
                folders.append(folder)
        if not folders:
            print(f"lint sweep: {holder.name} holds {machines.this_machine()} builds; its working folder was not found")
        # Allow the configured interval for clock and filesystem differences.
        changed_since = holder.since.timestamp() - lookback
        for root in targets:
            if root in protected:
                continue
            mapped_hold = any(
                folder.is_relative_to(workspace)
                for workspace in mapped_workspaces(Path(root))
                for folder in folders)
            if mapped_hold or any(Path(root).resolve().is_relative_to(folder) for folder in folders):
                protected[root] = BuildHoldTarget(holder.name)
                continue
            if root not in known_trees:
                known_trees[root] = read_trees(root, tree_depth, lint_settings)
            own_delete = own_deletes.get(str(Path(root).resolve()), float("-inf"))
            paths = [os.path.join(root, scratch.USE_STAMP)]
            for tree in known_trees[root]:
                paths.extend([tree, *(os.path.join(tree, name) for name in (*HASHED_DIRS, INCREMENTAL_DIR))])
            for path in paths:
                try:
                    changed = os.stat(path).st_mtime
                except OSError:
                    continue
                # A delete changes its parent folder's mtime; allow the configured timestamp tolerance.
                if changed >= changed_since and changed > own_delete + delete_grace:
                    protected[root] = BuildHoldTarget(holder.name)
                    break
    return protected


def _folder_file_bytes(directory: str) -> int:
    """Count each file inode once."""
    return sum(dict(folder_file_blocks(directory)).values())


@dataclass(frozen=True)
class ConfirmedDeletion:
    """Blocks freed, failed attempts, and successful unlinks or directory removals."""

    bytes: int
    failures: int
    removed: int = 0
    device_bytes: dict[int, int] = field(default_factory=dict)
    # The error that stopped a part removal; the caller reports it once for its output (List 2901).
    fault: OSError | removal_guard.Refused | None = None


@dataclass(frozen=True)
class UnconfirmedReclaim:
    """Old names are gone, but their blocks may still belong to a renamed or linked inode."""

    removed: int
    paths: tuple[str, ...]


@dataclass(frozen=True)
class PendingUnlink:
    path: str
    device: int
    inode: int
    blocks: int
    links: int
    directory: bool
    modified_ns: int = 0
    size: int = 0


@overload
def removed_entry_account(entry: PendingUnlink, confirmed: Literal[True]) -> ConfirmedDeletion: ...


@overload
def removed_entry_account(entry: PendingUnlink, confirmed: Literal[False]) -> UnconfirmedReclaim: ...


def removed_entry_account(entry: PendingUnlink, confirmed: bool) -> ConfirmedDeletion | UnconfirmedReclaim:
    """Only a returned unlink of the last link proves reclaimed blocks."""
    if not confirmed:
        return UnconfirmedReclaim(1, (entry.path,))
    freed = entry.blocks if not entry.directory and entry.links == 1 else 0
    return ConfirmedDeletion(freed, 0, 1, {entry.device: freed})


class LeasedCargoGroup(Enum):
    MAC_OUTPUT = "the caller holds the output locks for this group"
    OUTPUT_PART = "the caller holds the output lease and Cargo locks for this part"
    PROFILE_PART = "the caller holds the Cargo locks of the profile of this part"
    STAGED_PART = "the caller holds the stage of this part, and no Cargo lock"


class OutputKeptLate(OSError):
    """A build used the output, or a lint run made its copy there, after the last complete check."""


def remove_checked_entry(checked: removal_guard.CheckedEntry,
                         lease: build_folders.FreeFolderRemovalLease | LeasedCargoGroup, *,
                         before_stage: build_folders.RemovalTreeAction | None = None,
                         reserved_stage: Path | None = None) -> ConfirmedDeletion:
    freed = removed = 0
    device_bytes: dict[int, int] = {}

    def account(path: str, before: os.stat_result) -> None:
        nonlocal freed, removed
        entry = PendingUnlink(path, before.st_dev, before.st_ino, before.st_blocks * 512,
                              before.st_nlink, stat.S_ISDIR(before.st_mode))
        result = removed_entry_account(entry, True)
        freed += result.bytes
        removed += result.removed
        device_bytes[entry.device] = device_bytes.get(entry.device, 0) + result.bytes

    def delete(staged: build_folders.CheckedRemovalTree) -> None:
        removal_guard.remove(replace(checked, path=staged.path, parent=staged.parent, name=staged.path.name),
                             account=account)

    failures = 0
    fault: OSError | removal_guard.Refused | None = None
    try:
        if isinstance(lease, LeasedCargoGroup):
            removal_guard.remove(checked, account=account)
        elif (not isinstance(lease, build_folders.AuthorizedFolderRemovalLease)
              or not lease.remove_tree(checked.path, checked.info, wait=False, delete=delete,
                                       before_stage=before_stage, reserved_stage=reserved_stage)):
            failures = 1
    except (OSError, removal_guard.Refused) as error:
        if lease is LeasedCargoGroup.MAC_OUTPUT:
            print(display_field(f"{error} (kept {checked.path})"))
        elif not isinstance(lease, LeasedCargoGroup) and not isinstance(error, OutputKeptLate):
            print(f"kept {checked.path}: {removal_guard.single_line(error)}")
        fault = error
        failures = 1
    return ConfirmedDeletion(freed, failures, removed, device_bytes, fault)


# The parent of the stage is full or read-only, or the part is read-only or on another mount. The part can go in place.
_NO_MOVE = frozenset((errno.EXDEV, errno.EACCES, errno.ENOSPC))


@dataclass
class PartStage:
    """Take the parts of one output out of it under the Cargo locks, so that their delete needs no Cargo lock (List 6305).

    The stage is beside the output, and no build reads it there. Each part goes into an empty stage without a lease.
    The stage gets its lease when the check of the moved part passes. So after a stop the full sweep deletes only a
    part that a check approved, and it lists each other entry for a person.
    """

    output: Path
    opened: ExitStack
    stage: build_folders.RemovalStage | None = None
    taken: int = 0
    # The place in the stage where the last entry stays.
    left: Path | None = None
    # The last printed error of the stage, without its text: that has the random name of the stage.
    fault: tuple[type[Exception], int | None] | None = None
    # The longest Cargo lock hold of the output, and its longest step.
    lock_seconds: float = 0.0
    lock_step: str = ""

    def open(self) -> None:
        """Get an empty stage before the Cargo locks. Without a stage the part goes in place, and the next part tries again."""
        if self.left is not None:
            self.stage = self.left = None
        if self.stage is not None:
            return
        try:
            self.stage = self.opened.enter_context(build_folders.removal_stage(self.output))
        except (OSError, ValueError) as error:
            fault = type(error), error.errno if isinstance(error, OSError) else None
            if fault != self.fault:
                print(f"no removal stage beside {self.output}: {removal_guard.single_line(error)}", file=sys.stderr)
            self.fault = fault

    def hold_names(self, checked: removal_guard.CheckedEntry) -> AbstractContextManager[object]:
        """Hold the names of the part and of its place in the stage, from before the rename until after the delete."""
        if self.stage is None:
            return nullcontext()
        return build_folders.hold_path_changes((checked.path, self.stage.folder.path / str(self.taken)))

    def take(self, checked: removal_guard.CheckedEntry) -> removal_guard.CheckedEntry | None:
        """Move one checked part into the stage and give its new place, or None when the part must go in place."""
        if self.stage is None:
            return None
        folder, name = self.stage.folder, str(self.taken)
        try:
            build_folders.rename_exclusive(checked.parent, checked.name, folder.directory, name)
        except OSError as error:
            if error.errno in _NO_MOVE:
                return None
            raise
        self.taken += 1
        self.left = folder.path / name
        moved = os.stat(name, dir_fd=folder.directory, follow_symlinks=False)
        if not os.path.samestat(moved, checked.info):
            build_folders.rename_exclusive(folder.directory, name, checked.parent, checked.name)
            self.left = None
            raise removal_guard.ChangedEntry(f"entry changed before removal: {checked.path}")
        # A build can change the folders of the output now, so the check goes only from the build root to the stage.
        depth = len(folder.path.relative_to(checked.root).parts) - 1
        unit = checked.ancestors[depth][0]
        stage = removal_guard.identity(os.fstat(folder.directory))
        return replace(checked, path=self.left, parent=folder.directory, name=name,
                       ancestors=(*checked.ancestors[:depth], (unit, folder.path.name, stage)))

    def delete(self, staged: removal_guard.CheckedEntry) -> ConfirmedDeletion:
        """Approve and delete the part that take moved."""
        assert self.stage is not None
        # A full disk can refuse the lease. A stop during the delete then leaves the stage for a person.
        with suppress(OSError, ValueError):
            self.stage.approve()
        account = remove_checked_entry(staged, LeasedCargoGroup.STAGED_PART)
        if not account.failures:
            self.left = None
            try:
                self.stage.withdraw()
            except OSError:
                self.stage = None
        return account


PART_STAGE: ContextVar[PartStage | None] = ContextVar("PART_STAGE", default=None)


@contextmanager
def part_stage(output: Path) -> Generator[PartStage]:
    """Give the one stage of an output. The rows of one output share it."""
    current = PART_STAGE.get()
    if current is not None and current.output == output:
        yield current
        return
    with ExitStack() as opened:
        stage = PartStage(output, opened)
        token = PART_STAGE.set(stage)
        try:
            yield stage
        finally:
            PART_STAGE.reset(token)


def record_sweep_removal(target: str,
                         cause: Literal[
                             "budget take", "floor take", "abandoned session", "finished worktree", "copy release",
                             "leftover part", "session clone target", "ended session folder", "ended session scratch",
                             "idle worktree output",
                         ] | SweepCause,
                         bytes_freed: int, extent: Literal["whole", "partial"], at: float) -> bool:
    """One build-log row per target take, including when stdout is discarded."""
    from scripts.buildlog import record

    try:
        record.sweep_trim(os.path.abspath(target), bytes_freed, extent, cause, at)
    except (OSError, UnicodeEncodeError) as error:
        message = f"lint sweep: could not record removal of {target}: {error}"
        print(message.encode(errors="backslashreplace").decode(), file=sys.stderr)
        return False
    return True


def whole_folder_build_held(target: str) -> bool:
    return bool(build_hold_targets([target], {}))


@contextmanager
def form_folder_locks(path: Path, *, reserve_name: bool = False,
                      parent: build_folders.AuthorizedRemovalParent | None = None,
                      children: bool = True,
                      ) -> Generator[str | build_folders.FreeFolderRemovalLease]:
    """Check leases, busy marks, and Cargo locks.

    Without children, hold only the folder's own lease: a per-repository folder never gives a removal lease to its
    children, and a build of it holds that one lease.
    """
    from scripts.lib import scratch

    with build_folders.folder_removal_lease(path, children=children, wait=False,
                                          parent=parent, transient_lock=reserve_name) as lease:
        if isinstance(lease, build_folders.FixedFolderRemovalLeaseRefused):
            yield lease.reason
            return
        if isinstance(lease, build_folders.RefusedRemovalLease):
            yield "the folder or a child holds a lease"
            return
        with scratch.busy_locks(path, create=False) as idle:
            if not idle:
                yield "the folder is busy"
                return
            doc = path / DOC_DIR
            has_doc = removal_guard.is_real_directory(doc)
            doc_lock = try_lock(str(doc / DOC_LOCK_NAME), create=False) if has_doc else None
            if has_doc and doc_lock is None:
                yield "the rustdoc lock is held or missing"
                return
            try:
                locks = lock_trees([str(path), *build_trees(str(path))])
                if isinstance(locks, TargetLockBusy):
                    yield f"the Cargo lock is busy: {locks.path}"
                    return
                try:
                    yield lease
                finally:
                    release(locks.held)
            finally:
                if doc_lock is not None:
                    os.close(doc_lock)


@dataclass(frozen=True)
class QueuedStepOutputs:
    """The build folders that one waiting or running step uses."""

    step: str
    checkout: str
    folders: tuple[Path, ...]


@dataclass(frozen=True)
class QueuedStepsUnread:
    """The queue view or the output of a step is unknown, so a queued step can use any folder."""

    reason: str


type QueuedOutputs = tuple[QueuedStepOutputs | QueuedStepsUnread, ...]


@dataclass(frozen=True)
class PublishedQueueOutputs:
    """The outputs of the queued steps in one view, and the time when that view becomes old."""

    fresh_until: float
    outputs: QueuedOutputs


def queued_step_outputs(waiting: Iterable[admission_records.WaitingStep],
                        running: Iterable[admission_records.RunningStep]) -> QueuedOutputs:
    """Read the build folders of each queued step. The first unknown output ends the read."""
    from scripts.build_queue import admission_records

    names: dict[str, str] = {}
    for step in waiting:
        _ = names.setdefault(step.folder, f"waiting step pid {step.pid}")
    for step in running:
        _ = names.setdefault(step.folder, "running step with no recorded pid"
                             if isinstance(step.pid, admission_records.PidNotRecorded) else f"running step pid {step.pid}")
    root = build_folders.build_root().resolve()
    steps: list[QueuedStepOutputs | QueuedStepsUnread] = []
    for checkout, name in names.items():
        # A remote row can have no folder, and the compiler service row holds a slice name.
        if not os.path.isabs(checkout):
            continue
        try:
            folders = recorded_output_names(Path(checkout))
            # A numbered copy builds in itself and has no output record.
            if found := _containing_form(Path(checkout).resolve(), root):
                folders = (*folders, found[0])
        except (OSError, ValueError, git_files.GitFilesError) as error:
            return *steps, QueuedStepsUnread(f"cannot read the output of {name}: {removal_guard.single_line(error)}")
        steps.append(QueuedStepOutputs(name, checkout, folders))
    return tuple(steps)


@lru_cache(maxsize=1)
def _published_queue_outputs(view: Path, _stamp: tuple[int, int]) -> PublishedQueueOutputs:
    from scripts.build_queue import admission_protocol, queue_snapshot

    try:
        published = queue_snapshot.read_view_snapshot(view.parent)
    except admission_protocol.AdmissionUnavailable as error:
        return PublishedQueueOutputs(math.inf, (
            QueuedStepsUnread(f"the build queue view is unreadable: {removal_guard.single_line(error)}"),))
    steps = published.reading.view
    return PublishedQueueOutputs(published.fresh_until, queued_step_outputs(steps.waiting, steps.running))


def queued_outputs() -> QueuedOutputs:
    """Read the build folders of the waiting and running steps from the published queue view.

    An absent, unreadable or old view does not show which steps are in the queue.
    """
    from scripts.build_queue import queue_snapshot
    from scripts.buildlog import store

    view = store.root() / "admission" / queue_snapshot.VIEW_NAME
    try:
        info = view.stat()
    except FileNotFoundError:
        return (QueuedStepsUnread("the build queue publishes no view"),)
    except OSError as error:
        return (QueuedStepsUnread(f"the build queue view is unreadable: {removal_guard.single_line(error)}"),)
    # The service replaces the view file, so a new file has a new stamp.
    published = _published_queue_outputs(view, (info.st_ino, info.st_mtime_ns))
    # A cached view becomes old, so each call checks the age.
    if published.fresh_until < time.time():
        return (QueuedStepsUnread("the build queue view is too old"),)
    return published.outputs


def queued_step_use(path: Path, steps: QueuedOutputs) -> str:
    """Name a queued build step that builds in the folder, in a child or in a parent (item 2795)."""
    folder = path.resolve()
    for step in steps:
        if isinstance(step, QueuedStepsUnread):
            return step.reason
        for output in step.folders:
            if output == folder or folder in output.parents or output in folder.parents:
                return f"{step.step} builds {step.checkout} in {output}"
    return ""


def form_folder_use(path: Path, guard: removal_guard.RemovalGuard,
                    uses: Mapping[str, TargetUse] | str | None = None, *,
                    process_paths: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable | str | None = None,
                    platform: str = sys.platform,
                    process_paths_checked: bool = False,
                    check_hold: Callable[[str], bool] = whole_folder_build_held,
                    read_linux_uses: Callable[[Sequence[str]], Mapping[str, TargetUse]] = process_uses,
                    read_mac_use: Callable[[Path], TargetUse | BuildProcessScanUnavailable | NoBuildProcessUse] = mac_build_process_use,
                    read_queued: Callable[[], QueuedOutputs] = queued_outputs,
                    ) -> str:
    """Give the reason that a whole build folder stays.

    The batch checks process paths and Mac process arguments before this call.
    On Linux it supplies runner use.
    A listing can supply the process paths and the runner use that it read one time. A text is a failed read, and it
    keeps the folder. Without them, this call reads each one now.
    """
    from scripts.lint import tmp_sweep
    from scripts.mac_test import floor_claims

    target = str(path)
    if platform == "darwin":
        settings = conf.read("mac_test")
        # The Mac uses its own facts, so a sweep runs while natedev is offline.
        claims = floor_claims.read_claims(settings.number("probe_timeout_s"), local_only=True)
        if path.relative_to(guard.root).parts[0] in claims.repositories or claims.holds(
                target, floor_claims.mirror_local_path(MacMirrorRoot.read(settings).relative)):
            return "a Mac claim protects this folder"
        if process_paths_checked:
            return ""
        if use := tmp_sweep.live_entry_use(path):
            return use
        mac_use = read_mac_use(path)
        if isinstance(mac_use, BuildProcessScanUnavailable):
            return mac_use.reason
        if isinstance(mac_use, TargetUse):
            return f"pid {mac_use.pid} {mac_use.how}"
        return ""
    if check_hold(target):
        return "a build hold protects this folder"
    if use := queued_step_use(path, read_queued()):
        return use
    if not process_paths_checked:
        root = path.resolve()
        paths = tmp_sweep.removal_process_paths(str(root)) if process_paths is None else process_paths
        if isinstance(paths, str):
            return paths
        if failure := _build_process_scan_failure(paths, ignore_unreadable=_containing_form(root, guard.root) is not None):
            return removal_guard.single_line(failure)
        assert isinstance(paths, tmp_sweep.ProcessUsesKnown)
        for name, pid, how in paths.paths:
            if Path(name).is_relative_to(root) and (pid != os.getpid() or how == tmp_sweep.WORKS_IN):
                return f"pid {pid} {how} {name}"
    if uses is None:
        uses = read_linux_uses([target])
    if isinstance(uses, str):
        return uses
    if use := uses.get(target):
        return f"pid {use.pid} {use.how}"
    return ""


def form_last_used(path: Path, mtime: float) -> float:
    from scripts.lib.scratch import USE_STAMP

    try:
        return max(mtime, (path / USE_STAMP).lstat().st_mtime)
    except FileNotFoundError:
        return mtime


@dataclass(frozen=True)
class AssessedFolder:
    """A whole folder that passed each check, and the reason of its list row."""

    size: int
    reason: str


def verify_owner_use(checked: removal_guard.CheckedEntry, lease: build_folders.FreeFolderRemovalLease) -> str:
    """Give the reason that a Verify output stays: the owner in its lease is not proved ended.

    The caller holds the folder lock. The owner has no lock while it waits to start Cargo.
    An output with no lease file has no owner to check.
    """
    if checked.form is not removal_guard.Form.VERIFY or not os.path.lexists(build_folders.lease_path(checked.path)):
        return ""
    held = lease.reservation if isinstance(lease, build_folders.AuthorizedFolderRemovalLease) else lease
    if not isinstance(held, build_folders.HeldFolderRemovalLease):
        return "the folder has a lease but no lock"
    owner = held.owner_state()
    return "" if owner is build_folders.LeaseOwnerState.ENDED else f"the owner in the folder lease is {owner.value}"


def lint_copy_keep(output: Path) -> str:
    """Give the reason that a lint copy keeps an output: it can hold source text that is in no other place.

    fix_return.copy_parent makes the copies in package or target/package of a Cargo target folder. That folder can be
    the output or a folder directly in it. This look follows no link.
    """
    try:
        if not removal_guard.is_real_directory(output):
            return ""
        for folder in (output, *output.iterdir()):
            for package in (folder / "package", folder / "target/package"):
                if (all(map(removal_guard.is_real_directory, (folder, package.parent, package)))
                        and any(name.removeprefix(".").startswith(LINT_COPY_FOLDER_STEM) for name in os.listdir(package))):
                    return LINT_COPY_REASON
    except OSError as error:
        return f"cannot look for a lint copy: {removal_guard.single_line(error)}"
    return ""


def checkout_lint_copy_keep(checkout: Path) -> str:
    """Give the reason that a lint copy keeps a checkout, which can hold its output in a real target folder."""
    return lint_copy_keep(checkout) or lint_copy_keep(checkout / "target")


def check_whole_folder(guard: removal_guard.RemovalGuard, path: Path,
                       plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
                       *,
                       check_use: Callable[[Path, removal_guard.RemovalGuard], str],
                       allows_test_repositories: bool = False) -> AssessedFolder | removal_guard.Kept:
    """List one folder, or return the reason it stays. By default, any Git data keeps the folder.

    With allows_test_repositories, a folder that holds test repositories gets its reason of BERTH_REASONS.
    A Verify output never allows them.
    """
    with guard.check(path) as checked:
        checked = replace(checked, allows_test_repositories=(
            allows_test_repositories and checked.form is not removal_guard.Form.VERIFY))
        # The folder locks and the survey each walk the whole folder, so look for Git work first (List 2901).
        removal_guard.refuse_near_git(checked)
        if copy := lint_copy_keep(path):
            return removal_guard.Kept(copy)
        with form_folder_locks(path) as lease:
            checked.recheck()
            kept = lease if isinstance(lease, str) else verify_owner_use(checked, lease) or check_use(path, guard)
            if kept:
                return removal_guard.Kept(kept)
            if reason == FINISHED_REASON and (unknown := unknown_names_keep(path)):
                return removal_guard.Kept(unknown)
            found = removal_guard.survey(path, checked, refuse_bare=reason == IDLE_WORKTREE_OUTPUT_REASON)
            if (reason == IDLE_WORKTREE_OUTPUT_REASON
                    and found.newest_file / 1_000_000_000 > unused_cutoff(time.time())):
                return removal_guard.Kept("a file in the output changed after the cutoff")
            if found.test_repositories:
                reason = BERTH_REASONS[reason]
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_checked(checked, found.size, reason, found.fingerprint)
            return AssessedFolder(found.size, reason)


def assess_whole_folder(guard: removal_guard.RemovalGuard, path: Path,
                        plan: removal_guard.RemovalList | removal_guard.ListMode, reason: str,
                        uses: Mapping[str, TargetUse] | None = None, *,
                        check_use: Callable[
                            [Path, removal_guard.RemovalGuard, Mapping[str, TargetUse] | None], str,
                        ] = form_folder_use,
                        on_failure: Callable[[Path, SweepFailure], None] = ignore_sweep_failure) -> None:
    """List one whole folder that passes the guard, the folder locks and the use check."""
    try:
        # Each Mac row is of the kind mac, so the Mac keeps an output with test repositories.
        result = check_whole_folder(
            guard, path, plan, reason, check_use=lambda target, guard: check_use(target, guard, uses),
            allows_test_repositories=sys.platform == "linux" and reason in BERTH_REASONS,
        )
    except (OSError, removal_guard.Refused) as error:
        detail = removal_guard.single_line(error)
        print(f"kept {path}: {detail}")
        if isinstance(error, removal_guard.Refused):
            on_failure(path, SweepFailure(SweepFailureKind.GUARD_REFUSAL, detail))
        return
    if isinstance(result, removal_guard.Kept):
        print(f"kept {str(path)!r}: {result.reason}")
        return
    print(f"would remove {path}: {gib(result.size)}"
          + ("" if result.reason == "idle build folder" else f" ({result.reason})"))


class OutputWaitingForMove(removal_guard.Kept):
    """The move lock kept the output."""


class OutputMoveLockHeld(BlockingIOError):
    """A worktree move blocks output removal."""


@contextmanager
def finished_output_removal_lock(path: Path, root: Path) -> Generator[None]:
    """Hold the lock that worktree make takes before it assigns output."""
    move = worktree_records.move_folder().resolve() / "move"
    busy = OutputMoveLockHeld("another worktree move or make is in progress")
    changed = ValueError("the worktree move lock changed")
    with (build_folder_lock.hold_named_lock(move, Path(move.anchor), mode=fcntl.LOCK_EX, create=True,
                                           busy=busy, changed=changed),
          build_folders.build_folder_claim_lock(path, root, exclusive=True)):
        yield


def record_output_delete(path: str) -> None:
    record_deleted_targets([os.path.realpath(path)])


def remove_listed_output(row: removal_guard.ListedEntry, guard: removal_guard.RemovalGuard, *,
                         check_use: Callable[[Path, removal_guard.RemovalGuard], str],
                         parent: build_folders.AuthorizedRemovalParent | None = None,
                         before_stage: build_folders.RemovalTreeAction | None = None,
                         record_delete: Callable[[str], None] = record_output_delete,
                         on_failure: Callable[[Path, SweepFailure], None] = ignore_sweep_failure,
                         ) -> removal_guard.Removed | removal_guard.Kept:
    if row.path != row.anchor:
        return removal_guard.Kept("a whole build folder must match the selected path")
    path = str(row.path)
    finished = row.reason in (*FINISHED_REASONS, RETIRED_BUILD_REASON)
    idle = row.reason in (IDLE_WORKTREE_OUTPUT_REASON, IDLE_BERTH_REASON)
    with ExitStack() as locks:
        if parent is None:
            parent = locks.enter_context(build_folders.authorized_removal_parent(row.path, root=guard.root))
        checked = replace(locks.enter_context(guard.check(row.path)),
                          allows_test_repositories=row.reason in BERTH_REASONS.values())
        if not os.path.samestat(os.fstat(checked.parent), os.fstat(parent.directory)):
            raise removal_guard.ChangedEntry("the build folder parent changed")
        stage = build_folders.removal_stage_path(row.path)
        root = guard.root.resolve()
        try:
            _ = locks.enter_context(build_folders.hold_publication_names(
                (build_folders.PublicationName(root, row.path), build_folders.PublicationName(root, stage))))
            parent.recheck(row.path)
        except (OSError, ValueError) as error:
            return removal_guard.Kept(removal_guard.single_line(error))
        if finished or idle:
            _ = locks.enter_context(finished_output_removal_lock(row.path, guard.root))
        lease = locks.enter_context(form_folder_locks(row.path, reserve_name=finished or idle, parent=parent))
        checked.recheck()
        if isinstance(lease, str):
            return removal_guard.Kept(lease)
        if not isinstance(lease, build_folders.AuthorizedFolderRemovalLease):
            return removal_guard.Kept("the folder lease does not permit removal")
        if reason := verify_owner_use(checked, lease):
            return removal_guard.Kept(reason)
        if idle:
            reason = unused_output_keep(
                row.path, guard.root, unused_cutoff(time.time()), building_programs(),
                staff_use=partial(staff_home_output_use, root=guard.root, rule=HomeOutputRule.OLD_OUTPUT_GOES),
                check_use=lambda path: check_use(path, guard))
        else:
            reason = staff_home_output_use(row.path, guard.root) or check_use(row.path, guard)
        if reason:
            return removal_guard.Kept(reason)
        if form_last_used(row.path, checked.info.st_mtime) > row.assessed_ns / 1_000_000_000:
            return removal_guard.Kept("the build folder was used after assessment")
        row.verify(checked)
        if finished:
            form = build_folders.parse_resolved_form(row.path, guard.root)
            if not isinstance(form, build_folders.WorktreeOutput) or not build_folders.worktree_removed(
                    form, copy_record.worktree_root()):
                return removal_guard.Kept("the output is no longer a finished worktree output")

        def check_late(tree: build_folders.CheckedRemovalTree) -> None:
            # A lint run makes its copy without the lock, and a Cargo call in a build scope refreshes the mark
            # without it. Look for both after the last walk.
            if before_stage is not None:
                before_stage(tree)
            if reason := (lint_copy_keep(row.path)
                          or (unknown_names_keep(row.path, idle=idle) if idle or row.reason in FINISHED_REASONS else "")
                          or (_use_mark_keep(row.path, unused_cutoff(time.time())) if idle else "")):
                raise OutputKeptLate(reason)

        account = remove_checked_entry(checked, lease, before_stage=check_late, reserved_stage=stage)
        if isinstance(account.fault, OutputKeptLate):
            return removal_guard.Kept(removal_guard.single_line(account.fault))
        cause: Literal["budget take", "floor take", "finished worktree", "idle worktree output"] = (
            "floor take" if row.reason == "below the free-space floor"
            else "finished worktree" if finished else "idle worktree output" if idle else "budget take")
        extent = "partial" if account.failures else "whole"
        stamp_error = ""
        if account.removed and not account.failures:
            try:
                record_delete(path)
            except OSError as error:
                stamp_error = f"cannot save the deletion stamp: {removal_guard.single_line(error)}"
        if account.removed and not record_sweep_removal(path, cause, account.bytes, extent, time.time()):
            if not account.failures:
                detail = "cannot save the removal in the build log"
                return removal_guard.Removed(f"{stamp_error}. {detail}" if stamp_error else detail)
            detail = "cannot save the partial removal in the build log"
            on_failure(row.path, SweepFailure(SweepFailureKind.INCOMPLETE_REMOVAL, detail))
            return removal_guard.Kept(detail)
        if account.failures or not account.removed:
            on_failure(row.path, SweepFailure(SweepFailureKind.INCOMPLETE_REMOVAL))
            return removal_guard.Kept("removal did not complete")
        return removal_guard.Removed(stamp_error)


class UnitNameApproval(Enum):
    """What approves the unit name of one finished worktree output."""

    STAFF = "a staff unit has or had the name"
    WORKTREE_RECORD = "the record of the worktree that ends names this exact folder"


def remove_finished_output(path: Path, *, parent: build_folders.AuthorizedRemovalParent,
                           approval: UnitNameApproval = UnitNameApproval.STAFF,
                           ) -> removal_guard.Removed | removal_guard.Kept:
    """Assess one finished worktree output and apply its removal row."""
    form = build_folders.parse_resolved_form(path, build_folders.build_root().resolve())
    if not isinstance(form, build_folders.WorktreeOutput):
        return removal_guard.Kept("the folder exists; the path does not name worktree output")
    workspace = copy_record.worktree_root()
    if not removal_guard.is_real_directory(workspace / form.repo):
        return removal_guard.Kept("the folder exists; its worktree repository is unavailable")
    if not build_folders.worktree_removed(form, workspace):
        return removal_guard.Kept("the worktree still exists or its repository folder is unavailable")
    plan = removal_guard.RemovalList(removal_guard.Tool.BUILD)
    try:
        guard = removal_guard.read()
        if approval is UnitNameApproval.WORKTREE_RECORD:
            guard = replace(guard, recorded_output=path)

        def check_finished_use(path: Path, guard: removal_guard.RemovalGuard) -> str:
            protected = _protected_outputs(guard.root, staff_folders.local_folder_sources(), HomeOutputRule.OUTPUT_STAYS)
            return _protected_output_use((path,), protected) or form_folder_use(path, guard)

        assessed = check_whole_folder(guard, path, plan, FINISHED_REASON, check_use=check_finished_use)
        if isinstance(assessed, removal_guard.Kept):
            return assessed
        _ = plan.publish()
        return remove_listed_output(plan.rows[path], guard, parent=parent, check_use=form_folder_use)
    except OutputMoveLockHeld as error:
        return OutputWaitingForMove(removal_guard.single_line(error))
    except (OSError, removal_guard.Refused, ValueError, conf.Unusable) as error:
        return removal_guard.Kept(removal_guard.single_line(error))


HAND_REMOVAL_REASON = "removal by hand"


def _containing_form(path: Path, root: Path) -> tuple[Path, build_folders.FolderForm] | None:
    for folder in (path, *path.parents):
        if not folder.is_relative_to(root) or folder == root:
            return None
        form = build_folders.parse_resolved_form(folder, root)
        if isinstance(form, (build_folders.WorktreeOutput, build_folders.BuildCopy,
                             build_folders.MainOutput, build_folders.CiOutput)):
            return folder, form
    return None


def hand_removal_use(path: Path) -> str:
    """Give the reason that one path under the build root stays out of a removal by hand.

    The checks are the sweep's checks. An empty reason lets the path go. The check removes nothing.
    """
    try:
        guard = removal_guard.read()
        root = guard.root.resolve()
        if copy_record.in_build_clone(path):
            return "a task clone uses this folder"
        found = _containing_form(path, root)
        if found is None:
            return "the path is in no build folder form"
        folder, form = found
        if isinstance(form, build_folders.WorktreeOutput) and not build_folders.worktree_removed(
                form, copy_record.worktree_root()):
            return "the worktree still exists, so its next phase builds here"
        if folder != path:
            return form_folder_use(path, guard)

        def check_use(target: Path, guard: removal_guard.RemovalGuard) -> str:
            return staff_home_output_use(target, guard.root) or form_folder_use(target, guard)

        result = check_whole_folder(guard, path, removal_guard.ListMode.PRINT_ONLY, HAND_REMOVAL_REASON,
                                    check_use=check_use)
    except (OSError, removal_guard.Refused, ValueError, conf.Unusable) as error:
        return removal_guard.single_line(error)
    return result.reason if isinstance(result, removal_guard.Kept) else ""


def output_folder_use(path: Path) -> str:
    """Give the reason that the build folder around one path is in use. The worktree can still exist."""
    try:
        guard = removal_guard.read()
        found = _containing_form(path, guard.root.resolve())
        if found is None:
            return "the path is in no build folder form"
        return form_folder_use(found[0], guard)
    except (OSError, removal_guard.Refused, ValueError, conf.Unusable) as error:
        return removal_guard.single_line(error)


@dataclass(frozen=True)
class FinishedNumberedCopy:
    """A numbered copy selected for the guarded removal check."""

    path: Path


@dataclass(frozen=True)
class FinishedBuildFolders:
    """Candidates for the sweep's two guarded removal paths."""

    worktree_outputs: tuple[Path, ...] = ()
    numbered_copies: tuple[FinishedNumberedCopy, ...] = ()
    idle_worktree_outputs: tuple[Path, ...] = ()
    """Old outputs of open worktrees, and old Verify outputs.

    The outputs of worktrees are in kept_outputs too, because their kind can wait for its approval.
    """
    kept_outputs: tuple[Path, ...] = ()
    """Outputs that stay whole. The sweep lists their target folder parts that no later build reads."""
    runner_uses: Mapping[str, TargetUse] = field(default_factory=dict[str, TargetUse])


STAFF_HOME_OUTPUT = "an active staff home uses this output"
OPEN_RETIREMENT_OUTPUT = "an open retirement holds this output"
STAFF_HOME_FOLDER = "a staff home folder is in this output"


class HomeOutputRule(Enum):
    """How an active staff home protects its build output."""

    OUTPUT_STAYS = "the home keeps its output"
    OLD_OUTPUT_GOES = "only a home folder in the output keeps it"


class NoManagedOutput(Enum):
    ABSENT = "no managed checkout output"


def checkout_for_output(folder: Path) -> git_files.Checkout | NoManagedOutput:
    """Find the checkout that contains the launch folder."""
    # A missing Git directory can hide a checkout-specific origin.
    try:
        return git_files.locate(folder)
    except git_files.NotACheckout:
        return NoManagedOutput.ABSENT


def _main_checkout_output(checkout: git_files.Checkout) -> Path | NoManagedOutput:
    if checkout.git_dir == checkout.common_dir:
        try:
            word = build_folders.repo_word(checkout.toplevel)
            if worktree_records.main_checkout_for_word(word) == checkout.toplevel:
                return build_folders.main_output_path(word)
        except ValueError:
            pass
    return NoManagedOutput.ABSENT


def verified_checkout_output(folder: Path, checkout: git_files.Checkout | NoManagedOutput) -> Path | NoManagedOutput:
    """Verify the registered output or the configured main output."""
    directory = checkout.toplevel if isinstance(checkout, git_files.Checkout) else folder
    for location in dict.fromkeys((folder, directory)):
        assigned = worktree_records.checked_assignment(location)
        if isinstance(assigned, Path):
            return assigned
    return _main_checkout_output(checkout) if isinstance(checkout, git_files.Checkout) else NoManagedOutput.ABSENT


def _linked_checkout_outputs(folder: Path, directory: Path) -> Iterator[Path]:
    """Read the target links at the launch folder and checkout root."""
    for location in dict.fromkeys((folder, directory)):
        target = location / "target"
        if target.is_symlink():
            yield target.resolve()


def _recorded_assignments(folder: Path, directory: Path) -> Iterator[Path]:
    for location in dict.fromkeys((folder, directory)):
        record = worktree_records.checkout_record(location)
        if record is not None and isinstance(record.layout, worktree_records.RecordedWorktreeOutput):
            yield record.layout.output


def _could_be_main_checkout(directory: Path) -> bool:
    home = Path.home()
    if directory == (home / ".claude").resolve() or directory.parent == (home / "rust").resolve():
        return True
    prefix = "main_checkout."
    settings = conf.read_or_repository("build_folders")
    words = {key.removeprefix(prefix).split(".", 1)[0] for key in settings.keys() if key.startswith(prefix)}
    return any(worktree_records.main_checkout_path(word).resolve() == directory for word in words)


def recorded_output_names(folder: Path, *, verify_assignments: bool = False) -> tuple[Path, ...]:
    """Read known outputs and verify assignments when staff publishes a location."""
    try:
        checkout = checkout_for_output(folder)
    except git_files.MissingReferencedGitDirectory as error:
        directory = error.path.parent
        names = tuple(_recorded_assignments(folder, directory))
        if verify_assignments and (names or _could_be_main_checkout(directory)):
            raise
        return tuple(dict.fromkeys((*names, *_linked_checkout_outputs(folder, directory))))
    directory = checkout.toplevel if isinstance(checkout, git_files.Checkout) else folder
    names = list(_recorded_assignments(folder, directory))
    if verify_assignments and names and folder.is_dir():
        for location in dict.fromkeys((folder, directory)):
            try:
                assigned = worktree_records.checked_assignment(location)
            except worktree_records.ConflictingWorktreeOutputs as error:
                names.extend(error.outputs)
            else:
                if isinstance(assigned, Path):
                    names.append(assigned)
    if not names and isinstance(checkout, git_files.Checkout):
        main = _main_checkout_output(checkout)
        if isinstance(main, Path):
            names.append(main)
    names.extend(_linked_checkout_outputs(folder, directory))
    return tuple(dict.fromkeys(names))


@lru_cache(maxsize=16)
def _unfinished_managed_moves(folder: Path, generation: tuple[int, int, int, int]
                              ) -> tuple[worktree_records.MoveJournal, ...]:
    moves: list[worktree_records.MoveJournal] = []
    for path in folder.glob("*.json"):
        try:
            journal = worktree_records.read_move(path)
        except (KeyError, TypeError) as error:
            raise ValueError(f"{path}: invalid worktree move journal") from error
        if journal.require_branch and journal.stage is not worktree_records.MoveStage.FINISHED:
            moves.append(journal)
    if _move_generation(folder) != generation:
        raise ValueError("the worktree move journals changed during the read")
    return tuple(moves)


def _move_generation(folder: Path) -> tuple[int, int, int, int]:
    info = folder.stat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def managed_move_names() -> Iterator[build_folders.PublicationName]:
    """Read both ends of each unfinished managed move."""
    folder = worktree_records.move_folder()
    try:
        generation = _move_generation(folder)
    except FileNotFoundError:
        return
    for journal in _unfinished_managed_moves(folder, generation):
        move = journal.move
        yield from build_folders.checkout_publication_names(move.old)
        output = build_folders.output_path(move.repo, move.unit, move.short_name)
        yield from build_folders.checkout_publication_names(move.new, output)
        if journal.copy_tag:
            yield from build_folders.publication_names((journal.backup, journal.staging))


def staff_home_outputs(root: Path) -> set[Path]:
    """Find protected output for discovery from the local replica."""
    homes = staff_folders.local_published_folders()
    return _staff_home_outputs(root, copy_record.worktree_root(), homes)


def _staff_home_outputs(root: Path, workspace: Path, homes: Iterable[Path]) -> set[Path]:
    protected: set[Path] = set()
    for home in homes:
        if home.is_relative_to(root):
            protected.add(home)
        if home.is_relative_to(workspace):
            protected.add(root / home.relative_to(workspace))
        source = home.resolve()
        if source.is_relative_to(root):
            protected.add(source)
        if source.is_relative_to(workspace):
            protected.add(root / source.relative_to(workspace))
        checkout = checkout_for_output(source)
        directory = checkout.toplevel if isinstance(checkout, git_files.Checkout) else source
        protected.update(_linked_checkout_outputs(source, directory))
        try:
            assigned = verified_checkout_output(source, checkout)
        except worktree_records.ConflictingWorktreeOutputs as error:
            protected.update(path.resolve() for path in error.outputs if path.is_relative_to(root))
        else:
            if isinstance(assigned, Path):
                protected.add(assigned)
    return protected


type ProtectedOutputs = tuple[tuple[set[Path], str], ...]


def _protected_outputs(root: Path, published: staff_folders.PublishedFolders, rule: HomeOutputRule) -> ProtectedOutputs:
    """Give the outputs that staff homes and open retirements protect, each group with its reason."""
    workspace = copy_record.worktree_root()
    if rule is HomeOutputRule.OUTPUT_STAYS:
        homes = _staff_home_outputs(root, workspace, published.homes)
        home_reason = STAFF_HOME_OUTPUT
    else:
        homes = {folder for home in published.homes for folder in (home, home.resolve()) if folder.is_relative_to(root)}
        home_reason = STAFF_HOME_FOLDER
    return (homes, home_reason), (_staff_home_outputs(root, workspace, published.retirements), OPEN_RETIREMENT_OUTPUT)


def _protected_output_use(paths: tuple[Path, ...], protected: ProtectedOutputs) -> str:
    for outputs, reason in protected:
        for path in paths:
            if any(output.is_relative_to(path) or path.is_relative_to(output) for output in outputs):
                return reason
    return ""


def _listed_output_use(path: Path, protected: ProtectedOutputs | str) -> str:
    """Give the reason that the facts of one listing keep an output. A failed read keeps each output."""
    return protected if isinstance(protected, str) else _protected_output_use((path.resolve(),), protected)


def _read_fact[Fact](read: Callable[[], Fact]) -> Fact | str:
    """Read one fact, or give the reason that the read failed. The reason is never empty, because an empty one means no use."""
    try:
        return read()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return removal_guard.single_line(error) or type(error).__name__


def _authority_output_use(paths: tuple[Path, ...], root: Path,
                          rule: HomeOutputRule = HomeOutputRule.OUTPUT_STAYS) -> str:
    names = tuple(build_folders.PublicationName(root, path) for path in paths)
    if reason := build_folders.publication_removal_use(names):
        return reason
    return _protected_output_use(paths, _protected_outputs(root, staff_folders.authority_published_folders(), rule))


def staff_home_output_use(path: Path, root: Path, *, rule: HomeOutputRule = HomeOutputRule.OUTPUT_STAYS) -> str:
    """Check the current staff homes while the caller holds the removal locks."""
    try:
        return _authority_output_use((path.resolve(),), root.resolve(), rule)
    except (OSError, RuntimeError, ValueError) as error:
        return removal_guard.single_line(error)


def user_process_uses(prefix: str) -> tmp_sweep.ProcessUsesKnown | str:
    """Read this user's process paths under a prefix, or why the scan failed.

    The rule is the /build rule: on Linux, a process that the scan cannot read does not count.
    """
    from scripts.lint import tmp_sweep

    uses = tmp_sweep.removal_process_paths(prefix)
    if failure := _build_process_scan_failure(uses, ignore_unreadable=True):
        return removal_guard.single_line(failure)
    assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
    return uses


def path_use(uses: tmp_sweep.ProcessUsesKnown, path: Path) -> str:
    """Name the process that uses the path or a path in it. This process counts only when it works in the path."""
    from scripts.lint import tmp_sweep

    inside = str(path) + os.sep
    return next((f"pid {pid} {how}" for name, pid, how in uses.paths
                 if (name == str(path) or name.startswith(inside)) and (pid != os.getpid() or how == tmp_sweep.WORKS_IN)),
                "")


def live_use(path: Path) -> str:
    """The process of this user that uses the path, or why the scan failed. Unreadable processes do not count."""
    uses = user_process_uses(str(path))
    return uses if isinstance(uses, str) else path_use(uses, path)


def _build_process_scan_failure(uses: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable, *,
                                ignore_unreadable: bool) -> str:
    """Apply the unreadable process rule for this removal."""
    from scripts.lint import tmp_sweep

    if ignore_unreadable and sys.platform == "linux" and isinstance(uses, tmp_sweep.ProcessUsesKnown):
        return ""
    failure = tmp_sweep.process_scan_failure(uses)
    if sys.platform != "linux" or not isinstance(uses, tmp_sweep.ProcessUsesKnown):
        return failure
    unreadable = {
        process.pid: f"{tmp_sweep.PROCESS_SCAN_INCOMPLETE}: pid {process.pid} ({process.comm}): the kernel denies access"
        for process in uses.kernel_hidden
    }
    if failure:
        for pid in (*uses.unreadable_cwd_pids, *uses.unreadable_process_pids):
            _ = unreadable.setdefault(pid, failure)
    if not unreadable:
        return ""

    # A PID from proc must name the same process in the caller's namespace.
    try:
        status = (Path(tmp_sweep.PROC_DIR) / "self/status").read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        status = []
    if not any(line.split() == ["NSpid:", str(os.getpid())] for line in status if line.startswith("NSpid:")):
        return next(iter(unreadable.values()))
    for pid, reason in unreadable.items():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except OSError:
            pass
        return reason
    return ""


def copy_removal_use(paths: tuple[Path, ...], root: Path, held: ExitStack, ignored_fds: frozenset[int]) -> str:
    """Check staff and process use while holding the copy's Cargo locks."""
    from scripts.lint import tmp_sweep

    descriptors = set(ignored_fds)
    for path in paths:
        target = path / "target"
        if target.is_symlink():
            continue
        doc = target / DOC_DIR
        if removal_guard.is_real_directory(doc):
            lock = try_lock(str(doc / DOC_LOCK_NAME), create=False)
            if lock is None:
                return f"{doc}: the rustdoc lock is held or missing"
            _ = held.callback(os.close, lock)
            descriptors.add(lock)
        cargo = hold_idle_target(target, held)
        if isinstance(cargo, str):
            return cargo
        descriptors.update(cargo)
    try:
        if reason := _authority_output_use(paths, root):
            return reason
    except (OSError, RuntimeError, ValueError) as error:
        return removal_guard.single_line(error)

    owners = TargetOwnerIndex([str(path) for path in paths])
    runner_uses: dict[str, TargetUse] = {}
    prefix = str(paths[0]) if len(paths) == 1 else str(paths[0].parent) + os.sep
    uses = tmp_sweep.removal_process_paths(
        prefix, ignored_self_fds=frozenset(descriptors),
        read_runner_uses=partial(_record_runner_use, owners, runner_uses, numbered_copies=True),
    )
    if failure := _build_process_scan_failure(uses, ignore_unreadable=True):
        return removal_guard.single_line(failure)
    assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
    for name, pid, how in uses.paths:
        if any(Path(name).is_relative_to(path) for path in paths):
            return f"pid {pid} {how} {name}"
    if runner_uses:
        use = next(iter(runner_uses.values()))
        return f"pid {use.pid} {use.how}"
    if sys.platform == "darwin":
        processes = read_mac_process_table()
        for path in paths:
            use = mac_process_table_use(processes, path)
            if isinstance(use, BuildProcessScanUnavailable):
                return use.reason
            if isinstance(use, TargetUse):
                return f"pid {use.pid} {use.how}"
    return ""


def _record_runner_use(owners: TargetOwnerIndex, uses: dict[str, TargetUse], process: str, pid: int, *,
                       numbered_copies: bool = False) -> None:
    if len(uses) == len(owners):
        return
    try:
        argv = [arg.decode(errors="replace") for arg in (Path(process) / "cmdline").read_bytes().split(b"\0") if arg]
        runner = build_runner(argv)
        if runner is BuildRunner.OTHER:
            return
        cwd = os.readlink(Path(process) / "cwd")
    except OSError:
        return
    for target in workspace_targets(
            argv, cwd, os.path.join(process, "environ"), owners, verify_runner=runner is BuildRunner.VERIFY,
            numbered_copies=numbered_copies):
        _ = uses.setdefault(target, TargetUse(pid, f"runs {runner.value} in {cwd}"))


def unprotected_output_folders(paths: tuple[Path, ...], root: Path, *,
                               report_use: Collection[Path] = (),
                               report_checkouts: Mapping[Path, Path] | None = None,
                               open_worktree_outputs: Collection[Path] = (),
                               ignore_unreadable: bool = False,
                               read_runner_uses: Callable[[str, int], None] | None = None,
                               on_failure: Callable[[Path, SweepFailure], None] = ignore_sweep_failure,
                               on_listed: Callable[[Path], None] = ignore_sweep_path,
                               ) -> tuple[Path, ...]:
    """Keep staff home outputs and folders that a process uses.

    A folder in report_use, or a checkout location in report_checkouts, gets a "kept" line that names the process.
    A staff home does not keep an output in open_worktree_outputs. The scan then prints which processes it cannot read.
    A check that keeps the whole root goes to on_failure, so a second run in a row sends one notice.
    A run whose checks list the root calls on_listed, which clears that count.
    """
    from scripts.lint import tmp_sweep

    checkouts = report_checkouts or {}
    reported: set[Path] = set()

    def report(path: Path, process: str) -> None:
        if path in report_use:
            print(f"kept {str(path)!r}: {process}")
        elif (copy := checkouts.get(path)) is not None and copy not in reported:
            reported.add(copy)
            print(f"kept {str(copy)!r}: {checkout_safety.WorktreeKeepReason.IN_USE.value} ({process})")

    if not paths:
        return ()
    root = root.resolve()

    def keep_root(reason: str) -> tuple[Path, ...]:
        print(f"kept, not listed: {root} ({reason})", file=sys.stderr)
        on_failure(root, SweepFailure(SweepFailureKind.ROOT_KEPT, reason))
        return ()

    try:
        protected = {folder for home in staff_home_outputs(root) for folder in (home, *home.parents)}
    except (OSError, RuntimeError, ValueError) as error:
        return keep_root(removal_guard.single_line(error))
    candidates = {resolved: path for path in paths
                  if (resolved := path.resolve()) not in protected or path in open_worktree_outputs}
    if not candidates:
        return ()

    uses = tmp_sweep.removal_process_paths(str(root) + os.sep, read_runner_uses=read_runner_uses)
    if failure := _build_process_scan_failure(uses, ignore_unreadable=ignore_unreadable):
        return keep_root(removal_guard.single_line(failure))
    assert isinstance(uses, tmp_sweep.ProcessUsesKnown)
    unread = {*uses.unreadable_process_pids, *uses.unreadable_cwd_pids, *(hidden.pid for hidden in uses.kernel_hidden)}
    if open_worktree_outputs and unread:
        pids = ", ".join(map(str, sorted(unread)))
        print(f"the process scan cannot read {len(unread)} processes, and they keep no folder: pid {pids}")
    for name, pid, how in uses.paths:
        location = Path(name)
        for parent in (location, *location.parents):
            path = candidates.pop(parent, None)
            if path is not None:
                report(path, f"pid {pid} {how} {name}")
    if sys.platform == "darwin" and candidates:
        processes = read_mac_process_table()
        for location in tuple(candidates):
            use = mac_process_table_use(processes, location)
            if isinstance(use, BuildProcessScanUnavailable):
                return keep_root(use.reason)
            if isinstance(use, TargetUse):
                report(candidates.pop(location), f"pid {use.pid} {use.how}")
    on_listed(root)
    return tuple(candidates.values())


def ignore_kept_checkout(_path: Path, _reason: checkout_safety.WorktreeKeepReason) -> None:
    """Discard a kept checkout when the caller makes no sweep notices."""


def scoped_build_units(root: Path, scope: RepositorySweep) -> Iterator[Path]:
    repository = root / scope.word
    excluded = build_folders.BUILD_ROOT_EXCEPTIONS.for_scan(removal_guard.PROTECTED_TOP.fixed)
    if (excluded(repository.name)
            or repository.name.startswith("old-") or not removal_guard.is_real_directory(repository)):
        return
    yield from (entry for entry in sorted(repository.iterdir()) if removal_guard.is_real_directory(entry))


def saved_copy_removals(units: Sequence[Path]) -> Iterator[build_folders.NumberedCopyRemovalPending]:
    for unit in units:
        if unit.name in ("main", "ci") or build_folders.is_temporary_build_folder(unit):
            continue
        try:
            numbers = build_folders.copy_numbers(unit)
        except OSError:
            continue
        for number in sorted(numbers):
            record = build_folders.numbered_copy_record(unit / str(number))
            if isinstance(record, build_folders.NumberedCopyRemovalPending):
                yield record


def _worktree_work_keep(form: build_folders.FolderForm, workspace: Path) -> checkout_safety.WorktreeKeepReason | None:
    """Keep the expired output of a worktree that Git cannot prove finished, such as one with commits outside main.

    The shared process scan checks the output itself, so this check reads no processes.
    """
    if not isinstance(form, build_folders.WorktreeOutput):
        return None
    source = workspace / form.repo / form.unit / form.short_name
    if not os.path.lexists(source / ".git"):
        return None
    return checkout_safety.checkout_keep_reason(source, read_directories=lambda: checkout_safety.ProcessDirectoriesRead(()))


def unused_cutoff(now: float) -> float:
    """Give the sweep cutoff: a folder unused since this time is old (build_folders.conf folders.unused_days)."""
    return now - conf.read_or_repository("build_folders").whole("folders.unused_days") * DAY_SECONDS


@dataclass(frozen=True)
class BuildingProgram:
    """A running program of this user that builds, and the folder where it works."""

    pid: int
    name: str
    folder: Path


@dataclass(frozen=True)
class BuildingProgramsUnread:
    """The process table did not answer, so a program can build in any worktree."""

    reason: str


type BuildingPrograms = tuple[BuildingProgram, ...] | BuildingProgramsUnread


def building_programs() -> BuildingPrograms:
    """Find each program of this user that builds. A shell or an agent session is no such program."""
    from scripts.lint import tmp_sweep

    proc = Path(tmp_sweep.PROC_DIR)
    try:
        processes = [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError as error:
        return BuildingProgramsUnread(f"cannot read the process table: {removal_guard.single_line(error)}")
    programs: list[BuildingProgram] = []
    for process in processes:
        try:
            argv = [arg.decode(errors="replace") for arg in (process / "cmdline").read_bytes().split(b"\0") if arg]
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as error:
            return BuildingProgramsUnread(
                f"cannot read the command of pid {process.name}: {removal_guard.single_line(error)}")
        runner = build_runner(argv)
        name = runner.value or os.path.basename(argv[0] if argv else "")
        if runner is BuildRunner.OTHER and name not in BUILDING_PROGRAMS:
            continue
        try:
            status = (process / "status").read_text(errors="replace").splitlines()
            if str(os.geteuid()) not in next((line.split()[1:3] for line in status if line.startswith("Uid:")), ()):
                continue
            programs.append(BuildingProgram(int(process.name), name, (process / "cwd").readlink()))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as error:
            return BuildingProgramsUnread(
                f"cannot read the work folder of {name} pid {process.name}: {removal_guard.single_line(error)}")
    return tuple(programs)


def _building_program_use(worktree: Path, programs: BuildingPrograms) -> str:
    if isinstance(programs, BuildingProgramsUnread):
        return programs.reason
    folder = worktree.resolve()
    return next((f"pid {program.pid} runs {program.name} in {program.folder}" for program in programs
                 if program.folder.is_relative_to(folder)), "")


def _is_profile_folder(entry: os.DirEntry[str]) -> bool:
    """Recognize a folder of a Cargo profile by its name, a Cargo lock or its fingerprints."""
    return entry.is_dir(follow_symlinks=False) and (entry.name in CARGO_PROFILES or any(
        os.path.lexists(os.path.join(entry.path, name)) for name in (*LOCK_NAMES, FINGERPRINT_DIR)))


def _is_target_triple(folder: os.DirEntry[str]) -> bool:
    """Recognize the output folder of a target triple. The name alone can also be the name of a person's folder."""
    if CARGO_TARGET_TRIPLE.fullmatch(folder.name) is None:
        return False
    with os.scandir(folder.path) as entries:
        return any(map(_is_profile_folder, entries))


def _is_profile_entry(entry: os.DirEntry[str]) -> bool:
    """Recognize an entry that Cargo makes directly in a profile folder. The first bytes show a compiled file."""
    if entry.name.endswith(".dSYM"):
        # On the Mac, Cargo can link this folder to the one in deps.
        return entry.is_symlink() or entry.is_dir(follow_symlinks=False)
    if entry.is_dir(follow_symlinks=False):
        return entry.name in (*HASHED_DIRS, INCREMENTAL_DIR)
    if not entry.is_file(follow_symlinks=False):
        return False
    if entry.name in LOCK_NAMES or entry.name.endswith(".d"):
        return True
    with open(entry.path, "rb") as file:
        return file.read(8).startswith(COMPILED_FILE_STARTS)


def _is_empty(entry: os.DirEntry[str]) -> bool:
    """An empty file or folder holds no work of a person. mktemp makes such files, and a killed program leaves them."""
    if entry.is_dir(follow_symlinks=False):
        return not os.listdir(entry.path)
    return entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_size == 0


def _unknown_names(folder: str, known: Callable[[os.DirEntry[str]], bool]) -> Iterator[str]:
    with os.scandir(folder) as entries:
        yield from (entry.name for entry in entries if not known(entry) and not _is_empty(entry))


def _is_tool_run(entry: os.DirEntry[str]) -> bool:
    """Recognize the folder of a tool run (build_folders.tool_folder), its lock and its lease. All three have one name."""
    name = entry.path.removesuffix(".lock").removesuffix(".lease.json")
    return os.path.isfile(f"{name}.lease.json") and (entry.path != name or entry.is_dir(follow_symlinks=False))


def _is_test_run(entry: os.DirEntry[str]) -> bool:
    """Recognize the folder of a test run and the files beside it. A killed run can leave its folder without them."""
    return TEST_RUN_NAME.fullmatch(entry.name) is not None or _is_tool_run(entry)


def _is_test_build(entry: os.DirEntry[str]) -> bool:
    """Recognize the Cargo output that a test makes in tmp. It has the tag of Cargo and only names of build tools."""
    return (entry.is_dir(follow_symlinks=False) and os.path.isfile(os.path.join(entry.path, "CACHEDIR.TAG"))
            and not unknown_output_names(Path(entry.path)))


def unknown_output_names(path: Path, *, idle: bool = False) -> tuple[str, ...]:
    """Name each entry that no build tool here makes. A person can need such an entry.

    For an unused output of an open worktree (idle), a tool run, gate-test-runs and hang-records count as unknown too.
    nate approved that removal when it kept them.

    This reads the top folder, and one level of tmp, test-runs and each Cargo profile. The other folders hold only
    results of tools, and a read of them would walk the full output.
    """
    unknown: list[str] = []
    with os.scandir(path) as entries:
        for entry in entries:
            inner: Iterable[str] = ()
            if _is_tool_run(entry):
                known = not idle
            elif entry.is_file(follow_symlinks=False):
                known = entry.name in CARGO_TARGET_FILES or entry.name == NEXTEST_HANG_WRAPPER
            elif not entry.is_dir(follow_symlinks=False):
                known = False
            elif entry.name == "target":
                # fix_return.copy_parent makes this folder.
                known = (os.listdir(entry.path) == ["package"]
                         and removal_guard.is_real_directory(Path(entry.path, "package")))
            elif entry.name == removal_guard.TEST_REPOSITORIES.parent.name:
                known = True
                inner = _unknown_names(entry.path, lambda child: (
                    child.name == removal_guard.TEST_REPOSITORIES.name and child.is_dir(follow_symlinks=False)
                    or _is_test_build(child)))
            elif entry.name in (build_folders.TEST_RUNS_NAME, build_folders.GATE_TEST_RUNS_NAME):
                known = entry.name == build_folders.TEST_RUNS_NAME or not idle
                inner = _unknown_names(entry.path, _is_test_run)
            elif _is_target_triple(entry):
                known = True
                inner = unknown_output_names(Path(entry.path), idle=idle)
            elif entry.name in CARGO_PROFILES or os.path.isfile(os.path.join(entry.path, LOCK_NAMES[0])):
                known = True
                inner = _unknown_names(entry.path, _is_profile_entry)
            else:
                known = entry.name in CARGO_TARGET_DIRS or (entry.name == HANG_RECORDS_NAME and not idle)
            unknown += [f"{entry.name}/{name}" for name in inner] if known else [entry.name]
    return tuple(sorted(unknown))


def unknown_names_keep(path: Path, *, idle: bool = False) -> str:
    """Give the reason that an output with a file or folder of a person stays."""
    try:
        names = unknown_output_names(path, idle=idle)
    except OSError as error:
        return f"cannot read the output: {removal_guard.single_line(error)}"
    if any(name.rpartition("/")[2] == ".git" for name in names):
        return removal_guard.GIT_METADATA
    return removal_guard.single_line(f"{UNKNOWN_NAMES_REASON}: {', '.join(names)}") if names else ""


def _use_mark_keep(path: Path, cutoff: float) -> str:
    try:
        mark = (path / build_folders.COPY_USE_STAMP).lstat()
    except OSError as error:
        return f"cannot read the use mark: {removal_guard.single_line(error)}"
    if not stat.S_ISREG(mark.st_mode):
        return "the use mark is not a regular file"
    return "" if mark.st_mtime <= cutoff else "a build used the output after the cutoff"


def unused_output_first_keep(path: Path, root: Path, cutoff: float, programs: BuildingPrograms) -> str:
    """Give the reason that an unused output stays, from the checks that walk no folder.

    Only the use mark gives the age.
    """
    worktrees = open_worktrees(build_folders.parse_resolved_form(path, root))
    if isinstance(worktrees, str):
        return worktrees
    if reason := _use_mark_keep(path, cutoff):
        return reason
    if os.path.lexists(build_folders.copy_keep_file(path)):
        return "a keep file protects the output"
    if reason := unknown_names_keep(path, idle=True):
        return reason
    return next(filter(None, (_building_program_use(worktree, programs) for worktree in worktrees)), "")


def unused_output_keep(path: Path, root: Path, cutoff: float, programs: BuildingPrograms, *,
                       staff_use: Callable[[Path], str], check_use: Callable[[Path], str]) -> str:
    """Give the reason that an unused output stays. The list and the removal both use this complete check.

    The caller holds the folder locks, so the use mark is current.
    """
    return unused_output_first_keep(path, root, cutoff, programs) or staff_use(path) or check_use(path)


def _person_must_judge(path: Path) -> bool:
    """Tell whether only a person can decide on this output: it has an unknown name or a lint copy, and no keep file."""
    try:
        return not os.path.lexists(build_folders.copy_keep_file(path)) and bool(
            unknown_output_names(path, idle=True) or lint_copy_keep(path))
    except OSError:
        return False


def open_worktrees(form: build_folders.ParsedFolder) -> tuple[Path, ...] | str:
    """Give the open worktrees of an output that the unused output rule accepts, or the reason that it does not.

    A folder without Git is no worktree.
    """
    names = build_folders.unused_output_worktrees(form)
    if isinstance(names, build_folders.NoUnusedOutputForm):
        return names.value
    worktrees = tuple(copy_record.worktree_root() / name for name in names)
    if any(not removal_guard.is_real_directory(worktree) or not os.path.lexists(worktree / ".git") for worktree in worktrees):
        return "no open worktree has this output"
    return worktrees


@dataclass(frozen=True)
class UnusedOutputAssessment:
    """What one assessment of unused outputs reads one time. The removal reads each fact again under the locks."""

    root: Path
    guard: removal_guard.RemovalGuard
    cutoff: float
    programs: BuildingPrograms
    protected: ProtectedOutputs | str
    queued: QueuedOutputs
    runner_uses: Mapping[str, TargetUse]

    @classmethod
    def read(cls, root: Path, guard: removal_guard.RemovalGuard, cutoff: float,
             runner_uses: Mapping[str, TargetUse]) -> UnusedOutputAssessment:
        protected = _read_fact(lambda: _protected_outputs(
            root.resolve(), staff_folders.local_folder_sources(), HomeOutputRule.OLD_OUTPUT_GOES))
        return cls(root, guard, cutoff, building_programs(), protected, queued_outputs(), runner_uses)

    def staff_use(self, path: Path) -> str:
        return _listed_output_use(path, self.protected)

    def assess(self, path: Path, plan: removal_guard.RemovalList | removal_guard.ListMode,
               on_failure: Callable[[Path, SweepFailure], None]) -> None:
        """List one output that passes each check. The checks that walk no folder come first."""
        def check(path: Path, guard: removal_guard.RemovalGuard, uses: Mapping[str, TargetUse] | None) -> str:
            return unused_output_keep(
                path, self.root, self.cutoff, self.programs, staff_use=self.staff_use,
                check_use=lambda path: form_folder_use(
                    path, guard, uses, platform=sys.platform, process_paths_checked=True,
                    check_hold=whole_folder_build_held, read_queued=lambda: self.queued))

        parts = path.relative_to(self.root).parts
        if build_folder_lock.names_verify_output(parts):
            try:
                _ = self.guard.matching_form(parts)
            except removal_guard.Refused as error:
                # The config does not name the form, or the repository is not approved. A person decides.
                print(f"kept {str(path)!r}: {removal_guard.single_line(error)}")
                self.list_for_person(path, plan)
                return
        if keep := unused_output_first_keep(path, self.root, self.cutoff, self.programs):
            print(f"kept {str(path)!r}: {keep}")
        else:
            assess_whole_folder(self.guard, path, plan, IDLE_WORKTREE_OUTPUT_REASON, self.runner_uses,
                                check_use=check, on_failure=on_failure)
        if _person_must_judge(path):
            self.list_for_person(path, plan)

    def list_for_person(self, path: Path, plan: removal_guard.RemovalList | removal_guard.ListMode) -> None:
        print(f"kept for a manual removal list: {path} (sweep, expired build folder)")
        if isinstance(plan, removal_guard.RemovalList):
            _ = plan.add_manual(removal_guard.Tool.BUILD, path, self.root, 0, "expired build folder")


@dataclass(frozen=True)
class RetiredOutputFacts:
    """What one listing of retired outputs reads one time. The removal reads each fact again under the locks."""

    root: Path
    protected: ProtectedOutputs | str
    process_paths: tmp_sweep.ProcessUsesKnown | tmp_sweep.ProcessUsesUnavailable | str
    runner_uses: Mapping[str, TargetUse] | str
    read_directories: checkout_safety.ProcessDirectoryScan

    @classmethod
    def read(cls, root: Path, folders: Sequence[Path],
             read_runner_uses: Callable[[Sequence[str]], Mapping[str, TargetUse]]) -> RetiredOutputFacts:
        from scripts.lint import tmp_sweep

        resolved = root.resolve()
        return cls(
            root,
            _read_fact(lambda: _protected_outputs(
                resolved, staff_folders.authority_published_folders(), HomeOutputRule.OUTPUT_STAYS)),
            _read_fact(lambda: tmp_sweep.removal_process_paths(str(resolved))),
            _read_fact(lambda: read_runner_uses([str(folder) for folder in folders])),
            cache(checkout_safety.process_directories),
        )

    def staff_use(self, path: Path) -> str:
        name = build_folders.PublicationName(self.root.resolve(), path.resolve())
        return (_read_fact(lambda: build_folders.publication_removal_use((name,)))
                or _listed_output_use(path, self.protected))


def _numbered_copy_directories() -> checkout_safety.ProcessDirectoriesRead | checkout_safety.ProcessDirectoriesUnreadable:
    # On Linux the shared process scan already checks the working directories.
    if sys.platform == "linux":
        return checkout_safety.ProcessDirectoriesRead(())
    return checkout_safety.process_directories()


def fixed_build_folders(root: Path) -> tuple[Path, ...]:
    """Give each per-repository build folder under root, as <repo>/<machine> for a machine with that form.

    Such a folder stays whole: the next build of its repository uses it. Only its unused parts can go.
    """
    try:
        machines = build_folders.FixedFolderRemovalRules.read_for_root(root).fixed_machines
    except (OSError, build_folders.RemovalTreeChanged, build_folders.InvalidFolderForm) as error:
        print(f"no per-repository build folders read: {removal_guard.single_line(error)}", file=sys.stderr)
        return ()
    found: list[Path] = []
    excluded = build_folders.BUILD_ROOT_EXCEPTIONS.for_scan(removal_guard.PROTECTED_TOP.fixed)
    for repo in sorted(_folder_children(root)):
        if excluded(repo.name) or repo.name.startswith("old-"):
            continue
        found.extend(repo / machine for machine in sorted(machines) if removal_guard.is_real_directory(repo / machine))
    return tuple(found)


def _folder_children(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            return [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def finished_build_folders(root: Path, plan: removal_guard.RemovalList | removal_guard.ListMode,
                           cutoff: float, *, scope: SweepScope = ALL_SWEEP_FOLDERS,
                           on_assess: Callable[[Path], None] = ignore_sweep_path,
                           on_failure: Callable[[Path, SweepFailure], None] = ignore_sweep_failure,
                           on_kept: Callable[[Path, checkout_safety.WorktreeKeepReason], None] = ignore_kept_checkout,
                           retired_names: frozenset[str] = NO_RETIRED_NAMES,
                           remove_copies: bool = False) -> FinishedBuildFolders:
    """List saved copy removals and expired folders for review, and assess finished worktree output.

    The result names the unused outputs of open worktrees and of Verify. UnusedOutputAssessment assesses them later.

    A numbered copy that fails a check gets a "kept" line. With remove_copies, a copy that passes is listed for
    removal only; it gets no manual row.
    """
    read_directories = cache(_numbered_copy_directories)

    def keeps_checkout(path: Path, locations: tuple[Path, ...]) -> bool:
        try:
            for location in locations:
                # Only a staged checkout shows a started delete; the checkout at its own path gets the Git checks.
                _ = check_numbered_checkout(path, location, on_kept, delete_started=location != path,
                                            read_directories=read_directories)
        except CopyCheckoutKept as error:
            print(f"kept {str(path)!r}: {error}")
            return True
        return False

    if isinstance(scope, AllSweepFolders):
        records = build_folders.numbered_copy_records()
        forms = tuple(build_folders.form_folders(root, removal_guard.PROTECTED_TOP))
    else:
        units = tuple(scoped_build_units(root, scope))
        records = saved_copy_removals(units)
        forms = tuple(build_folders.repository_folder_forms(root / scope.word)) if units else ()
    # A per-repository folder stays whole, so a folder in it is no worktree output. Only its parts can go.
    fixed = frozenset(fixed_build_folders(root))
    forms = tuple((path, form) for path, form in forms if path.parent not in fixed
                  and not (isinstance(form, (build_folders.WorktreeOutput, build_folders.BuildCopy))
                           and form.unit.casefold() in retired_names))
    saved: dict[Path, tuple[Path, ...]] = {}
    for record in records:
        if isinstance(record, build_folders.NumberedCopyRemovalPending):
            path = record.copy.path
            if path.parent.name.casefold() in retired_names:
                continue
            on_assess(path)
            if record.checkout_stage is None:
                saved[path] = (path,)
            elif (stage := record.checkout_stage.path_for(path)) is not None:
                saved[path] = (path, stage)
            else:
                saved[path] = ()
    saved_locations = {location for paths in saved.values() for location in paths}
    finished: list[Path] = []
    expiry_candidates: dict[Path, build_folders.FolderForm] = {}
    workspace = copy_record.worktree_root()
    for path, form in forms:
        if path in saved:
            continue
        on_assess(path)
        if path in saved_locations:
            continue
        if (isinstance(form, build_folders.WorktreeOutput)
                and build_folders.worktree_removed(form, workspace)):
            finished.append(path)
            continue
        if not isinstance(form, build_folders.CiOutput):
            expiry_candidates[path] = form
    old = build_folders.folders_with_old_use(expiry_candidates, cutoff=cutoff)
    # The Mac process list gives no work folder, so an old output there still waits for a person.
    idle = [path for path in old if sys.platform == "linux"
            and isinstance(open_worktrees(expiry_candidates[path]), tuple)]
    whole_outputs = (*finished, *idle)
    owners = TargetOwnerIndex([str(path) for path in whole_outputs])
    runner_uses: dict[str, TargetUse] = {}

    copy_locations = {location: path for path, locations in saved.items() for location in locations}
    copy_locations.update((path, path) for path in old if isinstance(expiry_candidates[path], build_folders.BuildCopy))
    unused = frozenset(unprotected_output_folders(
        (*old, *finished, *sorted(saved_locations)), root, report_use=frozenset(whole_outputs),
        report_checkouts=copy_locations, open_worktree_outputs=frozenset(idle), ignore_unreadable=True,
        read_runner_uses=partial(_record_runner_use, owners, runner_uses) if whole_outputs else None,
        on_failure=on_failure, on_listed=on_assess,
    ))
    copy_paths: set[Path] = set()
    for path, locations in saved.items():
        if (locations and unused.issuperset(locations)
                and not keeps_checkout(path, tuple(location for location in locations if os.path.lexists(location)))):
            copy_paths.add(path)
            list_copy(plan, path, root, "saved numbered copy removal", remove=remove_copies)
    finished = [path for path in finished if path in unused]
    idle = [path for path in idle if path in unused]
    for path in old:
        if path not in unused or path in idle:
            continue
        if (reason := _worktree_work_keep(expiry_candidates[path], workspace)) is not None:
            print(f"kept {str(path)!r}: {reason.value}")
            continue
        if isinstance(expiry_candidates[path], build_folders.BuildCopy):
            if keeps_checkout(path, (path,)):
                continue
            copy_paths.add(path)
            if remove_copies:
                list_copy(plan, path, root, "expired build folder", remove=True)
                continue
        print(f"kept for a manual removal list: {path} (sweep, expired build folder)")
        if isinstance(plan, removal_guard.RemovalList):
            _ = plan.add_manual(removal_guard.Tool.BUILD, path, root, 0, "expired build folder")
    if finished:
        try:
            guard = removal_guard.read()
        except removal_guard.Refused as error:
            detail = removal_guard.single_line(error)
            print(f"kept {len(finished)} finished build folders: {detail}")
            for path in finished:
                on_failure(path, SweepFailure(SweepFailureKind.GUARD_REFUSAL, detail))
        else:
            check_use = partial(
                form_folder_use, platform=sys.platform, process_paths_checked=True, check_hold=whole_folder_build_held,
            )
            for path in finished:
                assess_whole_folder(
                    guard, path, plan, FINISHED_REASON, runner_uses, check_use=check_use, on_failure=on_failure,
                )
    whole = {*finished, *copy_paths, *saved, *saved_locations}
    # A Verify output goes whole, with the approval of idle-worktree-output. No parts rule applies to it.
    kept = tuple(path for path, _ in forms
                 if path not in whole and path.parent.name != build_folder_lock.VERIFY_UNIT)
    return FinishedBuildFolders(tuple(finished), tuple(FinishedNumberedCopy(path) for path in sorted(copy_paths)),
                                tuple(idle), kept, runner_uses)


def list_copy(plan: removal_guard.RemovalList | removal_guard.ListMode, path: Path, root: Path, reason: str, *,
              remove: bool) -> None:
    """Print one verdict for a numbered copy: listed for removal, or kept for a manual removal list."""
    if remove:
        print(f"listed for removal: {path} (sweep, {reason})")
        return
    print(f"kept for a manual removal list: {path} (sweep, {reason})")
    if isinstance(plan, removal_guard.RemovalList):
        _ = plan.add_manual(removal_guard.Tool.BUILD, path, root, 0, reason)


def assess_finished_numbered_copy(row: FinishedNumberedCopy, on_failure: Callable[[Path, SweepFailure], None]) -> None:
    """Report a guard refusal of the copy. Do not search for Git borrowers and remove nothing."""
    try:
        build_copies.assess_unused_build_folder(row.path)
    except build_copies.BuildFolderGuardRefusal as error:
        on_failure(row.path, SweepFailure(SweepFailureKind.GUARD_REFUSAL, removal_guard.single_line(error)))
    except build_copies.BuildFolderInUse:
        pass


class CopyCheckoutKept(build_copies.BuildFolderInUse):
    """The sweep cannot prove the copy checkout is safe to remove."""


# Notify a person about unsaved files, unshared commits or a change to HEAD during the check.
PERSON_KEEP_REASONS = frozenset({
    checkout_safety.WorktreeKeepReason.DIRTY,
    checkout_safety.WorktreeKeepReason.AWAITING_MAIN,
    checkout_safety.WorktreeKeepReason.IGNORED_FILES,
    checkout_safety.WorktreeKeepReason.OWN_COMMITS,
})


def check_numbered_checkout(path: Path, location: Path,
                            on_kept: Callable[[Path, checkout_safety.WorktreeKeepReason], None], *, delete_started: bool,
                            read_directories: checkout_safety.ProcessDirectoryScan | None = None,
                            retired: bool = False, not_needed: Collection[str] = (),
                            on_commit: Callable[[checkout_safety.OwnCommit], None] | None = None,
                            ) -> checkout_safety.CheckedRetiredHead | None:
    """Keep a copy checkout that holds a lint copy, or that Git or the process scan cannot prove safe to remove.

    A started delete renamed the checkout to its stage and can have deleted files in it.
    So a staged checkout gets only the process check. A saved removal with no started delete gets every check,
    because the checkout can have changed since.
    Ordinary removal checks HEAD and the reflog together. The owner can discard commits with not_needed.
    on_commit gets each commit that still keeps the copy.
    """
    read = read_directories or (checkout_safety.process_directories if retired else _numbered_copy_directories)
    if delete_started:
        reason = checkout_safety.checkout_use_reason(location, read_directories=read)
    else:
        reason = checkout_safety.inspect_checkout(
            location, read_directories=read, generated=("target/", build_folders.COPY_USE_STAMP), retired=retired,
            reflog=checkout_safety.ReflogCheck(frozenset(not_needed)))
        if isinstance(reason, checkout_safety.OwnCommits):
            kept = checkout_safety.WorktreeKeepReason.OWN_COMMITS
            on_kept(path, kept)
            for commit in reason.commits:
                if on_commit is not None:
                    on_commit(commit)
            if reason.unknown:
                raise CopyCheckoutKept("--not-needed names a commit that is not in the list of this copy: "
                                       + ", ".join(reason.unknown))
            hashes = ", ".join(commit.commit[:12] for commit in reason.commits)
            raise CopyCheckoutKept(f"{kept.value}: {hashes}; owner: {path.parent.name}; put each commit on a branch, "
                                   + "or name its full hash with copies.py remove --copy PATH --not-needed")
        if not isinstance(reason, checkout_safety.WorktreeKeepReason):
            if copy := checkout_lint_copy_keep(location):
                raise CopyCheckoutKept(copy)
            target = location / "target"
            try:
                mode = target.lstat().st_mode
            except FileNotFoundError:
                pass
            except OSError as error:
                raise CopyCheckoutKept(f"cannot inspect target: {removal_guard.single_line(error)}") from error
            else:
                if not stat.S_ISLNK(mode) and (unknown := unknown_names_keep(target)):
                    raise CopyCheckoutKept(unknown)
        if isinstance(reason, checkout_safety.CheckedRetiredHead):
            return reason
    if reason is not None:
        if reason in PERSON_KEEP_REASONS or (retired and reason is not checkout_safety.WorktreeKeepReason.IN_USE):
            on_kept(path, reason)
        raise CopyCheckoutKept(reason.value)
    return None


def remove_finished_numbered_copy(row: FinishedNumberedCopy, *, cutoff: float | Literal["any age"],
                                  on_failure: Callable[[Path, SweepFailure], None] = ignore_sweep_failure,
                                  on_kept: Callable[[Path, checkout_safety.WorktreeKeepReason], None]
                                  = ignore_kept_checkout,
                                  require_saved: Callable[[checkout_safety.CheckedRetiredHead], None] | None = None,
                                  require_retirement: Callable[[], None] | None = None) -> int:
    """Use the numbered copy claim to check a listed copy again before removal."""
    path = str(row.path)
    checkout_present = os.path.lexists(row.path)
    size = 0

    def check_checkout(location: Path, *, delete_started: bool) -> None:
        head = check_numbered_checkout(row.path, location, on_kept, delete_started=delete_started,
                                       retired=require_saved is not None)
        if require_saved is not None and head is not None and head.outside_main:
            require_saved(head)
            current = check_numbered_checkout(row.path, location, on_kept, delete_started=False, retired=True)
            if current is None or current.commit != head.commit or current.repository != head.repository:
                reason = checkout_safety.WorktreeKeepReason.HEAD_CHANGED
                on_kept(row.path, reason)
                raise CopyCheckoutKept(reason.value)

    try:
        size = _folder_file_bytes(path)
        if require_retirement is None:
            _ = build_copies.remove_numbered_copy(row.path, unused_before=cutoff, check_checkout=check_checkout,
                                                  caller_records=True)
        else:
            _ = build_copies.remove_numbered_copy(row.path, unused_before=cutoff,
                                                  require_owner=lambda fields: require_retirement(),
                                                  check_checkout=check_checkout, caller_records=True)
    except (build_copies.CopyNoLongerExpired, CopyCheckoutKept) as error:
        print(f"kept {path!r}: {error}")
        return 0
    except (build_copies.BuildFolderInUse, build_copies.CopyGitFailure, OSError, ValueError,
            subprocess.SubprocessError) as error:
        detail = removal_guard.single_line(error)
        prefix = "kept Git entry for" if isinstance(error, build_copies.CopyGitFailure) else "kept"
        print(f"{prefix} {path!r}: {detail}")
        if isinstance(error, build_copies.BuildFolderGuardRefusal):
            on_failure(row.path, SweepFailure(SweepFailureKind.GUARD_REFUSAL, detail))
        elif not isinstance(error, build_copies.BuildFolderInUse):
            on_failure(row.path, SweepFailure(SweepFailureKind.INCOMPLETE_REMOVAL, detail))
        if checkout_present and not os.path.lexists(row.path) and isinstance(
                build_folders.numbered_copy_record(row.path), build_folders.NumberedCopyRemovalPending):
            _ = record_sweep_removal(path, "copy release", size, "whole", time.time())
        return 1
    print(f"removed numbered copy {path!r}")
    return 0 if record_sweep_removal(path, "copy release", size, "whole", time.time()) else 1
