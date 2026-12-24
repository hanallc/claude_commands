#!/usr/bin/env python3
"""The one item /next shows from the four lists the user works through, and moving an item to the end.

    next_item.py show [--production NAME] [--kind change|proposal|efficiency|question] [--order urgent|oldest|newest] [--all-below]
    next_item.py show --id C1535|<list>/C1535 [--production NAME]
    next_item.py move-to-end --kind change|proposal|efficiency|question [--production NAME] [--all-below]

`show` prints the item's kind on the first line, then the item as its list prints it, and pins it
(urgency.py). With a kind it takes that list's first item; with none, the first across the four
lists (`urgency.top_across`). The order is urgency.py's: `urgent` (the default) or `oldest` or
`newest`. It prints one item and never the one after it. With `--id` it prints that change row
and pins nothing; a row with a verdict, or an ID on no list, prints one line that says so.

`move-to-end` moves the item /next last showed from that list to the end of the list, so the next
`show` takes another item. It shows nothing after it.

Every kind needs the production: --production, else the calling showrunner's. Each kind shows the
items of that production only: never of the production above it, and not of the productions below
it, whose showrunners show their own (user, 2026-10-27). `--all-below` adds every production below
it, at any depth, and pins under its own names, so it never moves the item the default shows. A
change row belongs to the production its Production cell names, and a row without one to its
list's production. Earlier lists stay in the queue after attachment. Current-list rows keep their
IDs and pins; other rows name their list in their IDs. Efficiency reads the Efficiency ledger line of each of those
docs; a production with none has no efficiency items. A list that cannot be read is left out, with
one line on stderr.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import sys
from collections.abc import Callable, Iterable
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, TypeVar, cast

from scripts.list_stop.admission import admitted
from scripts.production import change_review, item_changes
from scripts.production.store_owner import document_id
from scripts.production import staff
from scripts.production.production_doc import Refusal
from scripts.production.update_registration import RegistrationFailure

from scripts.lib import urgency  # noqa: E402
from scripts.lib.user_zone import user_zone  # noqa: E402


CHANGE = "change"
PROPOSAL = "proposal"
EFFICIENCY = "efficiency"
QUESTION = "question"
# The order a tie across lists keeps.
INVESTIGATION = "investigation"
KINDS = (CHANGE, PROPOSAL, EFFICIENCY, QUESTION, INVESTIGATION)
Item = TypeVar("Item")


class NextError(ValueError):
    """A list that cannot be read, or nothing to move."""


class Queue(NamedTuple):
    """One list: the name urgency.py pins it under, and its waiting items as the text /next prints."""

    name: str
    entries: list[urgency.Entry[str]]


def _as_text(entries: Iterable[urgency.Entry[Item]], text: Callable[[urgency.Entry[Item]], str]) -> list[urgency.Entry[str]]:
    return [urgency.Entry(entry.key, text(entry), entry.urgency, entry.since, entry.value, entry.after)
            for entry in entries]


def _doc(production: Path | None) -> Path:
    if production is None:
        return change_review.production_doc("")
    return production


@dataclass(frozen=True)
class ReadChangeLists:
    """Read the current lists when no request snapshot exists."""


READ_CHANGE_LISTS = ReadChangeLists()


def change_queue(doc: Path, below: bool = False, *,
                 prepared: change_review.ChangeQueue | change_review.PreparedChangeLists | ReadChangeLists = READ_CHANGE_LISTS) -> Queue:
    """The production's current and earlier change rows, and with `below` each lower one's."""
    if isinstance(prepared, change_review.PreparedChangeLists):
        queue = change_review.change_queue(change_review.scope_list(doc, prepared=prepared), doc, below, prepared=prepared)
    else:
        queue = (change_review.change_queue(change_review.scope_list(doc), doc, below)
                 if isinstance(prepared, ReadChangeLists) else prepared)
    return Queue(queue.name, _as_text(queue.entries, lambda entry: change_review.describe(entry.item)))


def efficiency_queue(doc: Path, below: bool = False) -> Queue:
    """The open candidates of the production's Efficiency ledger, and with `below` of each one below it."""
    return read_queue(EFFICIENCY, doc, below)


def review_scope(production: Path | None, record: staff.StaffSnapshot) -> Path | staff.StaffRow:
    """Use the caller's producer scope unless a production is selected."""
    caller = record.by_current_session(staff.caller_identity()) if production is None else None
    return caller if caller is not None and caller.kind == "producer" else _doc(production)


