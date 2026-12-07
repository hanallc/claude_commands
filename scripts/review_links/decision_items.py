#!/usr/bin/env python3
"""File each efficiency ledger line or proposal as a List item.

Usage: decision_items.py move <efficiency|proposal>           print what moves; write nothing
       decision_items.py move <efficiency|proposal> --write   file, tag and close the List items

The ledger line or the proposal issue stays the record and its outcome. The List item holds it as a
report and links back to it, so the Review page shows no card for it. The item has the standard item
buttons. While the record is open, a close of the item records a decline, and a new owner records an
approval. A closed record becomes a closed item. The report kind gives the type; an efficiency is a
Proposal with the tag efficiency, and a proposal gets no tag (item 941). Each run also tags List items
that an earlier move filed, and closes the open List item of each record closed without an approval.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.production import investigation, proposal_issue, staff, the_list
from scripts.production import issues
from scripts.production.issues import Issue
from scripts.review_links import efficiency_reviews, review_actions, review_items, review_link
from scripts.review_links.review_events import NoMark, ReviewMark

USAGE = "usage: decision_items.py move <efficiency|proposal> [--write]"


def efficiency_words(line: str) -> str:
    """Name the ledger outcome that closed the line."""
    return "The efficiency ledger records: " + line.partition(" — ")[2].strip() + "."


def proposal_words(issue: Issue) -> str:
    """Name the outcome that closed the proposal."""
    if isinstance(proposal_issue.decision_answer(issue), proposal_issue.DeclinedDecision):
        return "You declined the proposal."
    if isinstance(proposal_issue.proposal_progress(issue), proposal_issue.InProgress):
        return "You approved the proposal."
    if issue.value("status") != "open":
        return f"The proposal is {issue.value('status')}."
    return "You answered the proposal on the Review page."


def closing_words(item: review_items.ReviewItem) -> str:
    source = item.source
    return proposal_words(source.record) if isinstance(source, review_items.ProposalSource) else efficiency_words(item.text)


def approved(item: review_items.ReviewItem) -> bool:
    """An approved record that is not yet done keeps its List item open for the work."""
    source = item.source
    if isinstance(source, review_items.ProposalSource):
        return (source.record.value("status") == "open"
                and isinstance(proposal_issue.proposal_progress(source.record), proposal_issue.InProgress))
    return candidates.open_candidate(item.text) is not None


@dataclass(frozen=True)
class Decision:
    review_type: review_items.ReviewType
    report: the_list.ReportKind
    tags: tuple[the_list.Tag, ...]
    plural: str
    source: str
    words: Callable[[review_items.ReviewItem], str]


DECISIONS = {
    "efficiency": Decision(review_items.ReviewType.EFFICIENCY, the_list.ReportKind.EFFICIENCY, (the_list.Tag("efficiency"),),
                           "efficiencies", "efficiency ledger", lambda item: item.title),
    "proposal": Decision(review_items.ReviewType.PROPOSAL, the_list.ReportKind.PROPOSAL, (),
                         "proposals", "moved from Review", review_actions.migrate_report_words),
}


@dataclass(frozen=True)
class MovePlan:
    file: list[review_items.ReviewItem]
    tag: list[investigation.ListDestination]
    close: list[tuple[investigation.ListDestination, str]]


def file_item(decision: Decision, item: review_items.ReviewItem, members: staff.StaffSnapshot) -> investigation.ListDestination:
    """File one record as a List item with its tags, then mark its Review card as moved."""
    route = the_list.report_route(item.owner, members)
    expected = the_list.moved_report_candidate(route.keeper, item.key)
    filed: list[investigation.ListDestination] = []

    def file_current() -> None:
        report = the_list.ListReport(decision.report, item.key, decision.words(item))
        destination = the_list.file_report(
            route.keeper, report, " ".join(item.title.split()),
            owner=item.owner or the_list.UnassignedOwner.NOT_RECORDED, producer=route.producer,
            unit=route.unit, source=decision.source)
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
    for tag in decision.tags:
        if tag not in saved.tags:
            saved = the_list.add_tag(destination.keeper, identity, tag, source=decision.source)
    if item.state is review_items.ReviewState.DONE and saved.state is not the_list.ItemState.CLOSED:
        _ = the_list.close(destination.keeper, identity, closing_words(item), source=decision.source)
    return destination


def plan(decision: Decision, members: staff.StaffSnapshot) -> MovePlan:
    """Find each record to file, each filed List item without its tags, and each to close."""
    moving = MovePlan([], [], [])
    items = review_items.read(review_link.review_root(), members=members, kinds=(decision.review_type,))
    for item in items:
        destination = item.moved_report
        if not isinstance(destination, investigation.ListDestination):
            moving.file.append(item)
            continue
        saved = the_list.load(destination.keeper, f"L{destination.number}")
        if any(tag not in saved.tags for tag in decision.tags):
            moving.tag.append(destination)
        if (item.state is review_items.ReviewState.DONE and saved.state is not the_list.ItemState.CLOSED
                and not approved(item)):
            moving.close.append((destination, closing_words(item)))
    if decision.report is the_list.ReportKind.PROPOSAL:
        moving.close.extend(closed_proposals({item.key for item in items}))
    return moving


def closed_proposals(read: set[str]) -> list[tuple[investigation.ListDestination, str]]:
    """Find each open List item of a proposal that the Review page no longer reads because it is not open."""
    found: list[tuple[investigation.ListDestination, str]] = []
    for entry in the_list.display_list_records(include_closed=False):
        report = entry.item.report
        if (not isinstance(report, the_list.ListReport) or report.kind is not the_list.ReportKind.PROPOSAL
                or report.evidence_key in read or not report.evidence_key.startswith("proposal/")):
            continue
        path = Path(report.evidence_key.removeprefix("proposal/"))
        fields = issues.frontmatter(path)
        if fields and (issue := Issue(path, fields)).value("status") != "open":
            found.append((investigation.ListDestination(entry.keeper, entry.item.number), proposal_words(issue)))
    return found


def apply(decision: Decision, moving: MovePlan, members: staff.StaffSnapshot) -> int:
    """File, tag and close each planned item. Return 1 when one fails."""
    failed = 0
    for item in moving.file:
        try:
            destination = file_item(decision, item, members)
        except (OSError, ValueError, the_list.ListError, staff.StaffRefused) as error:
            failed += 1
            print(f"{item.id}: not moved to the List: {error}", file=sys.stderr)
        else:
            print(f"{item.id}: List item {destination.number}")
    for destination, tag in ((destination, tag) for destination in moving.tag for tag in decision.tags):
        try:
            _ = the_list.add_tag(destination.keeper, f"L{destination.number}", tag, source=decision.source)
        except (OSError, ValueError, the_list.ListError) as error:
            failed += 1
            print(f"List item {destination.number}: no tag: {error}", file=sys.stderr)
        else:
            print(f"List item {destination.number}: tag {tag.text}")
    for destination, words in moving.close:
        try:
            _ = the_list.close(destination.keeper, f"L{destination.number}", words, source=decision.source)
        except (OSError, ValueError, the_list.ListError) as error:
            failed += 1
            print(f"List item {destination.number}: not closed: {error}", file=sys.stderr)
        else:
            print(f"List item {destination.number}: closed")
    return 1 if failed else 0


def move(kind: str, *, write: bool) -> int:
    decision = DECISIONS[kind]
    members = staff.snapshot()
    moving = plan(decision, members)
    closed = sum(item.state is review_items.ReviewState.DONE for item in moving.file)
    print(f"{len(moving.file)} {decision.plural} move: {len(moving.file) - closed} open, {closed} closed.")
    for tag in decision.tags:
        print(f"{len(moving.tag)} List items of {decision.plural} get the tag {tag.text}.")
    print(f"{len(moving.close)} List items of closed {decision.plural} close.")
    return apply(decision, moving, members) if write else 0


def record_decision(item: the_list.ListItem, decision: the_list.ListDecision) -> None:
    """Write a close of the item as a decline, and a new owner as an approval, while the record is open.

    A record with an outcome, or one already approved, keeps its record.
    """
    report = item.report
    assert isinstance(report, the_list.ListReport)
    if report.kind is the_list.ReportKind.PROPOSAL:
        record_proposal_decision(item, Path(report.evidence_key.removeprefix("proposal/")), decision)
    else:
        record_efficiency_decision(item, report.evidence_key, decision)


def record_efficiency_decision(item: the_list.ListItem, evidence_key: str, decision: the_list.ListDecision) -> None:
    ledger_text, _, number = evidence_key.removeprefix("efficiency/").rpartition("/")
    ledger, index = Path(ledger_text), int(number)
    identity = f"E{index + 1}"
    with efficiency_reviews.ledger_lock(ledger):
        lines = candidates.read_lines(ledger)
        review = efficiency_reviews.read(ledger).get(identity, efficiency_reviews.EfficiencyReview())
        if index >= len(lines) or candidates.open_candidate(lines[index]) is None or review.mark is ReviewMark.DONE:
            return
        if decision is the_list.ListDecision.DECLINED:
            _ = candidates.record_ledger_outcome(identity, "declined", "", ledger)
            _ = efficiency_reviews.record(ledger, identity, f"Decline: List item {item.number} closed", NoMark())
        elif not isinstance(item.owner, the_list.UnassignedOwner):
            owner = staff.snapshot().page_name(item.owner)
            _ = efficiency_reviews.record(ledger, identity, f"Approve: List item {item.number} assigned to {owner}",
                                          ReviewMark.DONE)


class ProposalAnswered(ValueError):
    """The proposal got an answer or closed after the List write read it."""


def record_proposal_decision(item: the_list.ListItem, path: Path, decision: the_list.ListDecision) -> None:
    def unanswered(issue: Issue) -> bool:
        return (issue.value("status") == "open"
                and isinstance(proposal_issue.decision_answer(issue), proposal_issue.UnansweredDecision))

    def check() -> None:
        if not unanswered(Issue(path, issues.frontmatter(path))):
            raise ProposalAnswered(f"{path.name} already has an answer")

    if not unanswered(Issue(path, issues.frontmatter(path))):
        return
    day = datetime.now(user_zone()).date()
    if decision is the_list.ListDecision.DECLINED:
        _ = proposal_issue.edit(path, {"style_answer": "declined", "style_answer_words": item.closing_words}, day, check=check)
        _ = proposal_issue.record_review(path, (f"Decline: List item {item.number} closed",), NoMark(), day)
        return
    if isinstance(item.owner, the_list.UnassignedOwner):
        return
    events = (f"Approve: List item {item.number} assigned to {staff.snapshot().page_name(item.owner)}",)
    try:
        proposal_issue.approve_from_review(path, item.owner, day, events, check=check)
    except proposal_issue.Refusal:
        _ = proposal_issue.record_review(path, events, ReviewMark.DONE, day, check=check)


def close_ledger_line(ledger: Path, index: int, line: str) -> None:
    """Close the List item of a ledger line after the ledger records its outcome."""
    the_list.close_reports(the_list.ReportKind.EFFICIENCY, f"efficiency/{ledger}/{index}", efficiency_words(line),
                           source=DECISIONS["efficiency"].source)


def main(arguments: list[str]) -> int:
    match arguments:
        case ["move", kind] if kind in DECISIONS:
            return move(kind, write=False)
        case ["move", kind, "--write"] if kind in DECISIONS:
            return move(kind, write=True)
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
