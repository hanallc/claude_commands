#!/usr/bin/env python3
"""Read run folders and the open run in each director's staff row.

Staff supplies each run's current owner. Run records keep task history.
A unit has one run folder, at <session root>/<name>/unit. Its recorder state holds the run id.
An older run folder is at <session root>/<name>/run/<run id>. Each such `run` folder is a run root, so a run keeps its id.
Older run folders stay in /tmp/claude/unit or the former delegate root until they end.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from functools import cache
from pathlib import Path
from importlib import import_module
from stat import S_ISDIR
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from scripts.production import staff

# SCRATCH_ROOT also selects the parent folder for temporary unit runs.
RUN_ROOT = Path(os.environ.get("SCRATCH_ROOT") or "/tmp/claude/scratch").parent / "unit"
FORMER_RUN_ROOT = RUN_ROOT.parent / "delegate"
ASTRA_RUN_ROOT = Path(os.environ.get("ASTRA_REVIEW_DIR") or "/tmp/claude/astra")
# Notifier instances a unit run once had; conversation_pause names them "status reports".
INSTANCE_PREFIXES = ("unit-", "delegate-")
# A run's shared liveness log, beaten every 60 s per worker while one runs.
HEARTBEAT = "heartbeat.log"
# A run whose log moved within this window is live. Ten beats of slack, because
# worker cleanup that reads a live run as dead removes its working workers.
LIVE_HEARTBEAT_SECS = 600
# Names the run's history, whose first line is the `run_started` event `start-run` writes.
STATE_FILE = "progress_history_state.json"
# A unit that has no run level keeps the state of each ended run here, with the run id as its name.
ENDED_RUNS_DIR = "ended_runs"
OWNER_FIELD = "owner_staff_id"
PRIVATE_HELPER_SLOT = "private_helper_slot"
# Every run's durable history: runs/, review_turns/, archives. The former name is read until
# `unit_runs.py move-history` moves the folder; a test or a scratch run names its own with
# UNIT_HISTORY_DIR. Both sit under the state folder, read at each call, since a caller may change HOME.
HISTORY_NAME = "unit-history"
FORMER_HISTORY_NAME = "plan-delegate"
# Run folders the usage backfill keeps after their runs end, under the same state folder.
RUN_ARCHIVE_NAME = "usage-model/unit-archive"
FORMER_RUN_ARCHIVE_NAME = "usage-model/delegate-archive"
# The same choice for a script sent over ssh, which cannot import this module: it sets `root`
# from the argument, else the override, else the new name once it exists, else the former one.
REMOTE_HISTORY_ROOT = f"""state = Path.home() / '.local/state'
new, former = state / '{HISTORY_NAME}', state / '{FORMER_HISTORY_NAME}'
root = Path(sys.argv[1] or os.environ.get('UNIT_HISTORY_DIR') or os.environ.get('PLAN_DELEGATE_HISTORY_DIR')
            or (former if not new.exists() and former.exists() else new)).expanduser()
"""


@dataclass(frozen=True)
class RunOwnerUnrecorded:
    reason: str


def run_owner(fields: Mapping[str, object], record: staff.StaffSnapshot) -> staff.StaffRow | RunOwnerUnrecorded:
    """Resolve the run owner through its fixed staff reference."""
    from scripts.production import staff
    from scripts.production.development_roles import base_kind

    reference = fields.get(OWNER_FIELD)
    if isinstance(reference, str) and reference:
        row = record.by_id(staff.StaffId(reference))
        if row is None or base_kind(row.kind) not in ("unit", "showrunner"):
            raise staff.StaffUnreadable(f"run owner {reference}: unit staff row is unavailable")
        return row
    return RunOwnerUnrecorded("run has no unit staff owner")


@dataclass(frozen=True)
class RunOwnerRetired:
    """A past run's owner has no staff row. Retirement removes the rows of a unit and its workers."""

    owner: str


def recorded_run_owner(fields: Mapping[str, object],
                       record: staff.StaffSnapshot) -> staff.StaffRow | RunOwnerUnrecorded | RunOwnerRetired:
    """Resolve a run owner for a scan of past runs, where a retired owner is no error."""
    from scripts.production import staff

    reference = fields.get(OWNER_FIELD)
    if isinstance(reference, str) and reference and record.by_id(staff.StaffId(reference)) is None:
        return RunOwnerRetired(reference)
    return run_owner(fields, record)


def read_run_fields(folder: Path, *, strict: bool = False) -> dict[str, object]:
    """Read the exact run record. A missing record has no run state."""
    path = folder / STATE_FILE
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        if strict:
            try:
                _ = path.lstat()
            except FileNotFoundError:
                return {}
            raise
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{folder}: invalid recorder state")
    return cast(dict[str, object], value)


