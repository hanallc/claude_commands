"""One folder per Claude session in the session root, named for the session's shown name.

The session root is build_folders.conf roots.session (/session on natedev, ~/session on the Mac).
The session's TMPDIR is `unit/tmp` in its folder (List 5699). It holds the Claude Code scratchpad (claude-<uid>),
the tool folders and other temporary files. A session that started before keeps its TMPDIR in the session folder itself.
Scratch folders (scripts/lib/scratch.py) are in the session folder.
A unit has its run folder in `unit` and its work folders beside it. Older run folders are in `run`. The folder name is the staff member's name (`verify`, `builds`);
a worker adds its unit (`demo-impl`); a session with no staff row takes its working folder's name.
A name gets `-2`, `-3` and so on when the plain name is in use or belongs to another staff member.

The same staff member can reuse its folder for a new conversation. This keeps the unit's run folder in place.
The record in `.holds` names the owner and the latest session ID. The index links a session ID to a folder name.
The launcher checks the folder record before it uses an index link.

The launcher sets TMPDIR and CLAUDE_SESSION_FOLDER before Claude Code starts.
The lock stays in `.holds` when a session folder is removed. Staff admission protects background workers.
The SessionStart hook records the session ID for that folder.

When Claude starts without these variables, the SessionStart hook takes a folder by the same rules (`start_variables`).
That Claude process holds no lock, so the session registry keeps its folder from other sessions.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import pwd
import re
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.production.development_roles import base_kind
from scripts.lib import atomic_file, conf, folder_publication

if TYPE_CHECKING:
    from scripts.message import session_records
    from scripts.production import staff

ROOT_ENV = "SESSION_TEMP_ROOT"
# Cleanup, the session move and the guard still read the former root. No code makes a folder there.
# Tests point it elsewhere.
FORMER_ROOT_ENV = "SESSION_FORMER_ROOT"
FORMER_ROOT = Path("/tmp/claude/session")
# Set by a launcher to the folder name it made; read by the session-start hook.
FOLDER_ENV = "CLAUDE_SESSION_FOLDER"
# Marks a short helper session. Its caller makes and removes its temporary folder.
HELPER_ENV = "CLAUDE_HELPER_SESSION"
LEGACY_RECORD = ".session.json"
LEGACY_RECORDS_MOVED = ".legacy-records-synced"
INDEX = ".id"
LOCK = ".lock"
HOLDS = ".holds"
# The run root in a session folder (scripts/lib/unit_runs.py); no other folder takes this name.
RUN = "run"
# The run folder of a unit that has no run level; its work folders are beside it.
UNIT = "unit"
# The temporary folder in a run folder. Each session has one in its `unit` folder.
TEMP = "tmp"
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Member:
    """The staff member that owns a session folder."""

    id: str
    name: str


class FolderRecord(TypedDict):
    owner: str
    session_id: str
    staff_owner: NotRequired[Literal[True]]


class FolderOwner(Enum):
    LOOK_UP_SESSION = "look up the session's staff member"
    UNSTAFFED = "use the working folder"


@dataclass(frozen=True)
class ClaudeLaunch:
    """The arguments and folder identity for one Claude launch."""

    arguments: list[str]
    session_id: str


def configured_root(environment: Mapping[str, str] = os.environ) -> Path:
    """The session root from the environment or build_folders.conf, not yet checked."""
    from_environment = environment.get(ROOT_ENV) or os.environ.get(ROOT_ENV)
    if from_environment:
        return Path(from_environment)
    return Path(conf.read_or_repository("build_folders").text("roots.session")).expanduser()


def session_root(environment: Mapping[str, str] = os.environ) -> Path | None:
    """The session root when it can take folders, else None."""
    root = configured_root(environment)
    return root if root.is_dir() and os.access(root, os.W_OK | os.X_OK) else None


def temp_folder(folder: Path) -> Path:
    """The folder for the temporary files of a session."""
    return folder / UNIT / TEMP


def make_temp_folder(folder: Path) -> Path:
    """Make the folder for temporary files and return it."""
    temporary = temp_folder(folder)
    for path in (temporary.parent, temporary):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise OSError(f"{path}: a session temporary folder must not be a link")
    return temporary


def scratch_trees(name: str) -> Iterator[Path]:
    """The Claude Code scratch tree of each session, in its temporary folder or in the folder itself."""
    for folder in configured_root().glob("[!.]*"):
        if not folder.is_symlink():
            yield from (tree for parent in (temp_folder(folder), folder) if (tree := parent / name).is_dir())


def in_session_folder(path: Path) -> bool:
    """Check whether the path is a direct child of a session folder or of its temporary folder."""
    root = session_root()
    if root is None:
        return False
    folder = path.parent
    return folder.parent == root or (folder.parent.parent.parent == root and folder == temp_folder(folder.parent.parent))


def is_unit_folder(path: Path) -> bool:
    """Check whether the path is the run folder of a unit that has no run level.

    The session root is read only in a closed copy, so this check does not require a writable root.
    """
    return path.name == UNIT and path.parent.parent == configured_root()


def copy_layer(run: Path) -> Path:
    """The folder of a run that a closed copy can change. The phase folders of a `unit` run are beside it."""
    return run.parent if run.name == UNIT else run


def live_root() -> Path | None:
    """The live session root.

    The repository configuration gives the root, so the private session root of a test does not change the answer.
    """
    settings = conf.repository_root() / "config/build_folders.conf"
    if not settings.is_file():
        return None
    configured = conf.read(settings).text("roots.session")
    if configured.startswith("~/"):
        configured = pwd.getpwuid(os.getuid()).pw_dir + configured[1:]
    return Path(configured).resolve()


def live_run(path: Path) -> Path | None:
    """The live run folder that holds the path. The temporary folder of a run is not a part of it."""
    root = live_root()
    resolved = path.resolve()
    if root is None or not resolved.is_relative_to(root):
        return None
    parts = resolved.relative_to(root).parts
    length = {UNIT: 2, RUN: 3}.get(parts[1], 0) if len(parts) > 1 else 0
    if not length or len(parts) < length or parts[length:length + 1] == (TEMP,):
        return None
    return root.joinpath(*parts[:length])


def former_root() -> Path:
    return Path(os.environ.get(FORMER_ROOT_ENV) or FORMER_ROOT)


def folder_name(member: Member | None, session_id: str, cwd: str = "") -> str:
    """The member's name, else the working folder's name, as one safe path component."""
    shown = member.name if member is not None else Path(cwd).name
    return UNSAFE.sub("-", shown).strip(".-") or f"session-{session_id[:6]}"


def member_for(row: staff.StaffRow, record: staff.StaffSnapshot) -> Member:
    """The row as a folder owner: a worker's name starts with its unit's name (demo-impl)."""
    from scripts.production import staff

    name = row.name
    parent = record.by_id(row.parent.id) if base_kind(row.kind) == "worker" and isinstance(row.parent, staff.ReportsTo) else None
    if parent is not None and not name.startswith(f"{parent.name}-"):
        name = f"{parent.name}-{name}"
    return Member(str(row.id), name)


def member_of(session_id: str) -> Member | None:
    """The staff member whose current session this is, from this machine's record only."""
    from scripts.production import staff

    try:
        record = staff.local_snapshot()
        row = record.by_current_session(session_id)
    except (OSError, ValueError):
        return None
    return member_for(row, record) if row is not None else None


