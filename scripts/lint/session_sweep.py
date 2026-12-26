"""The session root in the one unused-folder sweep (List 2828, the producer's rule set m2196).

A session folder is <session root>/<folder> (scripts/lib/session_folder.py). The sweep does not read a dot name,
claude-<uid> (tmp_sweep) or run (unit_runs). An unreadable folder is skipped.

Rule A keeps a folder if a source names it or a path below it.
Rule B checks only paths at or below each clone target.
A recorded session ID in a path or a reference read fault keeps both the folder and its targets.

Rule A: an ended session folder goes whole. The session ended when all of these hold:
1. No process holds the folder lock.
2. The folder record in .holds is readable and older than build_folders.conf folders.unused_days.
3. No staff row has the record owner's id or the record session as its id or current session. An open pass
   belongs to a worker, which has a staff row.
4. The recorded session does not run. Unknown counts as running.
5. No process of this user uses a path in the folder. Session folders belong to this user. As on /build, the scan
   reads only this user's processes, and a process that it cannot read does not count (nate, Dec 14).
6. Each Git repository has a clean work tree, no stash, and all own commits on a main branch.
   Use each remote's main, or master if that remote has no main. For a file remote, read the source branch.
   A bare repository or a link at .git or HEAD keeps the folder.
7. No loose regular file exists at any depth. Skip links. Exempt tracked files and listed Git metadata.
   A folder with a valid CACHEDIR.TAG exempts its files. The first line must be the standard signature.
   A cache exemption stops at a repository root. Git metadata directories ignore cache exemptions.
   A bad tag keeps the folder. A Git ignored file also keeps the folder outside a valid cache.
   An unreadable folder stays. Exempt the lock file and the lease file of a saved copy, by their exact names beside
   the copy, when no process holds the lock (nate, Dec 23, List 6062). The removal holds that lock.
   Exempt also the record files that the copy tool wrote in the copy, when the records agree, and its empty lock file
   .git/.claude-busy when no process holds it. The removal holds that lock too.
8. No repository outside the folder uses its Git objects. A borrower check that cannot read each candidate keeps the folder.

Rule B: in each other folder, only an old Cargo target of a clone goes, by the finished-build-folder rule.
A clone is a folder one to removal_guard.SESSION_CLONE_DEPTH levels down that holds .git and Cargo.toml.
Its target holds CACHEDIR.TAG. The target goes when no process uses the clone (rule 5 scan), no Cargo lock in it is held,
and its last use is older than folders.unused_days. The last use is the newest mtime in the target or of its use
stamp (finished_output.form_last_used, as on /build). No rule reads ctime. Large files and other output stay.

Session rows stay report rows until the session proof record exists, as the Mac rows wait for the macOS
sandbox proof (scripts/lib/removal_proof.py). Run `removal_proof.py prove session <list> <list> <list>` after the
tests are on main and three report runs in a row passed. With the record and
removal.mode=remove, removal holds the folder lock, checks each rule again, and removes through
removal_guard.check_session.
"""
from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from scripts.lib import build_folder_lock, build_folders, conf, copy_record, finished_output, git_files, removal_guard, removal_proof, scratch, session_folder
from scripts.lint import scratch_references, tmp_sweep
from scripts.message import session_records
from scripts.production import staff

ENDED_REASON = "ended session folder"
TARGET_REASON = "old session clone target"
SESSION_RULE = removal_proof.RemovalProof("session", "session-removal-proof.json", frozenset({ENDED_REASON, TARGET_REASON}))
RECENT = "it was written within folders.unused_days"
CARGO_TAG = "CACHEDIR.TAG"
GIT = ".git"
GIT_METADATA_FILES = frozenset({
    "HEAD", "config", "description", "index", "packed-refs", "FETCH_HEAD",
    "ORIG_HEAD", "COMMIT_EDITMSG", "shallow", "info/exclude", "info/refs",
})
GIT_METADATA_TREES = frozenset({"objects", "refs", "logs"})


class SessionKeepReason(Enum):
    NO_RECORD = "the session folder record is absent or cannot be read"
    FOLDER_HELD = "a session holds the folder lock"
    RECENT_RECORD = "the session started within folders.unused_days"
    STAFF_OWNER = "a staff row owns the folder"
    STAFF_UNREADABLE = "the staff record cannot be read"
    SESSION_RUNS = "its session runs, or the session state cannot be read"
    IN_USE = "a process uses it"
    GIT_WORK = "it holds unsaved Git work, or Git cannot read it"
    LOOSE_FILE = "it holds a loose file"


