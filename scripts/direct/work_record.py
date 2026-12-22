"""Read and write work.json, which says what the work in a work folder is and when it ended."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import create_text_atomic, write_text_atomic

FILE = "work.json"
_ITEM = re.compile(r"[Ll](\d+)")
_ITEM_PHASE = re.compile(r"[Ll](\d+)(?!\d)")
_LIST_LINE = re.compile(r"^(?:[-*] +)?List (\d+)\b", re.MULTILINE)


class WorkKind(StrEnum):
    ITEM = "item"
    PHASE = "phase"
    STYLE = "style"
    MERGE = "merge"
    TASK = "task"


@dataclass(frozen=True)
class WorkRecord:
    """One piece of work. `end` is empty while the work is open or can start again."""

    kind: WorkKind
    id: str
    item: str
    start: str
    end: str = ""


@dataclass(frozen=True)
class NoWorkRecord:
    """The folder has no record: its work started before records existed."""


@dataclass(frozen=True)
class UnreadableWorkRecord:
    """The file exists, but it does not say what the work is."""

    reason: str


def item_name(text: str) -> str:
    """Return `L<n>` for a List item name, or refuse the text."""
    named = _ITEM.fullmatch(text.strip())
    if named is None:
        raise ValueError(f"{text!r} is not a List item name such as L2899")
    return f"L{named.group(1)}"


def inferred_item(phase_id: str, work_order: str) -> str:
    """Find the List item in a phase id such as `l2899`, then in the work order's one List line."""
    named = _ITEM_PHASE.match(phase_id)
    if named is not None:
        return f"L{named.group(1)}"
    listed = set(cast(list[str], _LIST_LINE.findall(work_order)))
    return f"L{listed.pop()}" if len(listed) == 1 else ""


def read(directory: Path) -> WorkRecord | NoWorkRecord | UnreadableWorkRecord:
    try:
        parsed = cast(object, json.loads((directory / FILE).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoWorkRecord()
    except (OSError, ValueError) as error:
        return UnreadableWorkRecord(str(error))
    if not isinstance(parsed, dict):
        return UnreadableWorkRecord("the record is not an object")
    fields = cast(dict[str, object], parsed)
    try:
        kind = WorkKind(str(fields.get("kind")))
    except ValueError as error:
        return UnreadableWorkRecord(str(error))
    texts: list[str] = []
    for name in ("id", "item", "start", "end"):
        value = fields.get(name)
        if not isinstance(value, str):
            return UnreadableWorkRecord(f"{name} is not text")
        texts.append(value)
    identity, item, start, end = texts
    if not identity or not start:
        return UnreadableWorkRecord("id or start is empty")
    return WorkRecord(kind, identity, item, start, end)


def write(directory: Path, record: WorkRecord) -> None:
    write_text_atomic(directory / FILE, _text(record))


def create(directory: Path, record: WorkRecord) -> bool:
    """Write the first record of a folder. Return False when the folder already has one."""
    return create_text_atomic(directory / FILE, _text(record))


def _text(record: WorkRecord) -> str:
    return json.dumps(asdict(record), ensure_ascii=False) + "\n"


def write_end(directory: Path, end: str) -> None:
    """Record when the work ended. A repeated end keeps the first time."""
    record = read(directory)
    match record:
        case NoWorkRecord():
            return
        case UnreadableWorkRecord():
            raise ValueError(f"{directory / FILE}: {record.reason}")
        case WorkRecord():
            if not record.end:
                write(directory, replace(record, end=end))