def record_path(folder: Path) -> Path:
    return folder.parent / HOLDS / f"{folder.name}.json"


class FolderRecordRead(Enum):
    ABSENT = "the folder record is absent"
    UNREADABLE = "the folder record cannot be read"


def _read_record_at(path: Path, *, directory: int | None = None) -> FolderRecord | FolderRecordRead:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return FolderRecordRead.ABSENT
    except OSError:
        return FolderRecordRead.UNREADABLE
    try:
        with os.fdopen(fd, encoding="utf-8") as source:
            raw = cast(object, json.load(source))
    except (OSError, ValueError):
        return FolderRecordRead.UNREADABLE
    if not isinstance(raw, dict):
        return FolderRecordRead.UNREADABLE
    fields = cast(dict[str, object], raw)
    owner, session_id = fields.get("owner"), fields.get("session_id")
    if not isinstance(owner, str) or not isinstance(session_id, str):
        return FolderRecordRead.UNREADABLE
    record = FolderRecord(owner=owner, session_id=session_id)
    if fields.get("staff_owner") is True:
        record["staff_owner"] = True
    return record


def read_record_at(path: Path, *, directory: int | None = None) -> FolderRecord | None:
    record = _read_record_at(path, directory=directory)
    return None if isinstance(record, FolderRecordRead) else record


def read_record(folder: Path) -> FolderRecord | None:
    record = _read_record_at(record_path(folder))
    if record is FolderRecordRead.ABSENT:
        return read_record_at(folder / LEGACY_RECORD)
    return None if isinstance(record, FolderRecordRead) else record


def _staff_owned(record: FolderRecord) -> bool:
    return record["owner"] != record["session_id"] or record.get("staff_owner", False)


def staff_folder_record(owner: str, session_id: str) -> FolderRecord:
    """Record staff ownership when the owner and session IDs also match."""
    record = FolderRecord(owner=owner, session_id=session_id)
    if owner == session_id:
        record["staff_owner"] = True
    return record