def terminal_run(fields: Mapping[str, object]) -> bool:
    return fields.get("status") in ("completed", "stopped", "error") and isinstance(fields.get("finished_at"), (float, int))


def points_to_run(row: staff.StaffRow, run: Path) -> bool:
    from scripts.production import staff

    return isinstance(row.run, staff.OpenRun) and row.run.path.resolve() == run.resolve()


@dataclass(frozen=True)
class RunExecutionBlocker:
    reason: str


class NoRunExecutionBlocker(Enum):
    IDLE = "no execution blocks run end"


type RunExecutionState = RunExecutionBlocker | NoRunExecutionBlocker


@dataclass(frozen=True)
class PreparedRunEnded:
    """Carry the checked owner into cleanup after pointer removal."""

    run: Path
    owner: staff.StaffId


class CleanupOwnerFromState(Enum):
    RECORDED = "read the saved owner for cleanup"


def environ(name: str) -> str:
    """The run variable `UNIT_<name>`, else the name a run started before the rename exports.

    Such a run's launcher exports `PLAN_DELEGATE_<name>`, and the run folder as
    `PLAN_DELEGATE_BOARD_DIR`. Read while such a run can still be open.
    """
    former = "BOARD_DIR" if name == "RUN_DIR" else name
    return os.environ.get(f"UNIT_{name}") or os.environ.get(f"PLAN_DELEGATE_{former}", "")


def directory_children(path: Path) -> tuple[Path, ...]:
    """List child directories. Only a missing directory gives an empty list."""
    try:
        entries = sorted(path.iterdir())
    except FileNotFoundError:
        try:
            _ = path.lstat()
        except FileNotFoundError:
            return ()
        raise
    return tuple(entry for entry in entries if S_ISDIR(entry.stat().st_mode))


def session_run_roots(*, strict: bool = False) -> tuple[Path, ...]:
    """The run root of each session folder that has one, read at each call."""
    from scripts.lib import session_folder

    if strict:
        root = session_folder.configured_root()
        roots: list[Path] = []
        for folder in directory_children(root):
            if folder.name.startswith("."):
                continue
            run = folder / session_folder.RUN
            try:
                mode = run.lstat().st_mode
            except FileNotFoundError:
                continue
            if not S_ISDIR(mode) and not S_ISDIR(run.stat().st_mode):
                raise NotADirectoryError(str(run))
            roots.append(run)
        return tuple(roots)
    root = session_folder.session_root()
    if root is None:
        return ()
    return tuple(sorted(path for path in root.glob(f"[!.]*/{session_folder.RUN}") if path.is_dir()))


def unit_folders(override: str | Path | None = None, *, strict: bool = False) -> tuple[Path, ...]:
    """The run folder of each unit that has no run level. An override names one run root, so it has none.

    Each session has a `unit` folder for its temporary files. With nothing else in it, it is no run folder."""
    return tuple(folder for folder in session_unit_folders(override, strict=strict) if _holds_run_files(folder))


