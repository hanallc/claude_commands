"""Read each session folder's size, held folders and state for the Disks page."""
from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePath
from typing import Literal, TypedDict

from scripts.disks.measure import SizeReport, SizeSample
from scripts.lib import scratch, session_folder
from scripts.message import session_records

State = Literal["running", "ended", "unknown"]


class HeldFolder(TypedDict):
    name: str
    task: str
    # The task ended, and unsaved work keeps the folder.
    ended: bool


class SessionRow(TypedDict):
    name: str
    size: int | None
    measured_at: int | None
    held: list[HeldFolder]
    state: State


class SessionReport(TypedDict):
    root: str
    sessions: list[SessionRow]


def session_states(registry: session_records.RegistryRead) -> Callable[[str], State]:
    """Each session's state from one read of the session registry."""
    def state(session_id: str) -> State:
        observed = session_records.session_liveness(session_id, registry)
        if isinstance(observed, session_records.LiveSessionProcess):
            return "running"
        return "ended" if isinstance(observed, session_records.SessionNotLive) else "unknown"

    return state


def held_folders(folder: Path, holds: Mapping[str, scratch.Hold]) -> list[HeldFolder]:
    """The folders that a hold keeps in a session folder, by their path in it."""
    real = PurePath(os.path.realpath(folder))
    return sorted(({"name": str(PurePath(path).relative_to(real)), "task": hold["task"], "ended": hold["ended"] > 0}
                   for path, hold in holds.items() if real in PurePath(path).parents),
                  key=lambda held: held["name"])


def read_sessions(root: Path, folders: Sequence[session_folder.SessionFolder], report: SizeReport,
                  holds: Mapping[str, scratch.Hold], state: Callable[[str], State]) -> SessionReport:
    """Each session folder under root, largest first, with its held folders and whether its session runs."""
    samples: dict[str, SizeSample] = {}
    session_prefix = str(root).rstrip("/") + "/"
    for tracked in sorted(report["roots"], key=lambda tracked: len(tracked["path"])):
        samples.update((path, sample) for path, sample in tracked["folders"].items() if path.startswith(session_prefix))
    rows: list[SessionRow] = []
    for folder, record in folders:
        sample = samples.get(str(folder))
        rows.append({"name": folder.name, "size": sample["bytes"] if sample else None,
                     "measured_at": sample["measured_at"] if sample else None, "held": held_folders(folder, holds),
                     "state": state(record["session_id"]) if record and record["session_id"] else "unknown"})
    rows.sort(key=lambda row: (-(row["size"] or 0), row["name"]))
    return {"root": str(root), "sessions": rows}


def session_report(root: Path, folders: Sequence[session_folder.SessionFolder], report: SizeReport) -> SessionReport:
    """The report of the session folders that one read of root found."""
    return read_sessions(root, folders, report, scratch.holds(),
                         session_states(session_records.read_registry()))