def _claim_record(member: Member | None, session_id: str) -> FolderRecord:
    return (staff_folder_record(member.id, session_id) if member is not None
            else FolderRecord(owner=session_id, session_id=session_id))


# A session folder and its record; None when the folder has no readable record (it still is a session folder).
SessionFolder = tuple[Path, FolderRecord | None]


def session_folders(root: Path) -> list[SessionFolder]:
    """Each session folder under root with its record, from one read of the folders."""
    entries = sorted(root.iterdir()) if root.is_dir() else []
    return [(folder, read_record(folder)) for folder in entries
            if not folder.name.startswith(".") and not folder.is_symlink() and folder.is_dir()]


def write_record(folder: Path, record: FolderRecord) -> None:
    name = record_path(folder).name
    temporary = f".{name}.{os.getpid()}"
    holds = _open_holds(folder.parent, create=True)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600, dir_fd=holds)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                _ = output.write(json.dumps(record) + "\n")
            os.replace(temporary, name, src_dir_fd=holds, dst_dir_fd=holds)
        except BaseException:
            os.unlink(temporary, dir_fd=holds)
            raise
    finally:
        os.close(holds)


def _lock_wait_seconds() -> float:
    return conf.read_or_repository("build_folders").value(
        "session.lock_wait_seconds", lambda value: float(conf.decimal(value)), default=2.0)


@contextmanager
def root_lock(root: Path, *, deadline: float = math.inf) -> Generator[None]:
    """Acquire the root lock before the configured or caller deadline."""
    stop = min(deadline, time.monotonic() + _lock_wait_seconds())
    with (root / LOCK).open("a", encoding="utf-8") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = stop - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for the session root lock") from None
                time.sleep(min(0.025, remaining))
        yield


def indexed_path(root: Path, session_id: str) -> Path | None:
    """The folder path that the index gives. The folder can be absent."""
    try:
        name = os.readlink(root / INDEX / session_id)
    except OSError:
        return None
    return root / name if name and not name.startswith(".") and Path(name).name == name else None


def folder_for(root: Path, session_id: str) -> Path | None:
    """Read the path of a present folder from the index. The record establishes ownership."""
    folder = indexed_path(root, session_id)
    return folder if folder is not None and not folder.is_symlink() and folder.is_dir() else None


def _indexed_folder(root: Path, session_id: str) -> Path | None:
    """Use an index link only when the folder names this session."""
    folder = folder_for(root, session_id)
    record = read_record(folder) if folder is not None else None
    return folder if record is not None and record["session_id"] == session_id else None


def link(root: Path, session_id: str, folder: Path) -> None:
    index = root / INDEX
    index.mkdir(exist_ok=True)
    temporary = index / f".{session_id}.{os.getpid()}"
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(folder.name)
    os.replace(temporary, index / session_id)


class FolderHold(Enum):
    BUSY = "another process holds the folder"
    ABSENT = "the folder has no lock file"


def _open_holds(root: Path, *, create: bool) -> int:
    directory = root / HOLDS
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _sync_moved_record(folder: Path) -> None:
    holds = _open_holds(folder.parent, create=False)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(record_path(folder).name, flags, dir_fd=holds)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(holds)
    finally:
        os.close(holds)
    atomic_file.sync_folder(folder.parent)


def _session_runs(session_id: str, registry: session_records.RegistryRead | None = None, *,
                  deadline: float = math.inf) -> bool:
    """Unknown liveness counts as running: a shared folder is worse than a new name."""
    from scripts.message import session_records

    state = session_records.session_liveness(session_id, registry, deadline=deadline)
    return not isinstance(state, session_records.SessionNotLive)


def _missing_indexed_folders(root: Path) -> Iterator[tuple[str, Path]]:
    try:
        with os.scandir(root / INDEX) as entries:
            links = [entry.name for entry in entries if entry.is_symlink() and SESSION_ID.fullmatch(entry.name)]
    except FileNotFoundError:
        return
    for session_id in links:
        try:
            name = os.readlink(root / INDEX / session_id)
        except OSError:
            continue
        folder = root / name
        if (name.startswith(".") or Path(name).name != name or os.path.lexists(folder)
                or _read_record_at(record_path(folder)) is not FolderRecordRead.ABSENT):
            continue
        yield session_id, folder


class FolderSelection(Enum):
    CALLER = "choose a folder for the caller"
    SESSION_MOVE = "preserve the recorded session"


@dataclass(frozen=True)
class LaunchSessionCheck:
    stopped: frozenset[str]