@dataclass(frozen=True)
class SessionTarget:
    folder: Path
    clone: Path
    path: Path


@dataclass(frozen=True)
class SessionRows:
    """The listed ended folders (rule A) and old clone targets (rule B)."""

    folders: list[Path] = field(default_factory=list)
    targets: list[SessionTarget] = field(default_factory=list)


@dataclass(frozen=True)
class Removed:
    size: int


@dataclass(frozen=True)
class SessionOwners:
    """The facts that rules 2 to 4 read, read once per sweep."""

    members: frozenset[str] | SessionKeepReason
    registry: session_records.RegistryRead | None

    @staticmethod
    def read() -> SessionOwners:
        try:
            # A worker folder can keep its launch id as owner when its staff publication failed (List 2828),
            # so a row's current session also owns a folder.
            members: frozenset[str] | SessionKeepReason = frozenset(
                str(value) for row in staff.snapshot().all_rows for value in (row.id, row.current_session))
        except staff.StaffAbsent:
            members = frozenset()
        except (OSError, ValueError, staff.StaffRefused, staff.StaffUnreadable):
            members = SessionKeepReason.STAFF_UNREADABLE
        try:
            registry: session_records.RegistryRead | None = session_records.read_registry()
        except (OSError, ValueError, TimeoutError):
            registry = None
        return SessionOwners(members, registry)

    def keep(self, folder: Path, cutoff: float) -> SessionKeepReason | None:
        """Why the folder's session has not ended by rules 2 to 4."""
        record = session_folder.read_record(folder)
        started = record_time(folder)
        if record is None or started is None:
            return SessionKeepReason.NO_RECORD
        if started >= cutoff:
            return SessionKeepReason.RECENT_RECORD
        if isinstance(self.members, SessionKeepReason):
            return self.members
        if record["owner"] in self.members or record["session_id"] in self.members:
            return SessionKeepReason.STAFF_OWNER
        if self.registry is None:
            return SessionKeepReason.SESSION_RUNS
        liveness = session_records.session_liveness(record["session_id"], self.registry)
        return None if isinstance(liveness, session_records.SessionNotLive) else SessionKeepReason.SESSION_RUNS


def record_time(folder: Path) -> float | None:
    """The mtime of the folder record. The launcher writes it when a session starts in the folder."""
    for path in (session_folder.record_path(folder), folder / session_folder.LEGACY_RECORD):
        try:
            return path.lstat().st_mtime
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return None


def session_root() -> Path | None:
    try:
        root = session_folder.configured_root()
    except conf.Unusable as error:
        print(f"kept every session folder: {removal_guard.single_line(error)}")
        return None
    return root if removal_guard.is_real_directory(root) else None


def session_folders(root: Path) -> list[Path]:
    return [folder for folder in sorted(root.iterdir())
            if removal_guard.SessionForm.FOLDER.fits((folder.name,)) and removal_guard.is_real_directory(folder)]


