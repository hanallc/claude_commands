#!/usr/bin/env python3
"""File each Review investigation as a List item of the type Investigation.

Usage: investigation_items.py move           print how many investigations move; write nothing
       investigation_items.py move --write   file each investigation that has no List item yet

The investigation record stays. Its List item is an Investigation report that links back to it,
so the Review page shows no card for it. The item shows the question and, when it comes, the answer.
A read investigation becomes a closed item. The report kind gives the item its type, so it gets no tag (item 941).
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys

from scripts.list_stop.admission import admitted
from scripts.production import list_destination
from scripts.production import list_records
from scripts.production import investigation, staff, the_list
from scripts.review_links import review_items, review_link, review_submissions

SOURCE = "moved from Review"
CLOSING_WORDS = "You read the answer on the Review page."
USAGE = "usage: investigation_items.py move [--write]"
MODE = investigation.ListFilingMode.MOVE_INVESTIGATION


def plan(members: staff.StaffSnapshot) -> list[review_items.InvestigationSource]:
    """Find each Review investigation that has no List item yet, or whose move stopped."""
    moving: list[review_items.InvestigationSource] = []
    for item in review_items.read(review_link.review_root(), members=members,
                                  kinds=(review_items.ReviewType.INVESTIGATION,)):
        source, pending = item.source, review_items.pending_list_move(item)
        if (not isinstance(source, review_items.InvestigationSource)
                or source.record.kind is not investigation.InvestigationKind.INVESTIGATION):
            continue
        if pending is MODE or (pending is investigation.NoListMove.ABSENT and not review_items.on_list(item)):
            moving.append(source)
    return moving


def file_item(source: review_items.InvestigationSource, members: staff.StaffSnapshot) -> list_destination.ListDestination:
    """File one investigation as a List item; a read investigation becomes a closed item."""
    def file_moved(current: investigation.Investigation) -> list_destination.ListDestination:
        return the_list.file_investigation_report(
            current, list_records.ReportKind.INVESTIGATION, members, route=review_submissions.NoListFiling(),
            reservation=the_list.NextNumber.AVAILABLE, source=SOURCE)

    record = investigation.file_on_list(source.path, file_moved, mode=MODE, resume_move=True)
    destination = record.list_destination
    if not isinstance(destination, list_destination.ListDestination):
        raise list_records.ListError(f"{record.title} has no List item after the move. Run the move again.")
    identity = f"L{destination.number}"
    saved = list_records.load(destination.keeper, identity)
    if record.state is investigation.InvestigationState.READ and saved.state is not list_records.ItemState.CLOSED:
        _ = the_list.close(destination.keeper, identity, CLOSING_WORDS, source=SOURCE)
    return destination


def apply(moving: list[review_items.InvestigationSource], members: staff.StaffSnapshot) -> int:
    """File each planned investigation. Return 1 when one fails."""
    failed = 0
    for source in moving:
        try:
            destination = file_item(source, members)
        except (OSError, ValueError, list_records.ListError, list_destination.InvestigationError, staff.StaffRefused) as error:
            failed += 1
            print(f"{source.record.display_title}: not moved to the List: {error}", file=sys.stderr)
        else:
            print(f"List {destination.number} · {source.record.title}")
    return 1 if failed else 0


def move(*, write: bool) -> int:
    members = staff.snapshot()
    moving = plan(members)
    read = sum(source.record.state is investigation.InvestigationState.READ for source in moving)
    print(f"{len(moving)} investigations move: {len(moving) - read} open or not read, {read} read.")
    return apply(moving, members) if write else 0


@admitted
def main(arguments: list[str]) -> int:
    match arguments:
        case ["move"]:
            return move(write=False)
        case ["move", "--write"]:
            return move(write=True)
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