def _reserve_indexed_running_sessions(root: Path, check: FolderSelection | LaunchSessionCheck) -> None:
    """Keep the indexed name when the session can still run."""
    from scripts.message import session_records

    registry: session_records.RegistryRead | None = None
    for session_id, folder in _missing_indexed_folders(root):
        if isinstance(check, LaunchSessionCheck):
            running = session_id not in check.stopped
        else:
            if registry is None:
                registry = session_records.read_registry()
            running = _session_runs(session_id, registry)
        if running:
            write_record(folder, FolderRecord(owner=session_id, session_id=session_id))


def _move_legacy_records(root: Path, check: FolderSelection | LaunchSessionCheck = FolderSelection.CALLER) -> None:
    """Move legacy records once per root. Hold the root lock."""
    if (root / HOLDS / LEGACY_RECORDS_MOVED).is_file():
        return
    complete = True
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                continue
            folder = Path(entry.path)
            legacy = folder / LEGACY_RECORD
            record = _read_record_at(legacy)
            if record is FolderRecordRead.ABSENT:
                continue
            current = _read_record_at(record_path(folder))
            if record is FolderRecordRead.UNREADABLE or current is FolderRecordRead.UNREADABLE:
                complete = False
                continue
            if current is FolderRecordRead.ABSENT:
                write_record(folder, record)
            _sync_moved_record(folder)
            try:
                legacy.unlink(missing_ok=True)
            except OSError:
                complete = False
    if not complete:
        return
    _reserve_indexed_running_sessions(root, check)
    holds = _open_holds(root, create=True)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        os.close(os.open(LEGACY_RECORDS_MOVED, flags, 0o600, dir_fd=holds))
    finally:
        os.close(holds)


def legacy_publication_paths(root: Path) -> tuple[Path, ...]:
    """Read the names that the legacy record migration can change."""
    if (root / HOLDS / LEGACY_RECORDS_MOVED).is_file():
        return ()
    with os.scandir(root) as entries:
        folders = {Path(entry.path) for entry in entries if not entry.name.startswith(".")
                   and entry.is_dir(follow_symlinks=False) and os.path.lexists(Path(entry.path) / LEGACY_RECORD)}
    try:
        with os.scandir(root / INDEX) as links:
            for link in links:
                if not link.is_symlink() or not SESSION_ID.fullmatch(link.name):
                    continue
                try:
                    name = os.readlink(link.path)
                except FileNotFoundError:
                    continue
                if name and not name.startswith(".") and Path(name).name == name:
                    folder = root / name
                    if not os.path.lexists(folder):
                        folders.add(folder)
    except FileNotFoundError:
        pass
    return tuple(sorted(folders))


@contextmanager
def hold_folder_publication(root: Path, folders: Iterable[Path], *, migrate: bool = False) -> Generator[None]:
    """Hold session folders and their records before taking the root lock."""
    boundary = root.resolve()
    legacy = legacy_publication_paths(root) if migrate else ()
    shared = {boundary / HOLDS, boundary / INDEX, boundary / LOCK}
    paths = [boundary / path.relative_to(root) for path in (*folders, *legacy)]
    paths.extend(shared)
    selected = folder_publication.path_change_names(paths)
    known = {name.path for name in selected}
    fallback = (folder_publication.PublicationName(boundary, path)
                for path in dict.fromkeys(paths) if path not in known)
    names = (*selected, *fallback)
    with folder_publication.hold_publication_names(
            [name for name in names if name.path not in shared],
            shared=[name for name in names if name.path in shared], extend=True, wait=True):
        if root.resolve() != boundary:
            raise OSError(f"{root}: the session root changed")
        if migrate and set(legacy_publication_paths(root)).difference(legacy):
            raise BlockingIOError(f"{root}: legacy session names changed")
        yield


@contextmanager
def selection_lock(root: Path, *, deadline: float = math.inf) -> Generator[None]:
    """Hold the root lock and move legacy records before selecting a folder."""
    with root_lock(root, deadline=deadline):
        _move_legacy_records(root)
        yield


def _take_hold(folder: Path, *, create: bool) -> int | FolderHold:
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    try:
        holds = _open_holds(folder.parent, create=create)
        try:
            fd = os.open(f"{folder.name}.lock", flags, 0o600, dir_fd=holds)
        finally:
            os.close(holds)
    except FileNotFoundError:
        if create:
            raise
        return FolderHold.ABSENT
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return FolderHold.BUSY
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def ended_folder_hold(folder: Path, *, create: bool = False) -> Generator[bool]:
    """Hold the folder lock so that no session takes the folder. Yield False when a process holds it.

    With create, a folder with no lock file gets one, so that a removal holds the lock."""
    hold = _take_hold(folder, create=create)
    try:
        yield hold is not FolderHold.BUSY
    finally:
        if isinstance(hold, int):
            os.close(hold)


