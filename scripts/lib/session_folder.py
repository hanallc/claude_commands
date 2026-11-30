"""One folder per Claude session in the session root, named for the session's shown name.

The session root is build_folders.conf roots.session (/session on natedev, ~/session on the Mac).
A session folder holds the session's TMPDIR, its Claude Code scratchpad (claude-<uid>), its tool
folders, its scratch folders (scripts/lib/scratch.py) and, in `run`, a unit's run folders. The folder name is the staff member's name (`verify`, `builds`);
a worker adds its unit (`demo-impl`); a session with no staff row takes its working folder's name.
A name gets `-2`, `-3` and so on only while a live session holds the plain name (user decision 2,
2026-11-15).

The name, not the conversation, keeps the folder: a new conversation of the same member uses the
same folder, so a unit's run folder stays in place. `.session.json` in the folder names the owner
and the latest session ID. The index links a session ID to a folder name.
The launcher and hook check the folder record before they use an index link.

The launcher sets TMPDIR and CLAUDE_SESSION_FOLDER before Claude Code starts.
The SessionStart hook records the session ID for that folder.

Until the session root exists (before the nixos lines are live), sessions keep the former root,
/tmp/claude/session/<session id>.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast
from uuid import uuid4

from scripts.lib import conf

if TYPE_CHECKING:
    from scripts.production import staff

ROOT_ENV = "SESSION_TEMP_ROOT"
# Tests point the former root elsewhere.
FORMER_ROOT_ENV = "SESSION_FORMER_ROOT"
FORMER_ROOT = Path("/tmp/claude/session")
# Set by a launcher to the folder name it made; read by the session-start hook.
FOLDER_ENV = "CLAUDE_SESSION_FOLDER"
PENDING_CLAIM_ENV = "CLAUDE_SESSION_FOLDER_CLAIM"
RECORD = ".session.json"
INDEX = ".id"
LOCK = ".lock"
# The run root in a session folder (scripts/lib/unit_runs.py); no other folder takes this name.
RUN = "run"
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


class FolderOwner(Enum):
    LOOK_UP_SESSION = "look up the session's staff member"
    UNSTAFFED = "use the working folder"


class ClaudeSessionSelection(Enum):
    KNOWN_ID = "Claude will start with the supplied session ID"
    PENDING = "Claude will select the session ID"


@dataclass(frozen=True)
class ClaudeLaunch:
    """The arguments and folder identity for one Claude launch."""

    arguments: list[str]
    session_id: str
    selection: ClaudeSessionSelection = ClaudeSessionSelection.KNOWN_ID


def configured_root(environment: Mapping[str, str] = os.environ) -> Path:
    """The session root from the environment or build_folders.conf, not yet checked."""
    from_environment = environment.get(ROOT_ENV) or os.environ.get(ROOT_ENV)
    if from_environment:
        return Path(from_environment)
    return Path(conf.read_or_repository("build_folders").text("roots.session")).expanduser()


def session_root(environment: Mapping[str, str] = os.environ) -> Path | None:
    """The session root when it can take folders, else None (the former root applies)."""
    root = configured_root(environment)
    return root if root.is_dir() and os.access(root, os.W_OK | os.X_OK) else None


def former_root() -> Path:
    return Path(os.environ.get(FORMER_ROOT_ENV) or FORMER_ROOT)


def former_folder(session_id: str) -> Path:
    return former_root() / session_id


def folder_name(member: Member | None, session_id: str, cwd: str = "") -> str:
    """The member's name, else the working folder's name, as one safe path component."""
    shown = member.name if member is not None else Path(cwd).name
    return UNSAFE.sub("-", shown).strip(".-") or f"session-{session_id[:6]}"


def member_for(row: staff.StaffRow, record: staff.StaffSnapshot) -> Member:
    """The row as a folder owner: a worker's name starts with its unit's name (demo-impl)."""
    from scripts.production import staff

    name = row.name
    parent = record.by_id(row.parent.id) if row.kind == "worker" and isinstance(row.parent, staff.ReportsTo) else None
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


def held_by_another(record: FolderRecord | None, session_id: str, *, deadline: float = math.inf) -> bool:
    """Whether a live session other than this one holds the folder; unknown counts as live."""
    if record is None or not record["session_id"] or record["session_id"] == session_id:
        return False
    from scripts.message import session_records

    try:
        observed = session_records.session_liveness(record["session_id"], deadline=deadline)
    except TimeoutError as error:
        raise TimeoutError("timed out selecting a session folder") from error
    except (OSError, ValueError):
        return True
    return not isinstance(observed, session_records.SessionNotLive)


def read_record(folder: Path) -> FolderRecord | None:
    try:
        raw = cast(object, json.loads((folder / RECORD).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    fields = cast(dict[str, object], raw)
    owner, session_id = fields.get("owner"), fields.get("session_id")
    if not isinstance(owner, str) or not isinstance(session_id, str):
        return None
    return FolderRecord(owner=owner, session_id=session_id)


# A session folder and its record; None when the folder has no readable record (it still is a session folder).
SessionFolder = tuple[Path, FolderRecord | None]


def session_folders(root: Path) -> list[SessionFolder]:
    """Each session folder under root with its record, from one read of the folders."""
    entries = sorted(root.iterdir()) if root.is_dir() else []
    return [(folder, read_record(folder)) for folder in entries
            if not folder.name.startswith(".") and not folder.is_symlink() and folder.is_dir()]


def write_record(folder: Path, record: FolderRecord) -> None:
    temporary = folder / f"{RECORD}.{os.getpid()}"
    _ = temporary.write_text(json.dumps(record) + "\n", encoding="utf-8")
    os.replace(temporary, folder / RECORD)


@contextmanager
def root_lock(root: Path, *, deadline: float = math.inf) -> Generator[None]:
    """Acquire the root lock before the configured or caller deadline."""
    seconds = conf.read_or_repository("build_folders").value(
        "session.lock_wait_seconds", lambda value: float(conf.decimal(value)), default=2.0)
    stop = min(deadline, time.monotonic() + seconds)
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


def folder_for(root: Path, session_id: str) -> Path | None:
    """Read the folder path from the index. The record establishes ownership."""
    try:
        name = os.readlink(root / INDEX / session_id)
    except OSError:
        return None
    folder = root / name
    return folder if not name.startswith(".") and Path(name).name == name and not folder.is_symlink() and folder.is_dir() else None


def _indexed_folder(root: Path, session_id: str) -> Path | None:
    """Use an index link only when the folder names this session. Hold the root lock."""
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


def _claim_in_progress(folder: Path, record: FolderRecord | None, session_id: str) -> bool:
    """A recent claim can precede the first registry entry for its session."""
    if record is None or not record["session_id"] or record["session_id"] == session_id:
        return False
    seconds = conf.read_or_repository("build_folders").value(
        "session.claim_start_seconds", lambda value: float(conf.decimal(value)), default=30.0)
    try:
        return time.time() - (folder / RECORD).stat().st_mtime < seconds
    except FileNotFoundError:
        return False


def _check_selection_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("timed out selecting a session folder")


def select_folder(root: Path, base: str, session_id: str, *, for_launch: bool = False,
                  deadline: float = math.inf) -> Path:
    """Return the first available folder name without changing any records."""
    number = 1
    while True:
        _check_selection_deadline(deadline)
        folder = root / (base if number == 1 else f"{base}-{number}")
        if not os.path.lexists(folder):
            break
        if not folder.is_symlink() and folder.is_dir():
            record = read_record(folder)
            if not (for_launch and _claim_in_progress(folder, record, session_id)
                    or held_by_another(record, session_id, deadline=deadline)):
                break
        number += 1
    _check_selection_deadline(deadline)
    return folder


def claim(root: Path, owner: str, base: str, session_id: str, *, for_launch: bool = False,
          deadline: float = math.inf) -> Path:
    """Create or take over the selected folder. Hold the root lock."""
    folder = (select_folder(root, base, session_id, for_launch=for_launch, deadline=deadline)
              if for_launch or deadline != math.inf else select_folder(root, base, session_id))
    if not os.path.lexists(folder):
        folder.mkdir(mode=0o700)
    elif folder.is_symlink() or not folder.is_dir():
        raise FileExistsError(f"{folder}: selected session folder changed")
    record = FolderRecord(owner=owner, session_id=session_id)
    if read_record(folder) != record:
        write_record(folder, record)
    return folder


def launch_folder(member: Member, session_id: str) -> Path | None:
    """The member's folder for a launch, made when absent; None before the session root exists."""
    root = session_root()
    if root is None:
        return None
    with root_lock(root):
        folder = claim(root, member.id, folder_name(member, session_id), session_id)
        link(root, session_id, folder)
    return folder