def clone_targets(folder: Path) -> Iterator[SessionTarget]:
    """Each Cargo target of a clone in the folder. A link or an unreadable folder is not read."""
    frontier = [(folder, 0)]
    while frontier:
        path, depth = frontier.pop()
        if depth and (path / GIT).exists() and (path / "Cargo.toml").is_file():
            target = path / removal_guard.SESSION_TARGET
            if removal_guard.is_real_directory(target) and (target / CARGO_TAG).is_file():
                yield SessionTarget(folder, path, target)
            continue
        if depth == removal_guard.SESSION_CLONE_DEPTH:
            continue
        try:
            with os.scandir(path) as entries:
                children = sorted(Path(entry.path) for entry in entries
                                  if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."))
        except OSError:
            continue
        frontier.extend((child, depth + 1) for child in reversed(children))


def target_age(path: Path, cutoff: float) -> str | int:
    """The disk size of the target, or why it stays by its last use. Links are not followed."""
    if finished_output.form_last_used(path, 0.0) >= cutoff:
        return RECENT
    total = 0
    seen: set[tuple[int, int]] = set()
    frontier = [str(path)]
    try:
        while frontier:
            with os.scandir(frontier.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if info.st_mtime >= cutoff:
                        return RECENT
                    if stat.S_ISDIR(info.st_mode):
                        frontier.append(entry.path)
                    elif (info.st_dev, info.st_ino) not in seen:
                        seen.add((info.st_dev, info.st_ino))
                        total += info.st_blocks * 512
    except OSError:
        return tmp_sweep.UNREADABLE
    return total


def signed_cache(directory: int) -> bool:
    """Read a regular tag without following a link. Require the exact first line."""
    signature = scratch.CACHE_TAG_SIGNATURE.encode("ascii")
    fd = os.open(CARGO_TAG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as tag:
        return (stat.S_ISREG(os.fstat(tag.fileno()).st_mode)
                and tag.readline(len(signature) + 1) in (signature, signature + b"\n"))


@dataclass(frozen=True)
class SavedRepoFiles:
    tracked: set[Path]
    checkout: git_files.Checkout


def refuse_git_link(path: Path) -> None:
    raise git_files.UnreadableGitFiles(path, "a link in a Git path")


def saved_repo_files(repo: Path, removal_folder: Path) -> SavedRepoFiles | tmp_sweep.GitWork:
    """Give the tracked files and metadata paths of a saved repository."""
    try:
        checkout = git_files.at(repo, on_link=refuse_git_link)
        work = tmp_sweep.repo_git_work(repo, removal_folder)
        if work is not tmp_sweep.GitWork.SAVED:
            return work
        names = tmp_sweep.checked_git(repo, "ls-files", "--cached", "-z")
        return SavedRepoFiles({repo / name for name in names.split("\0") if name}, checkout)
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        return tmp_sweep.GitWork.UNREADABLE


@dataclass(frozen=True)
class SessionDirectory:
    path: Path
    descriptor: int
    entries: dict[str, os.stat_result]


def session_directories(path: Path, *, parent: int | None = None) -> Generator[SessionDirectory]:
    """Read each directory through its open parent. Skip links."""
    name = path if parent is None else path.name
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        with os.scandir(fd) as entries:
            children = {entry.name: entry.stat(follow_symlinks=False) for entry in entries}
        yield SessionDirectory(path, fd, children)
        for child, info in children.items():
            if stat.S_ISDIR(info.st_mode):
                yield from session_directories(path / child, parent=fd)
    finally:
        os.close(fd)


@dataclass
class SavedSessionGit:
    tracked: set[Path] = field(default_factory=set)
    markers: set[Path] = field(default_factory=set)
    metadata_dirs: set[Path] = field(default_factory=set)
    # The lock, lease and busy files of free copies. The sweep holds the locks before it checks the work of a copy.
    copy_files: set[Path] = field(default_factory=set)

    def add(self, directory: Path, saved: SavedRepoFiles) -> None:
        self.tracked.update(saved.tracked)
        self.markers.add(directory / GIT)
        self.metadata_dirs.update((saved.checkout.git_dir, saved.checkout.common_dir))

    def exempts(self, path: Path, *, cached: bool) -> bool:
        """Exempt only tracked files, Git markers, the files of held copy locks and the listed Git metadata."""
        if path in self.copy_files:
            return True
        for directory in path.parents:
            if directory not in self.metadata_dirs:
                continue
            relative = path.relative_to(directory)
            return (relative.as_posix() in GIT_METADATA_FILES
                    or len(relative.parts) > 1 and relative.parts[0] in GIT_METADATA_TREES
                    or relative.parent == Path("hooks") and relative.name.endswith(".sample"))
        return cached or path in self.tracked or path in self.markers


def free_copy_files(directory: SessionDirectory, held: ExitStack) -> frozenset[Path]:
    """The lock and the lease file that the copy tool wrote beside each copy. The stack holds each lock."""
    files: set[Path] = set()
    for name, info in directory.entries.items():
        copy = directory.path / name.removesuffix(".lock")
        folder = directory.entries.get(copy.name)
        if copy.name == name or folder is None or not stat.S_ISDIR(folder.st_mode) or not os.path.lexists(copy / GIT):
            continue
        if not build_folder_lock.is_marked_lock(name, directory.descriptor, info):
            continue
        lease = held.enter_context(build_folders.folder_removal_lease(copy, wait=False))
        if not isinstance(lease, build_folders.HeldFolderRemovalLease):
            continue
        try:
            _ = build_folders.gate_folder_lease_fields(copy, copy.parent)
        except (OSError, ValueError):
            continue
        files.update(directory.path / file for file in lease.sidecar_identities())
    return frozenset(files)


def free_busy_file(copy: Path, held: ExitStack) -> frozenset[Path]:
    """The empty lock file in the Git folder of a copy that nobody uses. The stack holds that lock."""
    mark = copy / GIT / scratch.BUSY
    try:
        before = mark.lstat()
        free = stat.S_ISREG(before.st_mode) and held.enter_context(scratch.busy_locks(copy, create=False))
        return frozenset((mark,)) if free and mark.lstat().st_size == 0 else frozenset()
    except (FileNotFoundError, NotADirectoryError):
        return frozenset()


def recorded_copy_files(directory: SessionDirectory, git: SavedSessionGit) -> tuple[str, ...]:
    """The record files that the copy tool wrote in a saved copy, when its records agree."""
    if directory.path / GIT not in git.markers:
        return ()
    record = copy_record.read_record(directory.path / copy_record.RECORD)
    return scratch.copy_record_files(directory.path, record) if isinstance(record, copy_record.Registered) else ()


def loose_file_reason(path: Path) -> str:
    return f"{SessionKeepReason.LOOSE_FILE.value} ({removal_guard.single_line(str(path))})"


def folder_size_or_loose_file(folder: Path, git: SavedSessionGit) -> str | int:
    seen: set[tuple[int, int]] = set()
    caches: set[Path] = set()
    total = 0
    with closing(session_directories(folder)) as directories:
        for directory in directories:
            path = directory.path
            repository = path / GIT in git.markers
            cached = not repository and path.parent in caches
            tag = directory.entries.get(CARGO_TAG)
            if tag is not None and stat.S_ISREG(tag.st_mode):
                if not signed_cache(directory.descriptor):
                    return loose_file_reason(path / CARGO_TAG)
                cached = not repository
            if cached:
                caches.add(path)
            records = recorded_copy_files(directory, git)
            for name, info in directory.entries.items():
                if stat.S_ISDIR(info.st_mode):
                    continue
                if (stat.S_ISREG(info.st_mode) and name not in records
                        and not git.exempts(path / name, cached=cached)):
                    return loose_file_reason(path / name)
                identity = info.st_dev, info.st_ino
                if identity not in seen:
                    seen.add(identity)
                    total += info.st_blocks * 512
    return total


def ended_folder_contents(folder: Path, held: ExitStack) -> str | int:
    """Apply rules 6 and 7 to session storage. The stack takes the locks of a copy before the check of its work."""
    git = SavedSessionGit()
    possible_bare: list[Path] = []
    has_entries = False
    try:
        # Find each Git directory before checking any file in it. A .git file can name a sibling.
        with closing(session_directories(folder)) as directories:
            for directory in directories:
                here, entries = directory.path, directory.entries
                has_entries |= any(not stat.S_ISDIR(entry.st_mode) for entry in entries.values())
                git.copy_files.update(free_copy_files(directory, held))
                if GIT in entries:
                    mode = entries[GIT].st_mode
                    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        return f"{SessionKeepReason.GIT_WORK.value} ({here})"
                    git.copy_files.update(free_busy_file(here, held))
                    saved = saved_repo_files(here, folder)
                    if isinstance(saved, tmp_sweep.GitWork):
                        return f"{SessionKeepReason.GIT_WORK.value} ({here})"
                    git.add(here, saved)
                if {"head", "objects", "refs"} <= {name.casefold() for name in entries}:
                    possible_bare.append(here)
        for here in possible_bare:
            if here not in git.metadata_dirs:
                return f"{SessionKeepReason.GIT_WORK.value} (a bare repository at {here})"
        return folder_size_or_loose_file(folder, git) if has_entries else 0
    except (OSError, RecursionError, git_files.GitFilesError):
        return tmp_sweep.UNREADABLE


def ended_folder(folder: Path, owners: SessionOwners, uses: tmp_sweep.ProcessUsesKnown, cutoff: float) -> str | int:
    """The size of an ended folder by rule A, or why it stays."""
    try:
        with session_folder.ended_folder_hold(folder) as free:
            reason = owners.keep(folder, cutoff) if free else SessionKeepReason.FOLDER_HELD
    except OSError as error:
        return removal_guard.single_line(error)
    if reason is not None:
        return reason.value
    if use := finished_output.path_use(uses, folder):
        return f"{SessionKeepReason.IN_USE.value} ({use})"
    with ExitStack() as held:
        size = ended_folder_contents(folder, held)
    return scratch.borrower_reason(folder) or size if isinstance(size, int) else size


def old_target(row: SessionTarget, cutoff: float, use: str) -> str | int:
    """The size of an old clone target by rule B, or why it stays. Hold the Cargo locks while it is read."""
    if use:
        return f"{SessionKeepReason.IN_USE.value} ({use})"
    with ExitStack() as held:
        try:
            locks = finished_output.hold_idle_target(row.path, held)
        except OSError as error:
            return removal_guard.single_line(error)
        return locks if isinstance(locks, str) else target_age(row.path, cutoff)


def _reference_reason(folder: Path, path: Path, references: scratch_references.References) -> str:
    if reason := references.path_reason(path):
        return reason
    record = session_folder.read_record(folder)
    return references.keep_reason(record["session_id"].lower()) if record else ""


def session_rows(plan: removal_guard.RemovalList | removal_guard.ListMode, cutoff: float) -> SessionRows:
    """List each ended session folder and each other old clone target, and print why each other one stays."""
    rows = SessionRows()
    root = session_root()
    if root is None:
        return rows
    folders = session_folders(root)
    if not folders:
        return rows
    uses = finished_output.user_process_uses(str(root) + os.sep)
    if isinstance(uses, str):
        print(f"kept every session folder: {uses}")
        return rows
    owners = SessionOwners.read()
    references = scratch_references.read()
    for folder in folders:
        ended = _reference_reason(folder, folder, references) or ended_folder(folder, owners, uses, cutoff)
        if isinstance(ended, int):
            rows.folders.append(folder)
            print(f"kept for a manual removal list: {folder} (sweep, {ENDED_REASON})")
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, folder, folder, ended, ENDED_REASON)
            continue
        print(f"kept {folder}: {ended}")
        for row in clone_targets(folder):
            old = (_reference_reason(folder, row.path, references)
                   or old_target(row, cutoff, finished_output.path_use(uses, row.clone)))
            if isinstance(old, str):
                print(f"kept {row.path}: {old}")
                continue
            rows.targets.append(row)
            print(f"kept for a manual removal list: {row.path} (sweep, {TARGET_REASON})")
            if isinstance(plan, removal_guard.RemovalList):
                _ = plan.add_manual(removal_guard.Tool.BUILD, row.path, row.path, old, TARGET_REASON)
    return rows


def removal_guard_for(path: Path) -> removal_guard.RemovalGuard | str:
    root = session_root()
    if root is None or not path.is_relative_to(root):
        return "the session root changed"
    return removal_guard.read_session_root(root)


def remove_ended_folder(folder: Path, cutoff: float) -> Removed | str:
    """Check rule A again under the folder lock, then remove the whole folder. Return why it stays."""
    guard = removal_guard_for(folder)
    if isinstance(guard, str):
        return guard
    with ExitStack() as held, session_folder.ended_folder_hold(folder, create=True) as free:
        if not free:
            return SessionKeepReason.FOLDER_HELD.value
        if (reason := SessionOwners.read().keep(folder, cutoff)) is not None:
            return reason.value
        if use := finished_output.live_use(folder):
            return f"{SessionKeepReason.IN_USE.value} ({use})"
        size = ended_folder_contents(folder, held)
        if isinstance(size, str):
            return size
        if reason := scratch.borrower_reason(folder):
            return reason
        if named := _reference_reason(folder, folder, scratch_references.read()):
            return named
        with guard.check_session(folder, removal_guard.SessionForm.FOLDER) as checked:
            removal_guard.remove_session_folder(checked)
    return Removed(size)


def remove_old_target(row: SessionTarget, cutoff: float) -> Removed | str:
    """Check rule B again under the Cargo locks, then remove the target. Return why it stays."""
    guard = removal_guard_for(row.path)
    if isinstance(guard, str):
        return guard
    with ExitStack() as held:
        locks = finished_output.hold_idle_target(row.path, held)
        if isinstance(locks, str):
            return locks
        if use := finished_output.live_use(row.clone):
            return f"{SessionKeepReason.IN_USE.value} ({use})"
        size = target_age(row.path, cutoff)
        if isinstance(size, str):
            return size
        if named := _reference_reason(row.folder, row.path, scratch_references.read()):
            return named
        with guard.check_session(row.path, removal_guard.SessionForm.TARGET) as checked:
            removal_guard.remove(checked)
    return Removed(size)