def _usable_name(folder: Path) -> bool:
    return not os.path.lexists(folder) or (not folder.is_symlink() and folder.is_dir())


def _folder_candidates(root: Path, base: str) -> Generator[Path]:
    number = 1
    while True:
        folder = root / (base if number == 1 else f"{base}-{number}")
        if _usable_name(folder):
            yield folder
        number += 1


def folder_publication_candidates(root: Path, base: str) -> list[Path]:
    """Read the candidates of a session move through the first name with no prior claim."""
    result: list[Path] = []
    legacy = set(legacy_publication_paths(root))
    for folder in _folder_candidates(root, base):
        result.append(folder)
        if (folder not in legacy and not os.path.lexists(folder) and not os.path.lexists(record_path(folder))
                and not os.path.lexists(root / HOLDS / f"{folder.name}.lock")):
            break
    return result


def _reserved_for_other_staff(record: FolderRecord, claimant: FolderRecord) -> bool:
    return _staff_owned(record) and (not _staff_owned(claimant) or claimant["owner"] != record["owner"])


def _clearly_refused(folder: Path, record: FolderRecord, claimant: FolderRecord) -> bool:
    """Refuse a name from its files alone. Do not take the folder lock: a start at the same time would see it busy."""
    return _reserved_for_other_staff(record, claimant) or (
        record["session_id"] != claimant["session_id"] and os.path.lexists(folder)
        and not os.path.lexists(folder.parent / HOLDS / f"{folder.name}.lock"))


def _claim_allowed(folder: Path, claimant: FolderRecord, hold: int | FolderHold,
                   selection: FolderSelection | LaunchSessionCheck) -> bool:
    if hold is FolderHold.BUSY or not _usable_name(folder):
        return False
    record = _read_record_at(record_path(folder))
    current = record is not FolderRecordRead.ABSENT
    if not current:
        record = _read_record_at(folder / LEGACY_RECORD)
    if isinstance(record, FolderRecordRead):
        return record is FolderRecordRead.ABSENT
    if isinstance(selection, LaunchSessionCheck) and record["session_id"] not in selection.stopped:
        return False
    if _reserved_for_other_staff(record, claimant):
        return False
    if not current or hold is FolderHold.ABSENT or selection is FolderSelection.SESSION_MOVE:
        return record["session_id"] == claimant["session_id"] or (
            current and hold is FolderHold.ABSENT and not os.path.lexists(folder)
            and (isinstance(selection, LaunchSessionCheck) or not _session_runs(record["session_id"])))
    return True


def _name_available(folder: Path, claimant: FolderRecord, selection: FolderSelection | LaunchSessionCheck) -> bool:
    hold = _take_hold(folder, create=False)
    if isinstance(hold, int):
        os.close(hold)
    return _claim_allowed(folder, claimant, hold, selection)


def select_folder(root: Path, base: str, claimant: FolderRecord, *,
                  selection: FolderSelection = FolderSelection.CALLER) -> Path:
    """Return an available folder name without creating a folder or lock file."""
    for folder in _folder_candidates(root, base):
        if _name_available(folder, claimant, selection):
            return folder
    raise AssertionError("folder candidates ended")


def _check_launch_sessions(root: Path, folder: Path, deadline: float) -> LaunchSessionCheck:
    """Check the owner under its publication hold before taking the root lock."""
    from scripts.message import session_records

    sessions: set[str] = set()
    record = read_record(folder)
    if record is not None:
        # A busy folder stays unavailable even if its lock opens during the check.
        with ended_folder_hold(folder) as available:
            if available:
                sessions.add(record["session_id"])
    if not (root / HOLDS / LEGACY_RECORDS_MOVED).is_file():
        sessions.update(session for session, _ in _missing_indexed_folders(root))
    if not sessions:
        return LaunchSessionCheck(frozenset())
    registry = session_records.read_registry(deadline=deadline)
    # An unreadable record can belong to another session. Check each ID in that case.
    shared = None if registry.unreadable else registry
    return LaunchSessionCheck(frozenset(session for session in sessions if not _session_runs(session, shared, deadline=deadline)))


@contextmanager
def _launch_selection(root: Path, folder: Path, deadline: float) -> Generator[LaunchSessionCheck]:
    with hold_folder_publication(root, (folder,), migrate=True):
        check = _check_launch_sessions(root, folder, deadline)
        with root_lock(root, deadline=deadline):
            _move_legacy_records(root, check)
            yield check


def _save_folder(root: Path, folder: Path, record: FolderRecord) -> None:
    if read_record_at(record_path(folder)) != record:
        write_record(folder, record)
    session_id = record["session_id"]
    if folder_for(root, session_id) != folder:
        link(root, session_id, folder)


