"""Pane start records (List 3003).

A launcher records each pane that it opens before it types the agent command.
The record proves that the pane was opened for an agent when the start fails before a launch record exists.
The pane sweep closes such a pane after the start deadline and forgets the records of panes that are gone.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from scripts.herdr.launch_records import record_directory
from scripts.lib.atomic_file import write_text_atomic

FOLDER = "pane-starts"


class _StartFields(TypedDict, total=False):
    name: object
    deadline: object


@dataclass(frozen=True)
class PaneStart:
    name: str
    deadline: float


def _folder(session: str) -> Path:
    return record_directory() / FOLDER / session


def record(session: str, pane: str, name: str, start_seconds: float) -> None:
    """Record that this pane is opened for the named agent, before the agent command runs."""
    deadline = time.time() + start_seconds
    folder = _folder(session)
    folder.mkdir(parents=True, exist_ok=True)
    write_text_atomic(folder / f"{pane}.json", json.dumps({"name": name, "deadline": deadline}) + "\n")


def read(session: str) -> dict[str, PaneStart]:
    """Read the start record of each pane. An unreadable record counts as absent."""
    starts: dict[str, PaneStart] = {}
    folder = _folder(session)
    if not folder.is_dir():
        return starts
    for path in folder.glob("*.json"):
        try:
            value = cast(object, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            fields = cast(_StartFields, cast(object, value))
            name, deadline = fields.get("name"), fields.get("deadline")
            if isinstance(name, str) and isinstance(deadline, (int, float)):
                starts[path.stem] = PaneStart(name, float(deadline))
    return starts


def forget(session: str, pane: str) -> None:
    (_folder(session) / f"{pane}.json").unlink(missing_ok=True)
