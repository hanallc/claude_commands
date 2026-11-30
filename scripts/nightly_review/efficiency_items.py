#!/usr/bin/env python3
"""File each efficiency ledger line as a List item with the tag efficiency.

Usage: efficiency_items.py move           print how many ledger lines move; write nothing
       efficiency_items.py move --write   file each ledger line that has no List item yet

The ledger stays the record of each line and its outcome. The List item holds the line as an
Efficiency report and links back to it, so the Review page shows no card for it. While the line is
open, the Studio shows the proposal line with Approve and Decline. A closed line becomes a closed item.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from dataclasses import dataclass
from pathlib import Path

from scripts.production import investigation, staff, the_list
from scripts.review_links import review_actions, review_items, review_link

TAG = the_list.Tag("efficiency")
SOURCE = "efficiency ledger"
USAGE = "usage: efficiency_items.py move [--write]"


@dataclass(frozen=True)
class MoveCount:
    open: int
    closed: int


def closing_words(line: str) -> str:
    """Name the ledger outcome that closed the line."""
    return "The efficiency ledger records: " + line.partition(" — ")[2].strip() + "."


def file_item(item: review_items.ReviewItem, members: staff.StaffSnapshot) -> investigation.ListDestination:
    """File one ledger line as a tagged List item, then mark its Review card as moved."""
    route = the_list.report_route(item.owner, members)
    expected = the_list.moved_report_candidate(route.keeper, item.key)
    filed: list[investigation.ListDestination] = []

    def file_current() -> None:
        report = the_list.ListReport(the_list.ReportKind.EFFICIENCY, item.key, item.title)
        destination = the_list.file_report(
            route.keeper, report, " ".join(item.title.split()),
            owner=item.owner or the_list.UnassignedOwner.NOT_RECORDED, producer=route.producer,
            unit=route.unit, source=SOURCE, state=the_list.ItemState.WORKING)
        the_list.verify_report_destination(destination, report)
        filed.append(destination)

    marker = f"moved to List item {expected.number}"
    if any(event.words == marker for event in item.log):
        file_current()
    else:
        review_actions.record_action(item, marker, check=file_current)
    destination = filed[-1]
    identity = f"L{destination.number}"
    if destination.number != expected.number:
        raise the_list.ListError(f"{item.id} moved to {identity}, not L{expected.number}. Run the move again.")
    saved = the_list.load(destination.keeper, identity)
    if TAG not in saved.tags:
        saved = the_list.add_tag(destination.keeper, identity, TAG, source=SOURCE)
    if item.state is review_items.ReviewState.DONE and saved.state is not the_list.ItemState.CLOSED:
        _ = the_list.close(destination.keeper, identity, closing_words(item.text), source=SOURCE)
    return destination


def ledger_items(members: staff.StaffSnapshot) -> list[review_items.ReviewItem]:
    """Read every ledger line, open and closed, with its List destination."""
    return review_items.read(review_link.review_root(), members=members, kinds=(review_items.ReviewType.EFFICIENCY,))


def unfiled(items: list[review_items.ReviewItem]) -> list[review_items.ReviewItem]:
    return [item for item in items if not isinstance(item.moved_report, investigation.ListDestination)]


def count(items: list[review_items.ReviewItem]) -> MoveCount:
    closed = sum(item.state is review_items.ReviewState.DONE for item in items)
    return MoveCount(len(items) - closed, closed)


def file_pending(members: staff.StaffSnapshot | None = None) -> int:
    """File each ledger line that has no List item yet. Return 1 when one fails."""
    members = staff.snapshot() if members is None else members
    failed = 0
    for item in unfiled(ledger_items(members)):
        try:
            destination = file_item(item, members)
        except (OSError, ValueError, the_list.ListError, staff.StaffRefused) as error:
            failed += 1
            print(f"{item.id}: not moved to the List: {error}", file=sys.stderr)
        else:
            print(f"{item.id}: List item {destination.number}")
    return 1 if failed else 0


def move(*, write: bool) -> int:
    members = staff.snapshot()
    moving = count(unfiled(ledger_items(members)))
    print(f"{moving.open + moving.closed} efficiencies move: {moving.open} open, {moving.closed} closed.")
    return file_pending(members) if write else 0


def close_ledger_line(ledger: Path, index: int, line: str) -> None:
    """Close the List item of a ledger line after the ledger records its outcome."""
    key = f"efficiency/{ledger}/{index}"
    for entry in the_list.display_list_records(include_closed=True):
        report = entry.item.report
        if (isinstance(report, the_list.ListReport) and report.kind is the_list.ReportKind.EFFICIENCY
                and report.evidence_key == key and entry.item.state is not the_list.ItemState.CLOSED):
            _ = the_list.close(entry.keeper, entry.item.id, closing_words(line), source=SOURCE)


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