def _save_unheld_folder(root: Path, folder: Path, claimant: FolderRecord) -> None:
    """Make and record a folder for a process that keeps no lock on it."""
    folder.mkdir(mode=0o700, exist_ok=True)
    if read_record(folder) is None:
        hold = _take_hold(folder, create=True)
        if not isinstance(hold, int):
            raise OSError(f"{folder}: the folder is held")
        os.close(hold)
    _save_folder(root, folder, claimant)


def _unheld_folder(root: Path, member: Member | None, session_id: str, cwd: str = "") -> Path:
    """Find or create a folder for a caller without a Claude launch."""
    claimant = _claim_record(member, session_id)
    for folder in _folder_candidates(root, folder_name(member, session_id, cwd)):
        record = read_record(folder)
        if record is not None and _clearly_refused(folder, record, claimant):
            continue
        with hold_folder_publication(root, (folder,), migrate=True), root_lock(root):
            indexed = _indexed_folder(root, session_id)
            if indexed is not None:
                return indexed
            _move_legacy_records(root)
            if not _name_available(folder, claimant, FolderSelection.CALLER):
                continue
            _save_unheld_folder(root, folder, claimant)
            return folder
    raise AssertionError("folder candidates ended")


def launch_folder(member: Member, session_id: str) -> Path | None:
    """Make the member's folder for callers that do not start Claude."""
    root = session_root()
    return _unheld_folder(root, member, session_id) if root is not None else None


def _environment_folder(root: Path, environment: Mapping[str, str]) -> Path | None:
    """Check that TMPDIR belongs to the folder that CLAUDE_SESSION_FOLDER names.

    A session that started before List 5699 has TMPDIR at the session folder itself."""
    name, temporary = environment.get(FOLDER_ENV, ""), environment.get("TMPDIR", "")
    if not name or name.startswith(".") or Path(name).name != name or not temporary:
        return None
    folder = root / name
    if Path(temporary) not in (folder, temp_folder(folder)) or folder.is_symlink() or not folder.is_dir():
        return None
    return folder


def _required_root(environment: Mapping[str, str] = os.environ) -> Path:
    root = session_root(environment)
    if root is None:
        raise OSError(f"the session root {configured_root(environment)} is unavailable")
    return root


def record_session_start(session_id: str, environment: Mapping[str, str] = os.environ) -> None:
    """Record the session ID in the folder that Claude already holds."""
    root = _required_root(environment)
    folder = _environment_folder(root, environment)
    if folder is None:
        raise OSError("the launch folder is unavailable")
    with hold_folder_publication(root, (folder,)), root_lock(root):
        if _environment_folder(root, environment) != folder or (record := read_record(folder)) is None:
            raise OSError("the launch folder is unavailable")
        updated = (staff_folder_record(record["owner"], session_id) if _staff_owned(record)
                   else FolderRecord(owner=session_id, session_id=session_id))
        _save_folder(root, folder, updated)


@dataclass(frozen=True)
class PendingWorkerFolder:
    """Reserve a fresh worker's folder until staff publishes its identity."""

    folder: Path
    launch_id: str

    def publish(self, staff_id: str, session_id: str) -> None:
        root = self.folder.parent
        # The worker runs without this record, so a held name is no failure of its start.
        try:
            with hold_folder_publication(root, (self.folder,)), root_lock(root):
                if self.folder.is_symlink():
                    return
                record = read_record(self.folder)
                if record is not None and _staff_owned(record) and record["owner"] == self.launch_id:
                    _save_folder(root, self.folder, staff_folder_record(staff_id, session_id))
        except folder_publication.PublicationNameHeld:
            pass
        except OSError as error:
            print(f"session folder: {error}", file=sys.stderr)


def claude_launch(arguments: Sequence[str]) -> ClaudeLaunch:
    """Keep resume options and give a new conversation its session ID."""
    from scripts.lib.claude_flags import RESUME_FLAGS, parse_claude_flags

    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    parsed = parse_claude_flags(options)
    explicit = parsed.value(frozenset({"--session-id"}))
    if explicit:
        return ClaudeLaunch(list(arguments), explicit)
    fork = "--fork-session" in options
    resume = parsed.value(RESUME_FLAGS)
    if resume and not fork and SESSION_ID.fullmatch(resume):
        return ClaudeLaunch(list(arguments), resume)
    identity = str(uuid4())
    if not fork and (RESUME_FLAGS.intersection(parsed.values) or {"--continue", "-c"}.intersection(options)):
        return ClaudeLaunch(list(arguments), identity)
    return ClaudeLaunch(["--session-id", identity, *arguments], identity)


