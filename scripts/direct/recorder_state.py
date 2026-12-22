"""Read recorder phase state without loading the recorder command."""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import cast

from scripts.lib import unit_runs
from scripts.lib.recorder_snapshot import (
    STATE_FILENAME as STATE_FILENAME,
    OldRecorderState as OldRecorderState,
    read_state as read_state,
    require_current_shape as require_current_shape,
)

OPEN_PHASES_KEY = "open_phases"
# The folder name of each phase in a unit that has no run level.
WORK_NAMES_KEY = "work_names"
# A unit that has no run level keeps the state of each ended run here, with the run id as its name.
ENDED_RUNS_DIR = "ended_runs"


@dataclass(frozen=True)
class RunNames:
    """The names that the recorder saved for a run and its work folders."""

    run_id: str
    work: Mapping[str, str]


@lru_cache(maxsize=256)
def _recorded_names(path: Path, _modified: int, _size: int, _file: int) -> RunNames:
    """Parse one version of a state file once. The board reads every open run."""
    state = read_state(path)
    value, raw = state.get("run_id"), state.get(WORK_NAMES_KEY)
    names = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    return RunNames(value if isinstance(value, str) and value else path.parent.name, MappingProxyType(
        {phase: name for phase, name in names.items() if isinstance(name, str) and name}))


def _names(run: Path) -> RunNames:
    path = run / STATE_FILENAME
    try:
        status = path.stat()
    except FileNotFoundError:
        ended = _last_ended_run(run)
        if ended is None:
            return RunNames(run.name, MappingProxyType({}))
        path, status = ended
    return _recorded_names(path, status.st_mtime_ns, status.st_size, status.st_ino)


def _last_ended_run(run: Path) -> tuple[Path, os.stat_result] | None:
    """Find the state that a new start of this unit folder continues from."""
    states = [(path, path.stat()) for path in (run / ENDED_RUNS_DIR).glob("*.json")]
    return max(states, key=lambda state: state[1].st_mtime_ns, default=None)


def set_ended_run_aside(run: Path) -> None:
    """Move the state of the last run out of the way. One rename, so a stop leaves a readable state."""
    folder = run / ENDED_RUNS_DIR
    folder.mkdir(mode=0o700, exist_ok=True)
    _ = (run / STATE_FILENAME).rename(folder / f"{run_id(run)}.json")


def run_id(run: Path) -> str:
    """Return the run id that the recorder saved, else the folder name."""
    return _names(run).run_id


def work_names(run: Path) -> Mapping[str, str]:
    """Return the saved work folder name of each phase."""
    return _names(run).work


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
