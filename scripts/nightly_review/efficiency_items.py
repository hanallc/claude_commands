#!/usr/bin/env python3
"""File each efficiency ledger line as a List item with the tag efficiency.

Usage: efficiency_items.py move           print how many ledger lines move; write nothing
       efficiency_items.py move --write   file each ledger line that has no List item yet

The ledger stays the record of each line and its outcome. The List item holds the line as an
Efficiency report and links back to it, so the Review page shows no card for it. The item has the
standard item buttons. While the line is open, a close of the item records the line as declined, and a
new owner records it as approved. A closed line becomes a closed item.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from dataclasses import dataclass
from pathlib import Path

from scripts.nightly_review import candidates
from scripts.production import investigation, staff, the_list
from scripts.review_links import efficiency_reviews, review_actions, review_items, review_link
from scripts.review_links.review_events import NoMark, ReviewMark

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


def record_decision(item: the_list.ListItem, decision: the_list.ListDecision) -> None:
    """Write a close of the item as a decline, and a new owner as an approval, while the line is open.

    A line with an outcome, or one already approved, keeps its record.
    """
    report = item.report
    assert isinstance(report, the_list.ListReport)
    ledger_text, _, number = report.evidence_key.removeprefix("efficiency/").rpartition("/")
    ledger, index = Path(ledger_text), int(number)
    identity = f"E{index + 1}"
    with efficiency_reviews.ledger_lock(ledger):
        lines = candidates.read_lines(ledger)
        review = efficiency_reviews.read(ledger).get(identity, efficiency_reviews.EfficiencyReview())
        if index >= len(lines) or candidates.open_candidate(lines[index]) is None or review.mark is ReviewMark.DONE:
            return
        if decision is the_list.ListDecision.DECLINED:
            _ = candidates.record_outcome(identity, "declined", "", ledger)
            _ = efficiency_reviews.record(ledger, identity, f"Decline: List item {item.number} closed", NoMark())
        elif not isinstance(item.owner, the_list.UnassignedOwner):
            owner = staff.snapshot().page_name(item.owner)
            _ = efficiency_reviews.record(ledger, identity, f"Approve: List item {item.number} assigned to {owner}",
                                          ReviewMark.DONE)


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
