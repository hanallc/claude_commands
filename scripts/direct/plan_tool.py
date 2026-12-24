#!/usr/bin/env python3
"""Number new results in a sequenced plan after the author edits the document (List 1103)."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import os
import sys
from enum import StrEnum
from pathlib import Path

from scripts.direct import plan_sequence, work_record
from scripts.direct.plan_sequence import SequencedPlan
from scripts.lib import atomic_file, conf, ssh_command
from scripts.list_stop import admission
from scripts.production import list_records, plan_document, record_store, staff, the_list, unit_queue_map


class PlanFormat(StrEnum):
    """The format of the plans that an owner writes."""

    PHASED = "phased"
    SEQUENCED = "sequenced"


def owner_format(owner: staff.StaffId) -> PlanFormat:
    """An owner writes sequenced plans after its work moves to the List."""
    return PlanFormat.SEQUENCED if unit_queue_map.map_path(owner).exists() else PlanFormat.PHASED


def _caller_format() -> PlanFormat:
    row = staff.local_snapshot().by_current_session(staff.caller_identity())
    return PlanFormat.PHASED if row is None else owner_format(row.id)


class _DocumentChanged(Exception):
    """Another edit reached the document before the rename."""


def _number_lines(path: Path, keeper: staff.StaffId) -> SequencedPlan:
    reserved: list[int] = []
    while True:
        original = path.read_text(encoding="utf-8")
        plan = plan_sequence.read(original)
        count = len(plan.without_number)
        if not count:
            return plan

        # Another edit can use a number that this save already reserved.
        used = set(plan.numbers)
        used.update(line.number for line in plan.unread_lines if line.number is not None)
        available = [number for number in reserved if number not in used]
        while len(available) < count:
            more = the_list.reserve_numbers(keeper, count - len(available))
            reserved.extend(entry.number for entry in more)
            available.extend(entry.number for entry in more if entry.number not in used)
        text = plan.with_numbers(tuple(available[:count]))

        def check_text() -> None:
            if path.read_text(encoding="utf-8") != original:
                raise _DocumentChanged

        try:
            atomic_file.write_text_atomic(path, text, before_replace=check_text)
        except _DocumentChanged:
            continue
        return plan_sequence.read(text)


def save(path: Path) -> str:
    """Number new results and report problems without rejecting the document."""
    return _save(path, "", "")


@admission.admitted
def _save(path: Path, item: str, run: str) -> str:
    keeper = record_store.list_keeper_row(conf.read_or_repository("console"), staff.snapshot()).id
    plan = _number_lines(path, keeper)
    rows = [show(plan)]
    for problem in plan_sequence.order_problems(plan):
        rows.append(f'"{problem.title}" — {problem.reason}')
    store = list_records.item_store(keeper)
    seen: set[int] = set()
    for line in plan.lines:
        number = line.number
        if number is None or number in seen:
            continue
        seen.add(number)
        if not os.path.exists(store.path(f"L{number}")):
            rows.append(f'"{line.title}" has number {number} but no List item, which is normal before approval.')
    for unread in plan.unread_lines:
        rows.append(f'"{unread.text.splitlines()[0]}" — {unread.reason}')
    if item:
        linked = plan_document.save_document(keeper, item, path, run)
        ready = " — design ready" if isinstance(linked.design, list_records.DesignReady) else ""
        rows.append(f"{linked.id} — {plan_document.document(linked)}{ready}")
    return "\n".join(rows)


def show(plan: SequencedPlan) -> str:
    rows = [f"revision {plan.revision}"]
    for line in plan.lines:
        after = ", ".join(f'"{entry.title}"' if isinstance(entry, plan_sequence.LineTitle) else f"item {entry}"
                          for entry in line.after)
        name = "no number" if line.number is None else f"item {line.number}"
        owner = f"owner {line.owner}" if line.owner else "no owner"
        rows.append(f"{name} — {line.title} ({owner})" + (f" (after {after})" if after else ""))
    return "\n".join(rows)


class _Arguments(argparse.Namespace):
    command: str = ""
    plan: Path = Path()
    item: str = ""
    run: str | None = None


def main(argv: list[str]) -> int:
    """Save a linked document and read the owner's format on natedev, because the List and the queue maps are there."""
    linked = argv[:1] == ["save"] and any(argument.partition("=")[0] == "--item" for argument in argv)
    if linked:
        return staff.record_command(__file__, argv, _local_main)
    if argv[:1] == ["format"] and not staff.is_owner():
        try:
            return ssh_command.show(staff.natedev_read(__file__, argv))
        except ssh_command.NatedevSilent as error:
            print(f"plan_tool: {error}", file=sys.stderr)
            return 1
    return _local_main(argv)


def _local_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("format", help="print the format of the new plans of this session")
    shown = commands.add_parser("show", help="print the revision and the lines of the document")
    saved = commands.add_parser("save", help="number new results in the document")
    _ = saved.add_argument("--item", type=work_record.item_name, help="link the document to this Plan item")
    _ = saved.add_argument("--run", help="finish this design run")
    for command in (shown, saved):
        _ = command.add_argument("--plan", type=Path, required=True, help="the plan document")
    arguments = parser.parse_args(argv, namespace=_Arguments())
    if arguments.run is not None and not arguments.item:
        parser.error("--run requires --item")
    try:
        if arguments.command == "format":
            print(_caller_format())
        elif arguments.command == "show":
            print(show(plan_sequence.read(arguments.plan.read_text(encoding="utf-8"))))
        else:
            print(_save(arguments.plan, arguments.item, arguments.run or ""))
    except (ValueError, OSError) as error:
        print(f"plan_tool: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