def inherited_claim(root: Path, environment: Mapping[str, str] = os.environ) -> tuple[Path, FolderRecord] | None:
    """Read the claim when both environment variables identify the same folder."""
    name, temporary = environment.get(FOLDER_ENV, ""), environment.get("TMPDIR", "")
    if not name or name.startswith(".") or Path(name).name != name or not temporary:
        return None
    folder = root / name
    if Path(temporary) != folder or folder.is_symlink():
        return None
    record = read_record(folder)
    return (folder, record) if record is not None else None


def claude_launch(arguments: Sequence[str]) -> ClaudeLaunch:
    """Keep resume options and give a new conversation its session ID."""
    from scripts.herdr.pane_launch import RESUME_FLAGS, parse_claude_flags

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
        return ClaudeLaunch(list(arguments), identity, ClaudeSessionSelection.PENDING)
    return ClaudeLaunch(["--session-id", identity, *arguments], identity)


def claude_starts_session(arguments: Sequence[str]) -> bool:
    """Exclude Claude queries and maintenance commands from folder selection."""
    if not arguments:
        return True
    if arguments[0] in {"agents", "auth", "login", "logs", "queue", "stop", "update"}:
        return False
    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    return not any(option in ("--version", "--help") for option in options)


class FolderUse(Enum):
    LAUNCH = "prepare the folder before Claude starts"
    SESSION_START = "bind the folder to the session Claude starts"
    CALLER = "find the current session's folder"


