"""File cargo-liner/P815 and repair the proposal link of P814 on L2246."""
from __future__ import annotations

import argparse
import sys
from typing import cast

from scripts.production import list_destination
from scripts.production import list_records
from scripts.production import staff, the_list
from scripts.review_links import decision_items, review_items, review_link

NEW_PROPOSAL = "cargo-liner/P815"
# The linked proposal is the one saved proposal with this number; its folder holds its producer's name.
LINKED_NUMBER = "P814"
LINKED_ROW = "L2246"


def _named(item: review_items.ReviewItem, name: str) -> bool:
    return item.id == name if name == NEW_PROPOSAL else item.id.rpartition("/")[2] == name


def repair(members: staff.StaffSnapshot, *, write: bool = False) -> int:
    sources = review_items.ReviewSourceStamps()
    proposals = review_items.read(review_link.review_root(), members=members,
                                  kinds=(review_items.ReviewType.PROPOSAL,), sources=sources)
    if sources.notices:
        raise ValueError("Cannot confirm the proposal sources.")
    selected: list[review_items.ReviewItem] = []
    for name in (NEW_PROPOSAL, LINKED_NUMBER):
        matches = [item for item in proposals if _named(item, name) and isinstance(item.source, review_items.ProposalSource)]
        if len(matches) != 1:
            raise ValueError(f"{name}: expected one saved proposal.")
        selected.append(matches[0])
    new, linked = selected
    rows = [entry for entry in the_list.display_list_records(include_closed=True)
            if entry.item.id == LINKED_ROW and linked.key in entry.item.reviews]
    if len(rows) != 1:
        raise ValueError(f"{LINKED_ROW}: expected one row with the {linked.id} link.")
    row, = rows
    destination = list_destination.ListDestination(row.keeper, row.item.number)
    current = row.item.report
    if isinstance(current, list_records.ListReport) and (
            current.kind is not list_records.ReportKind.PROPOSAL or current.evidence_key != linked.key):
        raise ValueError(f"{LINKED_ROW}: the row has a different report.")
    if not write:
        if isinstance(new.moved_report, list_destination.ListDestination):
            print(f"{NEW_PROPOSAL}: reuse L{new.moved_report.number}.")
        else:
            print(f"{NEW_PROPOSAL}: file a Proposal List item.")
        print(f"{linked.id}: reuse {LINKED_ROW} and save its Proposal report and move marker.")
        return 0
    decision = decision_items.DECISIONS["proposal"]
    filed = decision_items.file_item(decision, new, members)
    print(f"{NEW_PROPOSAL}: L{filed.number}")
    _ = decision_items.file_item(decision, linked, members, reservation=destination)
    print(f"{linked.id}: {LINKED_ROW}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument("--dry-run", action="store_true", help="show the proposed repairs without writing")
    _ = mode.add_argument("--write", action="store_true", help="file and verify both List reports")
    args = parser.parse_args(argv)
    try:
        return repair(staff.snapshot(), write=cast(bool, args.write))
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"Repair List 1669: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