def _holds_run_files(folder: Path) -> bool:
    """Tell if a `unit` folder has more than its temporary folder. An unreadable folder counts as a run folder."""
    from scripts.lib import session_folder

    try:
        return any(child.name != session_folder.TEMP for child in folder.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def session_unit_folders(override: str | Path | None = None, *, strict: bool = False) -> tuple[Path, ...]:
    """The `unit` folder of each session."""
    from scripts.lib import session_folder

    if override:
        return ()
    if strict:
        return tuple(child for folder in directory_children(session_folder.configured_root())
                     if not folder.name.startswith(".")
                     for child in directory_children(folder) if child.name == session_folder.UNIT)
    root = session_folder.session_root()
    if root is None:
        return ()
    return tuple(sorted(path for path in root.glob(f"[!.]*/{session_folder.UNIT}") if path.is_dir()))


def named_runs(run_id: str, override: str | Path | None = None) -> tuple[Path, ...]:
    """The folders that can hold this run: one path in each run root and each unit folder that has a record of it."""
    return (*(root / run_id for root in run_roots(override)),
            *(folder for folder in unit_folders(override)
              if _saved_run_id(folder) == run_id or _ended_record(folder, run_id).is_file()))


def run_record(folder: Path, run_id: str) -> Path:
    """The state file of this run in its folder. A unit folder can hold the state of a later run beside it."""
    ended = _ended_record(folder, run_id)
    return ended if ended.is_file() else folder / STATE_FILE


def _ended_record(folder: Path, run_id: str) -> Path:
    return folder / ENDED_RUNS_DIR / f"{run_id}.json"


def present_runs(saved: Path, run_id: str) -> tuple[Path, ...]:
    """The folders that hold the record of this run now. The history keeps the folder from before a unit move."""
    folders = (saved, *(named_runs(run_id) if run_id else ()))
    return tuple(dict.fromkeys(folder for folder in folders if run_record(folder, run_id).is_file()))


def _saved_run_id(folder: Path) -> object:
    try:
        return read_run_fields(folder).get("run_id")
    except (OSError, ValueError):
        return None


def run_roots(override: str | Path | None = None, *, strict: bool = False) -> tuple[Path, ...]:
    """The folders that hold run folders: session folders first, then the former roots."""
    return (Path(override),) if override else (*session_run_roots(strict=strict), RUN_ROOT, FORMER_RUN_ROOT)


def new_run_root() -> Path:
    """Start new runs only in the director's session folder."""
    from scripts.lib import session_folder

    folder = session_folder.caller_folder()
    if folder is None:
        raise ValueError("a new run requires the director's session folder")
    return folder / session_folder.RUN


def _in_session_run(folder: Path) -> bool:
    from scripts.lib import session_folder

    root = session_folder.session_root()
    if root is None or not folder.is_relative_to(resolved := root.resolve()):
        return False
    parts = folder.relative_to(resolved).parts
    if len(parts) < 2 or parts[0].startswith("."):
        return False
    return parts[1] == session_folder.UNIT or (len(parts) > 2 and parts[1] == session_folder.RUN)


def is_unit_run(folder: Path) -> bool:
    """Test whether the folder is under a unit run root."""
    folder = folder.resolve()
    return (any(folder.is_relative_to(root.resolve()) for root in (RUN_ROOT, FORMER_RUN_ROOT))
            or _in_session_run(folder))


def work_root(run: Path) -> Path:
    """The folder that holds the run's own files and its work folders."""
    from scripts.lib import session_folder

    return run.parent if session_folder.is_unit_folder(run) else run


def run_temp_path(run: Path) -> Path:
    """Name the temporary folder that shares the run's lifetime."""
    from scripts.lib import session_folder

    return run / session_folder.TEMP










class RunStaffAtUse(Enum):
    LOCAL = "read the local staff record"


@dataclass(frozen=True)
class LauncherRunDirectories:
    """Share worker resolution and parent scans within one display."""

    by_worker: dict[staff.StaffId, tuple[Path, ...]]
    by_session: dict[str, list[str]]




def open_run(session_id: str, *,
             record: staff.StaffSnapshot | RunStaffAtUse = RunStaffAtUse.LOCAL) -> Path | None:
    """Read the open run from the row for the current session."""
    from scripts.production import staff

    row = (staff.local_by_current_session(session_id) if isinstance(record, RunStaffAtUse)
           else record.by_current_session(session_id))
    return row.run.path if row is not None and isinstance(row.run, staff.OpenRun) else None


def run_is_open(folder: Path, *, record: staff.StaffSnapshot | None = None) -> bool:
    """Read a unit's staff pointer or a helper's unfinished state."""
    from scripts.production import staff

    folder = folder.resolve()
    try:
        raw = cast(object, json.loads((folder / STATE_FILE).read_text(encoding="utf-8")))
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    fields = cast(dict[str, object], raw)
    if not is_unit_run(folder):
        return "status" not in fields
    record = staff.local_snapshot() if record is None else record
    reference = fields.get(OWNER_FIELD)
    owner = (record.by_id(staff.StaffId(reference)) if isinstance(reference, str) else
             next((row for row in record.rows if isinstance(row.run, staff.OpenRun)
                   and row.run.path.resolve() == folder), None))
    return (isinstance(owner, staff.StaffRow) and isinstance(owner.run, staff.OpenRun)
            and owner.run.path.resolve() == folder)


def history_root() -> Path:
    """The history folder: the override, else the new name once it exists, else the former one."""
    configured = environ("HISTORY_DIR")
    if configured:
        return Path(configured).expanduser()
    return history_root_in(state_dir())


def state_dir() -> Path:
    return Path.home() / ".local/state"


def staff_run_folder(staff_id: str) -> Path:
    """The run folder of a staff member that has no open run of its own."""
    return state_dir() / "staff" / "workers" / staff_id


def history_root_in(state: Path) -> Path:
    """The history folder inside one state folder, as history_root picks it, for a reader given that folder."""
    return moved_folder(state / HISTORY_NAME, state / FORMER_HISTORY_NAME)


def run_archive() -> Path:
    """The usage backfill's run archive under its new name once it exists, else the former one."""
    return moved_folder(state_dir() / RUN_ARCHIVE_NAME, state_dir() / FORMER_RUN_ARCHIVE_NAME)


# The anomalies this command printed. A CLI process runs one command in one context, and
# verify_helper.py runs each call in a copy of its context, so the set lives for one command.
_reported_anomalies: ContextVar[frozenset[str]] = ContextVar("reported_anomalies", default=frozenset())


def report_anomaly(message: str) -> None:
    """Print each run anomaly once per command."""
    reported = _reported_anomalies.get()
    if message not in reported:
        _ = _reported_anomalies.set(reported | {message})
        print(message, file=sys.stderr)


def director(run: Path, *, dependencies: Callable[[Path], None] | None = None,
             record: staff.StaffSnapshot | RunStaffAtUse = RunStaffAtUse.LOCAL,
             read: Callable[[Path], dict[str, object]] = read_run_fields, quiet: bool = False) -> str:
    """Read the run owner's current session from staff. A retired owner directs no run."""
    from scripts.production import staff

    if dependencies is not None:
        dependencies(staff.record_path())
        dependencies(run / STATE_FILE)
    try:
        snapshot = staff.local_snapshot() if isinstance(record, RunStaffAtUse) else record
        try:
            fields = read(run)
        except json.JSONDecodeError as error:
            raise ValueError(f"{run / STATE_FILE}: {error}") from error
        owner = recorded_run_owner(fields, snapshot)
        if isinstance(owner, staff.StaffRow):
            return owner.current_session
        if not quiet and isinstance(owner, RunOwnerUnrecorded) and _has_resumable_workers(run, fields, snapshot):
            report_anomaly(f"anomaly: {run}: this run has no owner because {STATE_FILE} names no staff row")
        return ""
    except (OSError, ValueError) as error:
        if not quiet:
            report_anomaly(f"anomaly: {run}: {error}")
        return ""


def run_folders(root_override: str | Path | None = None, *, strict: bool = False) -> list[Path]:
    """List unique run folders in root and name order."""
    folders: dict[Path, Path] = {}
    for root in run_roots(root_override, strict=strict):
        if strict:
            for folder in directory_children(root):
                _ = folders.setdefault(folder.resolve(strict=True), folder)
            continue
        try:
            candidates = sorted(root.iterdir())
        except OSError:
            continue
        for folder in candidates:
            if folder.is_dir():
                _ = folders.setdefault(folder.resolve(), folder)
    for folder in unit_folders(root_override, strict=strict):
        _ = folders.setdefault(folder.resolve(strict=strict), folder)
    return list(folders.values())


def _has_resumable_workers(run: Path, state: dict[str, object], snapshot: staff.StaffSnapshot) -> bool:
    from scripts.production.development_roles import base_kind

    if state.get("status") == "ended":
        return False
    names: set[str] = set()
    worker_state = import_module("scripts.direct.worker_state")
    status_paths = cast(Callable[[Path], list[Path]], worker_state.worker_status_paths)
    for path in status_paths(run):
        names.add(path.name.split("_status", 1)[0])
        try:
            if path.read_text().strip() in ("implementing", "running"):
                return True
        except (OSError, UnicodeError):
            # A saved picture can have "_status" in its name.
            continue
    if not names:
        return False
    def read_state(_path: Path) -> dict[str, object]:
        return state

    recorder = import_module("scripts.direct.progress_history")
    read_dispatch = cast(Callable[..., object], recorder.active_dispatch)
    active_dispatch_type = cast(type[object], recorder.ActiveDispatch)
    return any(isinstance(read_dispatch(row.id, run, read=read_state), active_dispatch_type)
               for row in snapshot.rows if base_kind(row.kind) == "worker" and row.name in names)


def held_by_session(root_override: str | Path | None = None, *,
                    record: staff.StaffSnapshot | RunStaffAtUse = RunStaffAtUse.LOCAL,
                    read: Callable[[Path], dict[str, object]] = read_run_fields, quiet: bool = False,
                    additional_roots: Sequence[Path] = ()) -> dict[str, list[str]]:
    """Read each run's director once, in root and name order."""
    found: dict[str, list[str]] = {}
    folders: dict[Path, Path] = {}
    for root in (root_override, *additional_roots):
        for folder in run_folders(root):
            _ = folders.setdefault(folder.resolve(), folder)
    for folder in folders.values():
        if (folder / STATE_FILE).is_file():
            found.setdefault(director(folder, record=record, read=read, quiet=quiet), []).append(str(folder))
    return found


def held(session_id: str, root_override: str | Path | None = None,
         *,
         read: Callable[[Path], dict[str, object]] = read_run_fields, quiet: bool = False,
         scanned: dict[str, list[str]] | None = None,
         record: staff.StaffSnapshot | RunStaffAtUse = RunStaffAtUse.LOCAL) -> list[str]:
    """List directed folders with the verified open run first."""
    if not session_id:
        return []
    folders = held_by_session(root_override, record=record, read=read, quiet=quiet) if scanned is None else scanned
    @cache
    def resolve(path: str) -> Path:
        return Path(path).resolve()
    return _held(session_id, folders, record, resolve, lambda target: next(
        (owner for owner, paths in folders.items() if any(resolve(path) == target for path in paths)), None), read=read, quiet=quiet)


def held_lookup(folders: dict[str, list[str]], *,
                record: staff.StaffSnapshot | RunStaffAtUse = RunStaffAtUse.LOCAL) -> Callable[[str], list[str]]:
    """Index scanned paths once for a group of director lookups."""
    @cache
    def resolve(path: str) -> Path:
        return Path(path).resolve()
    owners: dict[Path, str] = {}
    for session, paths in folders.items():
        for path in paths:
            _ = owners.setdefault(resolve(path), session)

    def list_held(session_id: str) -> list[str]:
        found = _held(session_id, folders, record, resolve, owners.get)
        if found:
            _ = owners.setdefault(resolve(found[0]), session_id)
        return found

    return list_held


def _held(session_id: str, folders: dict[str, list[str]], record: staff.StaffSnapshot | RunStaffAtUse,
          resolve: Callable[[str], Path], find_owner: Callable[[Path], str | None], *,
          read: Callable[[Path], dict[str, object]] = read_run_fields, quiet: bool = False) -> list[str]:
    if not session_id:
        return []
    target = open_run(session_id, record=record)
    runs: list[str] = []
    if target is not None:
        owner = find_owner(resolve(str(target)))
        if owner is None:
            owner = director(target, record=record, read=read, quiet=quiet)
            if owner == session_id:
                folders.setdefault(owner, []).append(str(target))
        if owner == session_id:
            runs.append(str(target))
    seen = {resolve(run) for run in runs}
    for folder in folders.get(session_id, ()):
        resolved = resolve(folder)
        if resolved not in seen:
            seen.add(resolved)
            runs.append(folder)
    return runs


def live_run_folders(now: float, roots: Sequence[Path] | None = None) -> list[Path]:
    """Run folders whose heartbeat moved in the live window, in these roots or in all of them."""
    live: list[Path] = []
    beats = [beat for root in (run_roots() if roots is None else roots) for beat in sorted(root.glob(f"*/{HEARTBEAT}"))]
    beats.extend(folder / HEARTBEAT for folder in (unit_folders() if roots is None else ()))
    for beat in beats:
        try:
            if now - beat.stat().st_mtime < LIVE_HEARTBEAT_SECS:
                live.append(beat.parent)
        except OSError:
            continue
    return live


def moved_folder(new: Path, former: Path) -> Path:
    """The new name once it exists, else the former one while only it exists."""
    return former if not new.exists() and former.exists() else new


def move_history(now: float, state: Path | None = None) -> int:
    """Move the history folder and the run archive to their new names once, while no unit run writes.

    The usage collector reads the moved files again from the start under their new paths; every
    history row it writes is keyed by its event, so the second read adds nothing.
    """
    state = state or state_dir()
    names = ((FORMER_HISTORY_NAME, HISTORY_NAME), (FORMER_RUN_ARCHIVE_NAME, RUN_ARCHIVE_NAME))
    moves = [(state / former, state / new) for former, new in names if (state / former).exists() and not (state / new).exists()]
    if not moves:
        print("nothing to move")
        return 0
    live = live_run_folders(now)
    if live:
        print(f"not moved: {len(live)} unit run(s) are live and write history", file=sys.stderr)
        for run in live:
            print(f"  {run}", file=sys.stderr)
        return 1
    for former, new in moves:
        _ = former.rename(new)
        print(f"moved {former} to {new}")
    return 0


def _held_main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="unit_runs.py held", description="Print each run folder a session directs.")
    _ = parser.add_argument("session_id")
    _ = parser.add_argument("--root", default="", help="one run root in place of both run-folder names")
    args = parser.parse_args(argv)
    for run in held(cast(str, args.session_id), cast(str, args.root) or None):
        print(run)
    return 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "held":
        return _held_main(argv[1:])
    if argv == ["history-root"]:
        print(history_root())
        return 0
    if argv == ["move-history"]:
        return move_history(time.time())
    print("usage: unit_runs.py history-root | move-history | held <session id>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