def read_queue(kind: str, production: Path | None, below: bool = False, *,
               record: staff.StaffSnapshot | None = None) -> Queue:
    """The waiting items of one list."""
    from scripts.review_links import review_items
    try:
        record = staff.snapshot() if record is None else record
        scope = review_scope(production, record)
        name, entries = review_items.next_queue(kind, scope, below, record)
        return Queue(name, entries)
    except (change_review.ChangeReviewError, RegistrationFailure, Refusal, OSError, ValueError) as error:
        raise NextError(f"{kind}: {error}") from None


def show(kind: str, order: str, production: Path | None, below: bool = False) -> str:
    """The one item /next shows, led by its kind; it is pinned."""
    record = staff.snapshot()
    if kind:
        queue = read_queue(kind, production, below, record=record)
        shown = urgency.top(queue.entries, queue.name, order)
        return f"{kind}\n{shown.item}" if shown is not None else f"no {kind} is waiting for you"
    scope = review_scope(production, record)
    queues: dict[str, list[urgency.Entry[str]]] = {}
    kinds: dict[str, str] = {}
    for each in KINDS:
        try:
            queue = read_queue(each, scope if isinstance(scope, Path) else None, below, record=record)
        except NextError as error:
            print(f"next_item: {error}", file=sys.stderr)
            continue
        queues[queue.name] = queue.entries
        kinds[queue.name] = each
    owner = scope.id if isinstance(scope, staff.StaffRow) else document_id(scope, record=record)
    found = urgency.top_across(queues, urgency.scope_queue(f"next-{owner}", below), order)
    if found is None:
        return "nothing is waiting for you"
    name, shown = found
    return f"{kinds[name]}\n{shown.item}"


@item_changes.session
def show_change(value: str, production: str) -> str:
    """The change row with this ID, as /next shows a change; a row with a verdict, or on no list, is one line."""
    try:
        target = change_review.show_target(value, production)
        row = next((row for row in change_review.review_rows(target.path) if row["#"] == target.row), None)
        if row is None:
            return "The change is not on a review list."
        if row.get("Verdict"):
            return f"{change_review.change_heading(row)} has its verdict: {row['Verdict']}"
        reply = change_review.with_reply_row(change_review.describe(row), change_review.row_display_id(target.path, target.row))
        return f"{CHANGE}\n{reply}"
    except change_review.RowNotListed:
        return "The change is not on a review list."
    except (change_review.ChangeReviewError, OSError) as error:
        raise NextError(f"{CHANGE}: {error}") from None


def move_to_end(kind: str, production: Path | None, below: bool = False, *, key: str = "",
                prepared: change_review.ChangeQueue | ReadChangeLists = READ_CHANGE_LISTS) -> str:
    """Move the given key, or the item /next last showed, to the list's end."""
    queue = (change_queue(_doc(production), below, prepared=prepared)
             if kind == CHANGE and not isinstance(prepared, ReadChangeLists)
             else read_queue(kind, production, below))
    present = {entry.key: entry.item for entry in queue.entries}
    if key and key not in present:
        raise NextError(f"The selected {kind} is not waiting.")
    key = key or urgency.pinned(queue.name)
    if not key or key not in present:
        raise NextError(f"no {kind} that /next showed is waiting; show one first")
    if kind == CHANGE and item_changes.native(key) and not item_changes.moved():
        raise NextError(f"{key} is a List change. The queue command cannot move it.")
    urgency.move_to_end(queue.name, key, datetime.now(user_zone()).replace(tzinfo=None))
    if kind == CHANGE:
        heading = present[key].partition("\n")[0]
        return f"{kind}: moved {heading} to the end"
    return f"{kind}: moved to the end"


@admitted
def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest="action", required=True)
    shown = actions.add_parser("show")
    _ = shown.add_argument("--kind", choices=KINDS, default="")
    _ = shown.add_argument("--order", choices=urgency.ORDERS, default=urgency.URGENT)
    _ = shown.add_argument("--id", default="", dest="row")
    moved = actions.add_parser("move-to-end")
    _ = moved.add_argument("--kind", choices=KINDS, required=True)
    for action in (shown, moved):
        _ = action.add_argument("--production", default="")
        _ = action.add_argument(f"--{urgency.ALL_BELOW}", action="store_true", dest="below")
    args = parser.parse_args(arguments)
    production_name = cast(str, args.production)
    below = cast(bool, args.below)
    try:
        if cast(str, args.action) == "show" and cast(str, args.row):
            print(show_change(cast(str, args.row), production_name))
            return 0
        production = change_review.production_doc(production_name) if production_name else None
        if cast(str, args.action) == "show":
            print(show(cast(str, args.kind), cast(str, args.order), production, below))
        else:
            print(move_to_end(cast(str, args.kind), production, below))
        return 0
    except (NextError, staff.StaffRefused, staff.StaffUnreadable) as error:
        print(f"next_item: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
