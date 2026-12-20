#!/usr/bin/env python3
"""Print the run folder that this director uses: its open run, else the unit folder in its session folder.

prepare_session.sh stores the printed folder as the run pointer. A stop at any step leaves the folder readable,
and the next call continues. With no session root it prints nothing, and prepare_session.sh uses the former root.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import os
import sys
from pathlib import Path

from scripts.direct import pass_record, progress_history, recorder_state
from scripts.lib import build_folders, session_folder, unit_runs
from scripts.production import staff


class PrepareRefused(ValueError):
    pass


def _continued_run(row: staff.StaffRow) -> Path | None:
    """Return the member's open run, or None after a recorded run end is complete."""
    if not isinstance(row.run, staff.OpenRun) or not row.run.path.is_dir():
        return None
    run = row.run.path
    if not unit_runs.terminal_run(unit_runs.read_run_fields(run, strict=True)):
        return run
    ended = progress_history.end_run(run, progress_history.RetryRunEnd.RECOVER)
    if isinstance(ended, unit_runs.RunExecutionBlocker):
        raise PrepareRefused(f"{run}: the last run end remains pending. {ended.reason}.")
    return None


def _set_other_run_aside(run: Path, owner: str) -> None:
    """Keep this member's open state. Move an ended state, or the state of a former member with the same name."""
    with pass_record.recorder_lock_path(run).open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not (run / unit_runs.STATE_FILE).exists():
            return
        fields = unit_runs.read_run_fields(run, strict=True)
        if unit_runs.terminal_run(fields) or pass_record.string(fields.get(unit_runs.OWNER_FIELD)) != owner:
            recorder_state.set_ended_run_aside(run)


def prepare(session_id: str) -> Path | None:
    """Find or make the run folder. None means that the machine has no session root."""
    record = staff.initial_snapshot()
    row = record.by_current_session(session_id) if session_id else None
    if row is not None and (run := _continued_run(row)) is not None:
        return run
    folder = session_folder.caller_folder()
    if folder is None:
        return None
    run = folder / session_folder.UNIT
    for other in staff.initial_snapshot().rows:
        if (row is None or other.id != row.id) and unit_runs.points_to_run(other, run):
            raise PrepareRefused(f"{run}: {other.name} has an open run in this folder")
    run = build_folders.create_build_folder(
        build_folders.StableOwnerFolder(run.name, build_folders.ExplicitBuildParent(folder)))
    _set_other_run_aside(run, row.id if row is not None else "")
    return run


def main() -> int:
    session_id = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    try:
        run = prepare(session_id)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    if run is not None:
        print(run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
