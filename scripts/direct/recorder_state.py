"""Read recorder phase state without loading the recorder command."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import cast

from scripts.lib import unit_runs
from scripts.lib.recorder_snapshot import (
    STATE_FILENAME as STATE_FILENAME,
    OldRecorderState as OldRecorderState,
    read_state as read_state,
    require_current_shape as require_current_shape,
)

OPEN_PHASES_KEY = "open_phases"


@lru_cache(maxsize=256)
def _recorded_run_id(path: Path, _modified: int, _size: int, _file: int) -> str:
    """Parse one version of a state file once. The board reads every open run."""
    value = read_state(path).get("run_id")
    return value if isinstance(value, str) and value else path.parent.name


def run_id(run: Path) -> str:
    """Return the run id that the recorder saved, else the folder name."""
    path = run / STATE_FILENAME
    try:
        status = path.stat()
        return _recorded_run_id(path, status.st_mtime_ns, status.st_size, status.st_ino)
    except FileNotFoundError:
        return run.name


def run_events_path(run: Path) -> Path:
    """Return the history file of the run that uses this folder."""
    return unit_runs.history_root() / "runs" / f"{run_id(run)}.jsonl"


def open_phases(state: dict[str, object]) -> list[dict[str, object]]:
    """Return the open phases in start order."""
    raw = state.get(OPEN_PHASES_KEY)
    records = cast(list[object], raw) if isinstance(raw, list) else []
    return [cast(dict[str, object], item) for item in records if isinstance(item, dict)]


def open_instance_ids(phases: list[dict[str, object]]) -> set[str]:
    """Return the instance ids of the open phases."""
    return {value for phase in phases if isinstance(value := phase.get("instance_id"), str)}


def open_phase_ids(state: dict[str, object]) -> list[str]:
    return [value for phase in open_phases(state) if isinstance(value := phase.get("id"), str)]


def only_open_phase(state: dict[str, object]) -> dict[str, object] | None:
    """Select the only open phase or require a name when several are open."""
    phases = open_phases(state)
    if len(phases) > 1:
        names = ", ".join(open_phase_ids(state))
        raise SystemExit(f"Several phases are open ({names}). Name one with --phase-id.")
    return phases[0] if phases else None


def read_open_phases(session_dir: Path) -> list[dict[str, object]]:
    """Read atomically published recorder state. A missing file has no open phases."""
    path = session_dir / STATE_FILENAME
    try:
        state = read_state(path)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError, UnicodeError) as error:
        raise ValueError(f"Unable to read progress state {path}: {error}") from error
    return open_phases(state)


def read_open_phase_ids(session_dir: Path) -> list[str]:
    return [value for phase in read_open_phases(session_dir) if isinstance(value := phase.get("id"), str)]
