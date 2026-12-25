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
from pathlib import Path
from typing import NamedTuple, TypedDict, cast

from scripts.list_stop.admission import admitted
from scripts.lib import atomic_file, file_lock
from scripts.production import staff, unit_queue_map


def state_path(staff_id: staff.StaffId) -> Path:
    return unit_queue_map.state_root() / f"{staff_id}.json"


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
    """Update phase references only in queues that still use the old file."""
    changed = False
    for path in sorted(state_path(identity).parent.glob("*.json")):
        if path.name.endswith(unit_queue_map.MAP_SUFFIX):
            continue
        with file_lock.exclusive(path.with_suffix(".lock")):
            changed = _rename_in_queue(path, old, new) or changed
    return changed


@admitted
def _rename_in_queue(path: Path, old: str, new: str) -> bool:
    owner = staff.StaffId(path.stem)
    if unit_queue_map.map_path(owner).exists():
        return False
    items = read_items(owner)
    updated: list[QueuedItem] = []
    for item in items:
        unit, slash, phase = item.after.partition("/")
        if unit == old and slash and phase and "/" not in phase:
            item = QueuedItem(item.text, f"{new}/{phase}")
        updated.append(item)
    if updated != items:
        atomic_file.write_text_atomic(path, json.dumps([stored(item) for item in updated], ensure_ascii=False) + "\n")
        return True
    return False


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
        path = state_path(row.id)
        if command == "show" and not unit_queue_map.map_path(row.id).exists():
            lines = [shown(item) for item in read_items(row.id)]
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with file_lock.exclusive(path.with_suffix(".lock")):
                lines = _edit_queue(row, command, args)
        print("\n".join(f"{index}. {line}" for index, line in enumerate(lines, 1)) or "—")
        return 0
    except (OSError, ValueError) as error:
        print(f"unit_queue: {error}", file=sys.stderr)
        return 1


@admitted
def _edit_queue(row: staff.StaffRow, command: str, args: argparse.Namespace) -> list[str]:
    rows = unit_queue_map.read(row.id)
    items = read_items(row.id) if rows is unit_queue_map.WorkSource.OLD and command != "clear" else []
    text, after = "", ""
    if command == "add":
        text = " ".join(cast(str, args.text).split())
        after = cast(str, args.after).strip()
        if not text:
            raise ValueError("the queued item must contain text")
        if len(after.split()) > 1:
            raise ValueError("--after names one commit, branch, or <unit>/<phase>")
    if not isinstance(rows, unit_queue_map.WorkSource):
        from scripts.production import unit_queue_list

        return unit_queue_list.run(command, row, rows, text, after)
    if command == "show":
        return [shown(item) for item in items]
    if command == "add":
        items.append(QueuedItem(text, after))
    elif command == "done":
        items = items[1:]
    try:
        atomic_file.write_text_atomic(state_path(row.id), json.dumps([stored(item) for item in items], ensure_ascii=False) + "\n")
    except atomic_file.AtomicDurabilityUnconfirmed as error:
        print(f"unit_queue: warning: {error}", file=sys.stderr)
    return [shown(item) for item in items]


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