def claude_starts_session(arguments: Sequence[str]) -> bool:
    """Exclude Claude queries and maintenance commands from folder selection."""
    if not arguments:
        return True
    if arguments[0] in {"agents", "auth", "login", "logs", "queue", "stop", "update"}:
        return False
    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    return not any(option in ("--version", "--help") for option in options)


class ClaudeLaunchEnvironment(dict[str, str]):
    """The Claude environment, the session folder and the descriptors to pass to its process."""

    def __init__(self, environment: Mapping[str, str], pass_fds: tuple[int, ...] = (), folder: Path | None = None) -> None:
        super().__init__(environment)
        self.pass_fds: tuple[int, ...] = pass_fds
        self.folder: Path | None = folder


def _launch_candidates(root: Path, owner: Member | None, session_id: str, cwd: Path,
                       environment: Mapping[str, str]) -> Generator[Path]:
    indexed = folder_for(root, session_id)
    if indexed is not None:
        record = read_record(indexed)
        if record is not None and record["session_id"] == session_id:
            yield indexed
    inherited = _environment_folder(root, environment)
    if inherited is not None and inherited != indexed:
        record = read_record(inherited)
        if record is not None and (record["session_id"] == session_id or
                                   (owner is not None and record["owner"] == owner.id)):
            yield inherited
    base = folder_name(owner, session_id, str(cwd))
    for folder in _folder_candidates(root, base):
        if folder != indexed and folder != inherited:
            yield folder


def _open_candidates(folders: Iterable[Path], claimant: FolderRecord, deadline: float) -> Generator[Path]:
    """Skip each name that its record or a running session refuses. Read the session registry at most once."""
    from scripts.message import session_records

    registry: session_records.RegistryRead | None = None
    for folder in folders:
        record = read_record(folder)
        if record is not None:
            if _clearly_refused(folder, record, claimant):
                continue
            if registry is None:
                registry = session_records.read_registry(deadline=deadline)
            # Skip only a session that this read proves to run. The check under the hold decides the other names.
            state = session_records.session_liveness(record["session_id"], registry, deadline=deadline)
            if isinstance(state, session_records.LiveSessionProcess):
                continue
        yield folder


def _folder_variables(folder: Path) -> dict[str, str]:
    """Make the temporary folder and return the variables that name the session folder."""
    return {"TMPDIR": str(make_temp_folder(folder)), FOLDER_ENV: folder.name}


def _prepare_launch(root: Path, launch: ClaudeLaunch, environment: dict[str, str], cwd: Path,
                    member: Member | FolderOwner, deadline: float) -> ClaudeLaunchEnvironment:
    session_id = launch.session_id
    if not SESSION_ID.fullmatch(session_id):
        raise ValueError("invalid session ID")
    owner = member_of(session_id) if member is FolderOwner.LOOK_UP_SESSION else member
    resolved_member = owner if isinstance(owner, Member) else None
    claimant = _claim_record(resolved_member, session_id)
    candidates = _launch_candidates(root, resolved_member, session_id, cwd, environment)
    for folder in _open_candidates(candidates, claimant, deadline):
        with _launch_selection(root, folder, deadline) as check:
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out selecting a session folder")
            hold = _take_hold(folder, create=False)
            if not _claim_allowed(folder, claimant, hold, check):
                if isinstance(hold, int):
                    os.close(hold)
                continue
            if hold is FolderHold.ABSENT:
                hold = _take_hold(folder, create=True)
            if not isinstance(hold, int):
                continue
            try:
                folder.mkdir(mode=0o700, exist_ok=True)
                variables = _folder_variables(folder)
                os.set_inheritable(hold, True)
                _save_folder(root, folder, claimant)
                return ClaudeLaunchEnvironment({**environment, **variables}, (hold,), folder)
            except BaseException:
                os.close(hold)
                raise
    raise AssertionError("folder candidates ended")


def _retry_held_names[T](select: Callable[[float], T], deadline: float) -> T:
    """Repeat the selection for the configured lock wait while another process holds a publication name."""
    retry_until = min(deadline, time.monotonic() + _lock_wait_seconds())
    while True:
        try:
            return select(deadline)
        except BlockingIOError:
            # Never wait with a borrowed hold.
            if folder_publication.publication_hold.get() is not None or time.monotonic() >= retry_until:
                raise
            deadline = retry_until