def _resolve_folder(root: Path, session_id: str, cwd: str, owner: Member | None,
                    environment: Mapping[str, str], use: FolderUse, *, deadline: float = math.inf) -> Path:
    """Use an owned folder or claim a folder under the root lock."""
    with root_lock(root, deadline=deadline):
        _check_selection_deadline(deadline)
        inherited = inherited_claim(root, environment)
        if inherited is not None:
            folder, record = inherited
            matching_member = use is FolderUse.LAUNCH and owner is not None and record["owner"] == owner.id
            pending_claim = use is FolderUse.SESSION_START and (
                not record["session_id"] or record["session_id"] == environment.get(PENDING_CLAIM_ENV))
            if record["session_id"] == session_id or matching_member or pending_claim:
                _check_selection_deadline(deadline)
                if record["session_id"] != session_id:
                    holder = record["owner"]
                    if not holder or holder == record["session_id"]:
                        holder = owner.id if owner is not None else session_id
                    write_record(folder, FolderRecord(owner=holder, session_id=session_id))
                if _indexed_folder(root, session_id) != folder:
                    link(root, session_id, folder)
                return folder
        indexed = _indexed_folder(root, session_id)
        if indexed is not None:
            _check_selection_deadline(deadline)
            return indexed
        folder = claim(root, owner.id if owner is not None else session_id, folder_name(owner, session_id, cwd),
                       session_id, for_launch=use is not FolderUse.CALLER, deadline=deadline)
        link(root, session_id, folder)
        return folder


def prepare_launch(launch: ClaudeLaunch, environment: dict[str, str], cwd: Path, *,
                   member: Member | FolderOwner = FolderOwner.LOOK_UP_SESSION,
                   deadline: float = math.inf) -> dict[str, str]:
    """Set TMPDIR and CLAUDE_SESSION_FOLDER for this Claude launch."""
    session_id = launch.session_id
    try:
        if not SESSION_ID.fullmatch(session_id):
            raise ValueError("invalid session ID")
        root = session_root(environment)
        if root is None:
            raise OSError("the session root is unavailable")
        owner = member_of(session_id) if member is FolderOwner.LOOK_UP_SESSION else member
        folder = _resolve_folder(root, session_id, str(cwd), owner if isinstance(owner, Member) else None,
                                 environment, FolderUse.LAUNCH, deadline=deadline)
        prepared = {**environment, "TMPDIR": str(folder), FOLDER_ENV: folder.name}
        if launch.selection is ClaudeSessionSelection.PENDING:
            prepared[PENDING_CLAIM_ENV] = session_id
        else:
            _ = prepared.pop(PENDING_CLAIM_ENV, None)
        return prepared
    except (OSError, ValueError) as error:
        print(f"session folder: {error}", file=sys.stderr)
        if FOLDER_ENV in environment:
            return {key: value for key, value in environment.items() if key not in ("TMPDIR", FOLDER_ENV, PENDING_CLAIM_ENV)}
        return {key: value for key, value in environment.items() if key != PENDING_CLAIM_ENV}


def session_folder(session_id: str, cwd: str = "", *, use: FolderUse = FolderUse.CALLER) -> Path | None:
    """Find or make this session's folder; None until the session root exists."""
    root = session_root()
    if root is None:
        return None
    return _resolve_folder(root, session_id, cwd, member_of(session_id), os.environ, use)


def caller_folder() -> Path | None:
    """The calling session's folder, made when absent; None with no session id or no session root."""
    session_id = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    return session_folder(session_id) if session_id else None


def restore(session_id: str) -> None:
    """Make this session's folder again when something removed it; an error changes nothing."""
    try:
        root = session_root()
        index = root / INDEX / session_id if root is not None else None
        if root is not None and index is not None and os.path.lexists(index):
            if folder_for(root, session_id) is None:
                with root_lock(root):
                    folder = root / os.readlink(index)
                    if folder.parent == root and not os.path.lexists(folder):
                        owner = member_of(session_id)
                        folder.mkdir(mode=0o700)
                        write_record(folder, FolderRecord(owner=owner.id if owner is not None else session_id,
                                                          session_id=session_id))
            return
        folder = former_folder(session_id)
        if not os.path.lexists(folder):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        pass
