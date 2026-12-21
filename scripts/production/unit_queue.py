#!/usr/bin/env python3
"""Store the work a unit director plans to do outside its plan."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, TypedDict, cast

from scripts.lib import atomic_file, file_lock
from scripts.list_stop import admission
from scripts.production import staff, unit_queue_map


def state_path(staff_id: staff.StaffId) -> Path:
    return unit_queue_map.state_root() / f"{staff_id}.json"


@contextmanager
def locked(staff_id: staff.StaffId) -> Generator[None]:
    """Hold one unit queue, then the List admission. An owner move takes them in the same order."""
    path = state_path(staff_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")), admission.operation():
        yield


class QueuedItem(NamedTuple):
    """One queued item; after names the work it waits on, or is empty."""

    text: str
    after: str = ""


class StoredItem(TypedDict):
    text: str
    after: str


def read_items(staff_id: staff.StaffId) -> list[QueuedItem]:
    """Read the queue; an item is text, or an object with text and the work it waits on."""
    path = state_path(staff_id)
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{path}: expected a list of queued items")
    items: list[QueuedItem] = []
    for entry in cast(list[object], value):
        if isinstance(entry, dict):
            fields = cast(dict[str, object], entry)
            text, after = fields.get("text"), fields.get("after")
        else:
            text, after = entry, ""
        if not isinstance(text, str) or not text.strip() or not isinstance(after, str):
            raise ValueError(f"{path}: expected nonempty text for each queued item")
        items.append(QueuedItem(text, after))
    return items


def read(staff_id: staff.StaffId) -> list[str]:
    return [item.text for item in read_items(staff_id)]


def stored(item: QueuedItem) -> str | StoredItem:
    return {"text": item.text, "after": item.after} if item.after else item.text


def shown(item: QueuedItem) -> str:
    return f"{item.text} (after {item.after})" if item.after else item.text


def rename_dependencies(identity: staff.StaffId, old: str, new: str) -> bool:
    """Update phase references in every unit queue under its write lock. The List names items, which keep their number."""
    changed = False
    for path in sorted(state_path(identity).parent.glob("*.json")):
        if path.name.endswith(unit_queue_map.MAP_SUFFIX):
            continue
        owner = staff.StaffId(path.stem)
        with locked(owner):
            if unit_queue_map.read(owner) is not unit_queue_map.WorkSource.OLD:
                continue
            items = read_items(owner)
            updated: list[QueuedItem] = []
            for item in items:
                unit, slash, phase = item.after.partition("/")
                if unit == old and slash and phase and "/" not in phase:
                    item = QueuedItem(item.text, f"{new}/{phase}")
                updated.append(item)
            if updated != items:
                atomic_file.write_text_atomic(path, json.dumps([stored(item) for item in updated], ensure_ascii=False) + "\n")
                changed = True
    return changed


def _entry(text: str, after: str) -> tuple[str, str]:
    """Check the words of an add."""
    words, work = " ".join(text.split()), after.strip()
    if not words:
        raise ValueError("the queued item must contain text")
    if len(work.split()) > 1:
        raise ValueError("--after names one commit, branch, or <unit>/<phase>")
    return words, work


def _change_file(command: str, staff_id: staff.StaffId, added: QueuedItem) -> list[QueuedItem]:
    """Do one command on the old queue file and give the entries that remain."""
    items = [] if command == "clear" else read_items(staff_id)
    if command == "show":
        return items
    if command == "add":
        items.append(added)
    elif command == "done":
        items = items[1:]
    try:
        atomic_file.write_text_atomic(state_path(staff_id),
                                      json.dumps([stored(item) for item in items], ensure_ascii=False) + "\n")
    except atomic_file.AtomicDurabilityUnconfirmed as error:
        print(f"unit_queue: warning: {error}", file=sys.stderr)
    return items


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    _ = add.add_argument("--text", required=True)
    _ = add.add_argument("--after", default="",
                         help="the work this item waits on: a commit, a branch, or <unit>/<phase>")
    for command in ("done", "clear", "show"):
        _ = commands.add_parser(command)
    args = parser.parse_args(arguments)
    command = cast(str, args.command)
    try:
        row = staff.local_snapshot().by_current_session(staff.caller_identity())
        if row is None or row.kind != "unit":
            raise ValueError("this session has no unit director staff row")
        words, after = _entry(cast(str, args.text), cast(str, args.after)) if command == "add" else ("", "")
        with locked(row.id):
            rows = unit_queue_map.read(row.id)
            if isinstance(rows, unit_queue_map.WorkSource):
                lines = [shown(item) for item in _change_file(command, row.id, QueuedItem(words, after))]
            else:
                # The List code is large, and an owner with the old source does not need it.
                from scripts.production import unit_queue_list

                lines = unit_queue_list.run(command, row, rows, words, after)
        print("\n".join(f"{index}. {line}" for index, line in enumerate(lines, 1)) or "—")
        return 0
    except (OSError, ValueError) as error:
        print(f"unit_queue: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