@contextmanager
def prepare_launch(launch: ClaudeLaunch, environment: dict[str, str], cwd: Path, *,
                   member: Member | FolderOwner = FolderOwner.LOOK_UP_SESSION,
                   deadline: float = math.inf,
                   on_publication_held: Callable[[str], None] | None = None,
                   on_error: Callable[[OSError | ValueError], None] | None = None) -> Generator[ClaudeLaunchEnvironment]:
    """Hold the folder across exec. Pass its descriptor to a subprocess when needed.

    A held publication name does not stop the launch, so its line is told only when the launch fails."""
    held = ""
    if FOLDER_ENV in environment:
        fallback = {key: value for key, value in environment.items() if key not in ("TMPDIR", FOLDER_ENV)}
    else:
        fallback = environment
    prepared = ClaudeLaunchEnvironment(fallback)
    try:
        root = configured_root(environment)
        try:
            _ = root.stat()
        except FileNotFoundError as error:
            if on_error is not None:
                on_error(error)
        else:
            prepared = _retry_held_names(
                lambda limit: _prepare_launch(root, launch, environment, cwd, member, limit), deadline)
    except folder_publication.PublicationNameHeld as error:
        if on_publication_held is not None:
            on_publication_held(str(error))
        else:
            held = str(error)
    except (OSError, ValueError) as error:
        if on_error is not None:
            on_error(error)
        print(f"session folder: {error}", file=sys.stderr)
    try:
        yield prepared
    except Exception:
        if held:
            print(f"session folder: {held}", file=sys.stderr)
        raise
    finally:
        for fd in prepared.pass_fds:
            os.close(fd)


@contextmanager
def helper_launch(environment: Mapping[str, str]) -> Generator[dict[str, str]]:
    """Give a short helper session its own temporary folder and remove it after the call.

    The helper takes no name or lock in the session root, so a busy root cannot send its files to the shared folder."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        yield {**{key: value for key, value in environment.items() if key != FOLDER_ENV},
               "TMPDIR": folder, HELPER_ENV: "1"}


def _start_variables(root: Path, session_id: str, cwd: str, deadline: float) -> dict[str, str]:
    member = member_of(session_id)
    claimant = _claim_record(member, session_id)
    candidates = _folder_candidates(root, folder_name(member, session_id, cwd))
    for folder in _open_candidates(candidates, claimant, deadline):
        with _launch_selection(root, folder, deadline) as check:
            indexed = _indexed_folder(root, session_id)
            if indexed is not None:
                # This process holds no folder, so a held one belongs to another process with the same session ID.
                with ended_folder_hold(indexed) as available:
                    if available:
                        return _folder_variables(indexed)
            if _name_available(folder, claimant, check):
                _save_unheld_folder(root, folder, claimant)
                return _folder_variables(folder)
    raise AssertionError("folder candidates ended")


def start_variables(session_id: str, cwd: str) -> dict[str, str]:
    """Give a folder to a Claude session that started without one. Return the variables that name it.

    One lock wait limits the complete selection."""
    root = _required_root()
    return _retry_held_names(lambda limit: _start_variables(root, session_id, cwd, limit),
                             time.monotonic() + _lock_wait_seconds())


def session_folder(session_id: str, cwd: str = "") -> Path | None:
    """Find or make the caller's folder."""
    root = session_root()
    if root is None:
        return None
    inherited = _environment_folder(root, os.environ)
    record = read_record(inherited) if inherited is not None else None
    if record is not None and record["session_id"] == session_id:
        return inherited
    return _unheld_folder(root, member_of(session_id), session_id, cwd)


def caller_folder() -> Path | None:
    """The calling session's folder, made when absent; None with no session id or no session root."""
    session_id = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    return session_folder(session_id) if session_id else None


def _restore_temp(folder: Path) -> None:
    """Make the temporary folder again when this session uses it as TMPDIR."""
    temporary = temp_folder(folder)
    if os.environ.get("TMPDIR") == str(temporary) and not temporary.is_dir():
        _ = make_temp_folder(folder)


def restore(session_id: str) -> None:
    """Restore a missing folder for this session."""
    try:
        root = session_root()
        index = root / INDEX / session_id if root is not None else None
        if root is not None and index is not None and os.path.lexists(index):
            if (indexed := _indexed_folder(root, session_id)) is not None:
                _restore_temp(indexed)
                return
            name = os.readlink(index)
            folder = root / name
            if name and not name.startswith(".") and Path(name).name == name:
                with hold_folder_publication(root, (folder,)), root_lock(root):
                    if os.readlink(index) != name:
                        return
                    if not os.path.lexists(folder):
                        path = record_path(folder)
                        if os.path.lexists(path):
                            record = read_record_at(path)
                            if record is not None and record["session_id"] == session_id:
                                folder.mkdir(mode=0o700)
                                _restore_temp(folder)
                        else:
                            folder.mkdir(mode=0o700)
                            _restore_temp(folder)
                            write_record(folder, _claim_record(member_of(session_id), session_id))
    except OSError:
        pass
