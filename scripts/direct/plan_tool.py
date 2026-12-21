#!/usr/bin/env python3
"""Save a sequenced plan document. This is the only command that writes one (List 1103, rules 12 and 13).

Edit a copy of the document, then save the copy. The save gives each new line the next List number and writes the
document once, so each line has its number before a person sees the revision. The approval makes the items later.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import sys
from enum import StrEnum
from pathlib import Path

from scripts.direct import plan_sequence
from scripts.direct.plan_sequence import PlanError, SequencedPlan
from scripts.lib import atomic_file, conf
from scripts.list_stop import admission
from scripts.production import list_records, record_store, staff, the_list, unit_queue_map

NO_DOCUMENT = "none"


class PlanFormat(StrEnum):
    """The format of the plans that an owner writes."""

    PHASED = "phased"
    SEQUENCED = "sequenced"


def owner_format(owner: staff.StaffId) -> PlanFormat:
    """An owner writes sequenced plans after its work moves to the List."""
    old = unit_queue_map.read(owner) is unit_queue_map.WorkSource.OLD
    return PlanFormat.PHASED if old else PlanFormat.SEQUENCED


def _caller_format() -> PlanFormat:
    row = staff.local_snapshot().by_current_session(staff.caller_identity())
    if row is None:
        raise PlanError("this session has no staff row")
    return owner_format(row.id)


def current(path: Path) -> SequencedPlan | None:
    """Read the saved revision, or None before the first save."""
    try:
        return plan_sequence.read(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def revision(plan: SequencedPlan | None) -> str:
    return NO_DOCUMENT if plan is None else plan.revision


def save(path: Path, text: str, base: str) -> SequencedPlan:
    """Number the new lines of the text and write it over the revision that the caller edited."""
    with admission.operation():
        saved = current(path)
        _same_revision(path, saved, base)
        draft = plan_sequence.read(text)
        if not draft.lines:
            raise PlanError('the plan has no line; write "### Item — <title>" for each result')
        plan_sequence.check_order(draft)
        keeper = _keeper()
        _known_numbers(keeper, draft, saved)
        count = len(draft.without_number)
        reserved = the_list.reserve_numbers(keeper, count) if count else ()
        numbered = plan_sequence.read(draft.with_numbers(tuple(number.number for number in reserved)))
        atomic_file.write_text_atomic(path, numbered.text,
                                      before_replace=lambda: _same_revision(path, current(path), base))
    return numbered


def _same_revision(path: Path, saved: SequencedPlan | None, base: str) -> None:
    if revision(saved) != base:
        raise PlanError(f"{path} changed after you read it; its revision is {revision(saved)}. "
                        + "Put your change in a new copy and save that")


def _known_numbers(keeper: staff.StaffId, draft: SequencedPlan, saved: SequencedPlan | None) -> None:
    """A number comes from the saved document or from an item that exists. The tool gives each other number."""
    known = frozenset(() if saved is None else saved.numbers)
    store = list_records.item_store(keeper)
    for number in draft.numbers:
        if number not in known and not store.path(f"L{number}").exists():
            raise PlanError(f'item {number} does not exist; write "### Item — <title>" for a new line')


def _keeper() -> staff.StaffId:
    keeper = record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot())
    if keeper is None:
        raise PlanError("The List has no active producer.")
    return keeper.id


def show(plan: SequencedPlan | None) -> str:
    rows = [f"revision {revision(plan)}"]
    for line in () if plan is None else plan.lines:
        after = ", ".join(f'"{entry.title}"' if isinstance(entry, plan_sequence.LineTitle) else f"item {entry}"
                          for entry in line.after)
        name = "no number" if line.number is None else f"item {line.number}"
        rows.append(f"{name} — {line.title}" + (f" (after {after})" if after else ""))
    return "\n".join(rows)


class _Arguments(argparse.Namespace):
    command: str = ""
    plan: Path = Path()
    draft: Path = Path()
    revision: str = ""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("format", help="print the format of the new plans of this session")
    shown = commands.add_parser("show", help="print the revision and the lines of the document")
    saved = commands.add_parser("save", help="number the new lines of the copy and write the document")
    for command in (shown, saved):
        _ = command.add_argument("--plan", type=Path, required=True, help="the plan document")
    _ = saved.add_argument("--from", dest="draft", type=Path, required=True, help="the copy that you edited")
    _ = saved.add_argument("--revision", required=True,
                           help=f'the revision that "show" printed when you made the copy; "{NO_DOCUMENT}" for a new document')
    arguments = parser.parse_args(argv, namespace=_Arguments())
    try:
        if arguments.command == "format":
            print(_caller_format())
        elif arguments.command == "show":
            print(show(current(arguments.plan)))
        else:
            print(show(save(arguments.plan, arguments.draft.read_text(encoding="utf-8"), arguments.revision)))
    except (ValueError, OSError) as error:
        print(f"plan_tool: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
