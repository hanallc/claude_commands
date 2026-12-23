#!/usr/bin/env python3
"""Read the work of a staff member for its session.

natedev holds the queues and the map that selects the List. The Mac asks natedev for each read.
Usage: session_work.py text|queue <staff id>
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TypedDict, cast

from scripts.lib.ssh_command import NatedevSilent
from scripts.production import staff, unit_queue_map
from scripts.production.development_roles import base_kind


class QueueSource(StrEnum):
    """The place that gives an owner its work."""

    OLD = "old queue"
    LIST = "List"
    UNKNOWN = "unknown"
    SILENT = "natedev does not answer"


@dataclass(frozen=True)
class QueueWork:
    """The first work that an owner can do now, or the reason why the read failed. Each text can be empty."""

    source: QueueSource
    evidence: str = ""
    error: str = ""


class _QueueAnswer(TypedDict):
    source: str
    evidence: str
    error: str


def text(row: staff.StaffRow | None) -> str:
    """Show the List work of a member at session start."""
    if (row is None or base_kind(row.kind) == "worker" or isinstance(row.paused, staff.Paused)
            or row.awaits_legacy_removal):
        return ""
    try:
        return _text(row) if staff.is_owner() else _ask("text", row.id).rstrip("\n")
    except NatedevSilent as error:
        return f"{_one_line(error)}. Run the_list.py queue --owner {row.id} when natedev answers."
    except Exception as error:
        return f"Cannot read the List ({_one_line(error)}). Run the_list.py queue --owner {row.id}"


def _text(row: staff.StaffRow) -> str:
    if not unit_queue_map.moved(row.id):
        return ""
    from scripts.production import owner_work
    rows = owner_work.read(row.id)
    reminder = (f"Run the_list.py queue --owner {row.id} after a message that an item can start "
                + "or belongs to you.")
    if not rows:
        return f"{row.name} has no work on the List.\n{reminder}"
    lines = [f"List work for {row.name} (item, title, state, place, step, action, reasons)"]
    for work in rows:
        place = str(work.place) if isinstance(work.place, int) else ""
        step = owner_work.step_text(work)
        lines.append("\t".join((work.item.id, work.item.title, work.state.value, place, step,
                                owner_work.action_text(work), owner_work.reason_text(work))))
    style = ("For 'take-style-tickets', run the refill of docs/direct/style_unit.md. "
             if any(owner_work.action_text(work) == "take-style-tickets" for work in rows) else "")
    lines.append("Continue rows with 'continue' unless they await a merge or proof. "
                 + "For 'take', run the_list.py take L<n>. "
                 + "For 'take-design', run the_list.py design-take --id L<n> --run <design run>. "
                 + "For 'continue-design', continue the design of that item. " + style + "Start nothing else. " + reminder)
    return "\n".join(lines)


def queue(owner: staff.StaffId) -> QueueWork:
    """Find work that can continue in the queue of an owner. Rows in Merging or Proving wait for other work."""
    try:
        if staff.is_owner():
            return _queue(owner)
        answer = cast(_QueueAnswer, json.loads(_ask("queue", owner)))
        return QueueWork(QueueSource(answer["source"]), answer["evidence"], answer["error"])
    except NatedevSilent as error:
        return QueueWork(QueueSource.SILENT, error=_one_line(error))
    except (OSError, ValueError, KeyError, TypeError) as error:
        return QueueWork(QueueSource.UNKNOWN, error=_one_line(error))


def _queue(owner: staff.StaffId) -> QueueWork:
    if not unit_queue_map.moved(owner):
        from scripts.production import unit_queue
        path = unit_queue.state_path(owner)
        try:
            return QueueWork(QueueSource.OLD, f"{path}: queued work" if unit_queue.read_items(owner) else "")
        except (OSError, ValueError) as error:
            return QueueWork(QueueSource.OLD, error=f"{path}: {_one_line(error)}")
    try:
        from scripts.production import owner_work
        from scripts.production.list_records import WorkStep
        from scripts.production.work_read import WorkAction
        for work in owner_work.read(owner):
            if (work.action not in (WorkAction.NOTHING, WorkAction.TAKE_STYLE_TICKETS)
                    and work.step not in (WorkStep.MERGING, WorkStep.PROVING)):
                return QueueWork(QueueSource.LIST, f"{work.item.id} {owner_work.action_text(work)}")
        return QueueWork(QueueSource.LIST)
    except Exception as error:
        return QueueWork(QueueSource.LIST, error=f"List work: {_one_line(error)}")


def _ask(command: str, owner: staff.StaffId) -> str:
    done = staff.natedev_read(__file__, [command, owner])
    if done.returncode:
        raise OSError(f"natedev: {' '.join(done.stderr.split()) or f'exit code {done.returncode}'}")
    return done.stdout


def _one_line(error: Exception) -> str:
    return " ".join(str(error).splitlines()) or type(error).__name__


def main(argv: list[str]) -> int:
    """Answer the Mac on natedev."""
    match argv:
        case ["text", identity]:
            print(text(staff.snapshot().by_id(staff.StaffId(identity))))
        case ["queue", identity]:
            print(json.dumps(asdict(queue(staff.StaffId(identity)))))
        case _:
            print("usage: session_work.py text|queue <staff id>", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
