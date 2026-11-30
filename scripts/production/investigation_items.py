#!/usr/bin/env python3
"""File each Review investigation as a List item with the tag investigation.

Usage: investigation_items.py move           print how many investigations move; write nothing
       investigation_items.py move --write   file each investigation that has no List item yet

The investigation record stays. Its List item is an Investigation report that links back to it,
so the Review page shows no card for it. The item shows the question and, when it comes, the answer.
A read investigation becomes a closed item. An investigation whose answer is already on the List
keeps that item, and the item gets the tag.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from dataclasses import dataclass

from scripts.production import investigation, staff, the_list
from scripts.review_links import review_items, review_link, review_submissions

TAG = the_list.Tag("investigation")
SOURCE = "moved from Review"
CLOSING_WORDS = "You read the answer on the Review page."
USAGE = "usage: investigation_items.py move [--write]"
MODE = investigation.ListFilingMode.MOVE_INVESTIGATION


@dataclass(frozen=True)
class MovePlan:
    file: list[review_items.InvestigationSource]
    tag: list[investigation.ListDestination]


def list_destination(item: review_items.ReviewItem) -> investigation.ListDestination | investigation.NoListDestination:
    """Name the List item that already holds the investigation, if one does."""
    if isinstance(item.moved_report, investigation.ListDestination):
        return item.moved_report
    if isinstance(item.exchange_handoff, review_items.FiledReviewExchange):
        return item.exchange_handoff.destination
    return investigation.NoListDestination.ABSENT


def plan(members: staff.StaffSnapshot) -> MovePlan:
    """Find each Review investigation to file, and each List item of an investigation without the tag."""
    moving = MovePlan([], [])
    for item in review_items.read(review_link.review_root(), members=members,
                                  kinds=(review_items.ReviewType.INVESTIGATION,)):
        source, pending = item.source, review_items.pending_list_move(item)
        if (not isinstance(source, review_items.InvestigationSource)
                or source.record.kind is not investigation.InvestigationKind.INVESTIGATION):
            continue
        destination = list_destination(item)
        if pending is MODE or (pending is investigation.NoListMove.ABSENT and not review_items.on_list(item)):
            moving.file.append(source)
        elif (isinstance(destination, investigation.ListDestination)
              and TAG not in the_list.load(destination.keeper, f"L{destination.number}").tags):
            moving.tag.append(destination)
    return moving


def file_item(source: review_items.InvestigationSource, members: staff.StaffSnapshot) -> investigation.ListDestination:
    """File one investigation as a tagged List item; a read investigation becomes a closed item."""
    def file_moved(current: investigation.Investigation) -> investigation.ListDestination:
        return the_list.file_investigation_report(
            current, the_list.ReportKind.INVESTIGATION, members, route=review_submissions.NoListFiling(),
            reservation=the_list.NextNumber.AVAILABLE, source=SOURCE)

    record = investigation.file_on_list(source.path, file_moved, mode=MODE, resume_move=True)
    destination = record.list_destination
    if not isinstance(destination, investigation.ListDestination):
        raise the_list.ListError(f"{record.id} has no List item after the move. Run the move again.")
    identity = f"L{destination.number}"
    saved = the_list.load(destination.keeper, identity)
    if TAG not in saved.tags:
        saved = the_list.add_tag(destination.keeper, identity, TAG, source=SOURCE)
    if record.state is investigation.InvestigationState.READ and saved.state is not the_list.ItemState.CLOSED:
        _ = the_list.close(destination.keeper, identity, CLOSING_WORDS, source=SOURCE)
    return destination


def apply(moving: MovePlan, members: staff.StaffSnapshot) -> int:
    """File and tag each planned item. Return 1 when one fails."""
    failed = 0
    for source in moving.file:
        try:
            destination = file_item(source, members)
        except (OSError, ValueError, the_list.ListError, investigation.InvestigationError, staff.StaffRefused) as error:
            failed += 1
            print(f"{source.record.owner}/{source.record.id}: not moved to the List: {error}", file=sys.stderr)
        else:
            print(f"{source.record.owner}/{source.record.id}: List item {destination.number}")
    for destination in moving.tag:
        try:
            _ = the_list.add_tag(destination.keeper, f"L{destination.number}", TAG, source=SOURCE)
        except (OSError, ValueError, the_list.ListError) as error:
            failed += 1
            print(f"List item {destination.number}: no tag: {error}", file=sys.stderr)
        else:
            print(f"List item {destination.number}: tag investigation")
    return 1 if failed else 0


def move(*, write: bool) -> int:
    members = staff.snapshot()
    moving = plan(members)
    read = sum(source.record.state is investigation.InvestigationState.READ for source in moving.file)
    print(f"{len(moving.file)} investigations move: {len(moving.file) - read} open or not read, {read} read.")
    print(f"{len(moving.tag)} List items of investigations get the tag investigation.")
    return apply(moving, members) if write else 0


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
    raise SystemExit(main(sys.argv[1:]))
