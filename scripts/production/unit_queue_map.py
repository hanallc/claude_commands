"""Keep the queue map of an owner whose work source is the List (List 1103).

An owner with no map file uses its old queue file. The file is thus the source setting, and the restore of a List
stop puts the old source back when it removes the file. The map keeps one row for each entry, in order. Its items
keep the state of the work: a row is open while its item has no "queue done" entry for the row.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import atomic_file
from scripts.production import staff

MAP_SUFFIX = ".list.json"


def state_root() -> Path:
    """The folder of the unit queues, their maps and their locks."""
    return Path(os.environ.get("UNIT_QUEUE_STATE_DIR", "~/.local/state/unit-queue")).expanduser()


def map_path(owner: staff.StaffId) -> Path:
    return state_root() / f"{owner}{MAP_SUFFIX}"


def moved(owner: staff.StaffId) -> bool:
    """The first atomic map write selects the List as the work source."""
    return map_path(owner).exists()


class WorkSource(Enum):
    OLD = "the old queue file"


class NotMoved(Enum):
    """The owner dropped the entry, or its work was no longer valid at the move."""

    DROPPED = "not moved"


@dataclass(frozen=True)
class NamedItem:
    """An item that existed before its queue entry."""

    number: int


@dataclass(frozen=True)
class MadeItem:
    """An item that the queue entry made. While it is pending, its item or its place can be missing."""

    number: int
    pending: bool = False


type RowItem = NamedItem | MadeItem | NotMoved


@dataclass(frozen=True)
class QueueRow:
    """One queue entry; after names the work it waits on, or is empty."""

    number: int
    words: str
    after: str
    item: RowItem


class _StoredRow(TypedDict):
    row: int
    words: str
    after: str
    item: int | None
    made: bool
    pending: bool


class _StoredMap(TypedDict):
    rows: list[_StoredRow]


def read(owner: staff.StaffId) -> tuple[QueueRow, ...] | WorkSource:
    """Read the map. Hold the unit queue lock and the List admission, because an owner move writes the first map."""
    path = map_path(owner)
    try:
        saved = cast(_StoredMap, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return WorkSource.OLD
    try:
        return tuple(_row(row) for row in saved["rows"])
    except (KeyError, TypeError) as error:
        raise ValueError(f"{path}: invalid queue map") from error


def _row(saved: _StoredRow) -> QueueRow:
    number = saved["item"]
    item = (NotMoved.DROPPED if number is None else MadeItem(number, saved["pending"]) if saved["made"]
            else NamedItem(number))
    return QueueRow(saved["row"], saved["words"], saved["after"], item)


def save(owner: staff.StaffId, rows: tuple[QueueRow, ...]) -> None:
    """Write the map. The first write also changes the owner's work source to the List."""
    stored: _StoredMap = {"rows": [
        {"row": row.number, "words": row.words, "after": row.after,
         "item": None if isinstance(row.item, NotMoved) else row.item.number,
         "made": isinstance(row.item, MadeItem), "pending": isinstance(row.item, MadeItem) and row.item.pending}
        for row in rows]}
    atomic_file.write_text_atomic(map_path(owner), json.dumps(stored, ensure_ascii=False, indent=1) + "\n")


def row_key(owner: staff.StaffId, row: QueueRow) -> str:
    """Name the row in the "queue done" entry of its item."""
    return f"{owner}/{row.number}"
