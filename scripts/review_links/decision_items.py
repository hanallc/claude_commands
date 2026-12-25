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
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.list_stop.admission import admitted
from scripts.production import list_destination
from scripts.production import list_records, list_settings, new_records
from scripts.console_text import check as console_text
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.production import proposal_issue, proposals_table, record_store, staff, the_list
from scripts.production import issues
from scripts.production.issues import Issue
from scripts.review_links import efficiency_reviews, review_actions, review_items, review_link, review_submissions
from scripts.review_links.review_events import NoMark, ReviewMark

USAGE = ("usage: decision_items.py move <efficiency|proposal> [--write]\n"
         "       decision_items.py add-improvement <owner-id> <title>")


def efficiency_words(line: str) -> str:
    """Name the ledger outcome that closed the line."""
    return "The efficiency ledger records: " + review_items.split_efficiency_line(line)[2].strip() + "."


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
    report: list_records.ReportKind
    tags: tuple[list_records.Tag, ...]
    plural: str
    source: str
    words: Callable[[review_items.ReviewItem], str]


DECISIONS = {
    "efficiency": Decision(review_items.ReviewType.EFFICIENCY, list_records.ReportKind.EFFICIENCY, (list_records.Tag("efficiency"),),
                           "efficiencies", "efficiency ledger", lambda item: item.title),
    "proposal": Decision(review_items.ReviewType.PROPOSAL, list_records.ReportKind.PROPOSAL, (),
                         "proposals", "moved from Review", review_actions.migrate_report_words),
}


@dataclass(frozen=True)
class MovePlan:
    file: list[review_items.ReviewItem]
    tag: list[list_destination.ListDestination]
    close: list[tuple[list_destination.ListDestination, str]]


def filing_route(decision: Decision, recipient: staff.StaffId, members: staff.StaffSnapshot,
                 filing: review_submissions.ListFilingRoute | None) -> tuple[
                     the_list.ReportRoute, list_records.ItemOwner, str, str | the_list.ReviewListUnit, list_records.ListRequester]:
    requested_by: list_records.ListRequester = list_records.RequestedBy.NATE
    if filing is None:
        route = the_list.report_route(recipient, members)
        owner = recipient or list_records.UnassignedOwner.NOT_RECORDED
        source = decision.source
        unit = route.unit
    else:
        route = the_list.ReportRoute(filing["keeper"], filing["producer"], filing["unit"])
        owner = filing["owner"]
        source = filing["source"]
        unit = the_list.ReviewListUnit(filing["unit_id"]) if "unit_id" in filing else route.unit
        if "author" in filing:
            requested_by = the_list.filing_requester(filing["author"], members)
    return route, owner, source, unit, requested_by


@dataclass(frozen=True)
class NewEfficiency:
    owner: staff.StaffId
    title: str
    words: str
    details: new_records.EfficiencyDetails


def file_new_decision(filing: proposal_issue.NewProposal | NewEfficiency, members: staff.StaffSnapshot) -> Path:
    proposal = isinstance(filing, proposal_issue.NewProposal)
    family = "proposal" if proposal else "efficiency"
    decision = DECISIONS[family]
    route, owner, source, unit, requester = filing_route(decision, filing.owner, members, filing.route if proposal else None)
    submission = filing.submission if proposal else None
    reservation = (review_submissions.list_filing_reservation(submission) if submission is not None else
                   new_records.command_reservation(filing.owner, filing.title, filing.words, str(filing.details),
                                                   family="proposals" if proposal else family))
    with record_store.list_destination_lock():
        destination, path = the_list.reserve_record_path(route.keeper, reservation)
        if record_store.saved_path_exists(path):
            if proposal:
                filing.before_write(path.stem, path)
            return path
        key_owner = filing.owner if proposal else filing.owner or route.producer
        key = f"{family}/{key_owner}/{path.stem}"
        scope = "" if submission is None else review_submissions.submission_key(
            review_submissions.SubmissionKind.PROPOSAL, filing.owner, path.stem, submission.request_id)
        report = list_records.ListReport(decision.report, key, filing.words, scope)
        reserved = new_records.ReservedRecord(destination, {key: filing.details})
        if list_settings.read_model(path.parent) is list_settings.Model.NEW:
            if submission is None:
                maker = (proposal_issue.proposal_proposer(Issue(path, filing.details["fields"]), members)
                         if proposal else staff.StaffId(filing.details["source_unit"]))
                member = members.by_id(maker) or members.by_current_session(staff.caller_identity())
                requester = member.id if member is not None else filing.owner or route.producer
            kind = filing.item_type if proposal else list_records.ItemType.ENHANCEMENT
            reserved = the_list.TypedRecord(destination, reserved.details, kind)
        state = list_records.ItemState.WORKING if proposal and filing.approved else list_records.ItemState.NEW
        with (filing.publication(path) if proposal else nullcontext()):
            _ = the_list.file_report(destination.keeper, report, filing.title, owner=owner, producer=route.producer,
                                     unit=unit, source=source, reservation=reserved, state=state, requested_by=requester)
        if submission is None:
            reservation.unlink(missing_ok=True)
        return path


def file_new_proposal(filing: proposal_issue.NewProposal) -> Issue:
    return proposal_issue.read_proposal(file_new_decision(filing, staff.snapshot()))


def file_item(decision: Decision, item: review_items.ReviewItem, members: staff.StaffSnapshot, *,
              filing: review_submissions.ListFilingRoute | None = None,
              reservation: Path | the_list.NextNumber | list_destination.ListDestination = the_list.NextNumber.AVAILABLE,
              submission_scope: str = "") -> list_destination.ListDestination:
    """File one report and confirm its List destination before saving the move marker."""
    route, owner, source, unit, requested_by = filing_route(decision, item.owner, members, filing)
    report = list_records.ListReport(decision.report, item.key, decision.words(item), submission_scope)
    # A sent Proposal gets its title from the description. The file name omits punctuation and case.
    title = review_submissions.submission_title(report.words) if filing is not None else " ".join(item.title.split())
    destination = the_list.file_report(route.keeper, report, title,
                                       owner=owner, producer=route.producer, unit=unit,
                                       source=source, reservation=reservation, requested_by=requested_by)
    the_list.verify_report_destination(destination, report)
    marker = f"moved to List item {destination.number}"
    current_marker = next((event.words for event in reversed(item.log) if review_items.list_move_event(event)), "")
    if current_marker != marker:
        review_actions.record_action(item, marker)
    identity = f"L{destination.number}"
    saved = list_records.load(destination.keeper, identity)
    for tag in decision.tags:
        if tag not in saved.tags:
            saved = the_list.add_tag(destination.keeper, identity, tag, source=source)
    if (item.state is review_items.ReviewState.DONE and saved.state is not list_records.ItemState.CLOSED
            and not approved(item)):
        _ = the_list.close(destination.keeper, identity, closing_words(item), source=source)
    return destination


def file_proposal(path: Path, members: staff.StaffSnapshot, owner: staff.StaffId) -> list_destination.ListDestination:
    """File the List row for a saved proposal issue."""
    issue = Issue(review_items.proposal_path(path), issues.frontmatter(path))
    item = review_items.issue_item(issue, owner, members, zone=user_zone())
    return file_item(DECISIONS["proposal"], item, members)


def file_sent_proposal(saved: review_submissions.SavedSubmission, route: review_submissions.ListFilingRoute,
                       members: staff.StaffSnapshot, reservation: Path) -> list_destination.ListDestination:
    if new_records.list_path(saved.path):
        return list_destination.ListDestination(staff.StaffId(saved.path.parent.parent.name), int(saved.id[1:]))
    item = review_items.submission_item(saved, members)
    return file_item(DECISIONS["proposal"], item, members, filing=route,
                     reservation=reservation, submission_scope=saved.key)


def efficiency_owner(ledger: Path, members: staff.StaffSnapshot) -> staff.StaffId:
    docs = tuple(doc for member in members.rows if (doc := record_store.local_document(member)) is not None)
    return next((identity for path, identity in review_items.production_efficiency_ledgers(members, docs, None)
                  if path == ledger), staff.StaffId(""))


def file_new_efficiencies(ledger: Path, report: Path, pending: list[candidates.Candidate],
                          members: staff.StaffSnapshot) -> list[str]:
    """Check for repeats under the List lock before each batch."""
    owner = efficiency_owner(ledger, members)
    filed: list[str] = []
    with record_store.list_destination_lock():
        known = {saved.candidate.head for saved in candidates.list_candidates()}
        for candidate in pending:
            if candidate.head in known:
                continue
            details = new_records.EfficiencyDetails(night=candidate.night, scope=candidate.scope,
                kind=candidate.kind or "proposal", gain=candidate.gain_text, source_unit=candidate.by,
                source_report=str(report.resolve()))
            words = candidate.report_prefix + candidate.title + candidate.annotations
            title = " ".join(words.split())
            path = file_new_decision(NewEfficiency(owner, title, words, details), members)
            known.add(candidate.head)
            filed.append(path.stem)
            print(f"{path.stem} {title}", flush=True)
    return filed


def file_efficiencies(ledger: Path, indexes: Iterable[int], lines: list[str],
                      members: staff.StaffSnapshot) -> None:
    """File each saved candidate with its stable ledger index."""
    if candidates.moved():
        return
    owner = efficiency_owner(ledger, members)
    reviews = efficiency_reviews.read(ledger)
    zone = user_zone()
    for index in indexes:
        review = reviews.get(f"E{index + 1}", efficiency_reviews.EfficiencyReview())
        item = review_items.efficiency_item(ledger, index, lines[index], review, owner, members, zone)
        _ = file_item(DECISIONS["efficiency"], item, members)


def add_improvement(owner: staff.StaffId, title: str, members: staff.StaffSnapshot) -> list_destination.ListDestination:
    """Save a proposed improvement and file its List row under the same ledger lock."""
    member = members.by_id(owner)
    doc = record_store.local_document(member)
    ledgers = proposals_table.improvement_ledgers(doc) if doc is not None else []
    if len(ledgers) != 1:
        raise ValueError("Select a production with one Improvement queue ledger.")
    if not title or title != title.strip() or record_store.has_line_break(title) or proposals_table.BACKLOG_FILE.search(title):
        raise ValueError("Use one title without a file reference.")
    ledger = ledgers[0]
    key = console_text.draft_key("improvement", str(ledger.resolve()), owner)
    console_text.require(title, "proposal", identity=key)
    destination = _save_improvement(ledger, owner, title, members)
    console_text.clear_refusal(key)
    return destination


def _save_improvement(ledger: Path, owner: staff.StaffId, title: str,
                      members: staff.StaffSnapshot) -> list_destination.ListDestination:
    _ = the_list.report_route(owner, members)
    zone = user_zone()
    today = datetime.now(zone).date().isoformat()
    with efficiency_reviews.improvement_ledger_lock(ledger):
        lines = proposals_table.read_lines(ledger, sources=[])
        existing = next((match for line in lines if (match := proposals_table.BACKLOG_LINE.fullmatch(line))
                         and proposals_table.BACKLOG_FILE.sub("", match["title"]) == title), None)
        if existing is not None and existing["state"] != "proposed":
            raise ValueError("The Improvement queue already has a deferred entry with this title.")
        if existing is None and proposal_issue.moved():
            with record_store.list_destination_lock():
                issue = next((saved for saved, details in proposal_issue.list_proposals(owner)
                              if details.get("improvement") and saved.value("title") == title), None)
                if issue is None:
                    issue = file_new_proposal(proposal_issue.NewProposal(
                        owner, title, title, {"fields": {}, "improvement": True}, list_records.ItemType.ENHANCEMENT))
                return list_destination.ListDestination(staff.StaffId(issue.path.parent.parent.name), int(issue.path.stem[1:]))
        if existing is None:
            write_text_atomic(ledger, "\n".join((*lines, f"- {today} {title} — proposed")) + "\n")
            try:
                _ = proposals_table.proposed_improvements(ledger, record_store.file_stamp(ledger))
            except (OSError, UnicodeError):
                # The ledger remains the source of truth if its index is unavailable.
                pass
        row = proposals_table.Row("plan backlog", title, existing["date"] if existing else today,
                                  proposals_table.REVIEW_STATE)
        item = review_items.improvement_item(ledger, row, owner, members, zone)
        return file_item(DECISIONS["proposal"], item, members)


def plan(decision: Decision, members: staff.StaffSnapshot) -> MovePlan:
    """Find each record to file, each filed List item without its tags, and each to close."""
    moving = MovePlan([], [], [])
    items = review_items.read(review_link.review_root(), members=members, kinds=(decision.review_type,))
    for item in items:
        if isinstance(item.source, review_items.EfficiencySource) and new_records.list_path(item.source.path):
            continue
        destination = item.moved_report
        if not isinstance(destination, list_destination.ListDestination):
            moving.file.append(item)
            continue
        saved = list_records.load(destination.keeper, f"L{destination.number}")
        if any(tag not in saved.tags for tag in decision.tags):
            moving.tag.append(destination)
        if (item.state is review_items.ReviewState.DONE and saved.state is not list_records.ItemState.CLOSED
                and not approved(item)):
            moving.close.append((destination, closing_words(item)))
    if decision.report is list_records.ReportKind.PROPOSAL:
        moving.close.extend(closed_proposals({item.key for item in items}))
    return moving


def closed_proposals(read: set[str]) -> list[tuple[list_destination.ListDestination, str]]:
    """Find each open List item of a proposal that the Review page no longer reads because it is not open."""
    found: list[tuple[list_destination.ListDestination, str]] = []
    for entry in list_records.scan_list_records():
        if entry.item.state is list_records.ItemState.CLOSED:
            continue
        for report in list_records.item_reports(entry.item):
            if (report.kind is not list_records.ReportKind.PROPOSAL or report.evidence_key in read
                    or not report.evidence_key.startswith("proposal/")
                    or report.evidence_key.startswith("proposal/" + proposals_table.BACKLOG_KEY)):
                continue
            path = Path(report.evidence_key.removeprefix("proposal/"))
            fields = issues.frontmatter(path)
            if fields and (issue := Issue(path, fields)).value("status") != "open":
                found.append((entry.destination, proposal_words(issue)))
                break
    return found


def apply(decision: Decision, moving: MovePlan, members: staff.StaffSnapshot) -> int:
    """File, tag and close each planned item. Return 1 when one fails."""
    failed = 0
    for item in moving.file:
        try:
            destination = file_item(decision, item, members)
        except (OSError, ValueError, list_records.ListError, staff.StaffRefused) as error:
            failed += 1
            print(f"{item.title}: not moved to the List: {error}", file=sys.stderr)
        else:
            print(f"List {destination.number} · {item.title}")
    for destination, tag in ((destination, tag) for destination in moving.tag for tag in decision.tags):
        try:
            _ = the_list.add_tag(destination.keeper, f"L{destination.number}", tag, source=decision.source)
        except (OSError, ValueError, list_records.ListError) as error:
            failed += 1
            print(f"List item {destination.number}: no tag: {error}", file=sys.stderr)
        else:
            print(f"List item {destination.number}: tag {tag.text}")
    for destination, words in moving.close:
        try:
            _ = the_list.close(destination.keeper, f"L{destination.number}", words, source=decision.source)
        except (OSError, ValueError, list_records.ListError) as error:
            failed += 1
            print(f"List item {destination.number}: not closed: {error}", file=sys.stderr)
        else:
            print(f"List item {destination.number}: closed")
    return 1 if failed else 0


def move(kind: str, *, write: bool) -> int:
    if (kind == "proposal" and proposal_issue.moved()) or (kind == "efficiency" and candidates.moved()):
        return 0
    decision = DECISIONS[kind]
    members = staff.snapshot()
    try:
        moving = plan(decision, members)
    except list_records.IncompleteListScan as error:
        print(f"Cannot plan the {decision.plural} move: {error}", file=sys.stderr)
        return 1
    closed = sum(item.state is review_items.ReviewState.DONE for item in moving.file)
    print(f"{len(moving.file)} {decision.plural} move: {len(moving.file) - closed} open, {closed} closed.")
    for tag in decision.tags:
        print(f"{len(moving.tag)} List items of {decision.plural} get the tag {tag.text}.")
    print(f"{len(moving.close)} List items of closed {decision.plural} close.")
    return apply(decision, moving, members) if write else 0


def record_decision(item: list_records.ListItem, decision: the_list.ListDecision) -> None:
    """Write a close of the item as a decline, and a new owner as an approval, while the record is open.

    A record with an outcome, or one already approved, keeps its record.
    """
    report = item.report
    assert isinstance(report, list_records.ListReport)
    if report.kind is list_records.ReportKind.PROPOSAL:
        if report.evidence_key not in item.record_details and not report.evidence_key.startswith("proposal/" + proposals_table.BACKLOG_KEY):
            record_proposal_decision(item, Path(report.evidence_key.removeprefix("proposal/")), decision)
    elif report.evidence_key not in item.record_details:
        record_efficiency_decision(item, report.evidence_key, decision)


def record_efficiency_decision(item: list_records.ListItem, evidence_key: str, decision: the_list.ListDecision) -> None:
    if candidates.moved():
        return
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
            _ = efficiency_reviews.record(ledger, identity, f"Decline: #{item.number} closed", NoMark())
        elif not isinstance(item.owner, list_records.UnassignedOwner):
            owner = staff.snapshot().page_name(item.owner)
            _ = efficiency_reviews.record(ledger, identity, f"Approve: #{item.number} assigned to {owner}",
                                          ReviewMark.DONE)


class ProposalAnswered(ValueError):
    """The proposal got an answer or closed after the List write read it."""


def record_proposal_decision(item: list_records.ListItem, path: Path, decision: the_list.ListDecision) -> None:
    if proposal_issue.moved():
        return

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
        _ = proposal_issue.record_review(path, (f"Decline: #{item.number} closed",), NoMark(), day)
        return
    if isinstance(item.owner, list_records.UnassignedOwner):
        return
    events = (f"Approve: #{item.number} assigned to {staff.snapshot().page_name(item.owner)}",)
    try:
        proposal_issue.approve_from_review(path, item.owner, day, events, check=check)
    except proposal_issue.Refusal:
        _ = proposal_issue.record_review(path, events, ReviewMark.DONE, day, check=check)


def close_ledger_line(ledger: Path, index: int, save: Callable[[], tuple[bool, str]]) -> tuple[bool, str]:
    """Check the List rows before saving the outcome and closing the rows."""
    if candidates.moved():
        return False, ""
    with efficiency_reviews.improvement_ledger_lock(ledger):
        close_items = the_list.prepare_report_closure(list_records.ReportKind.EFFICIENCY, f"efficiency/{ledger}/{index}",
                                                     source=DECISIONS["efficiency"].source)
        changed, line = save()
        close_items(efficiency_words(line))
    return changed, line


@admitted
def main(arguments: list[str]) -> int:
    match arguments:
        case ["move", kind] if kind in DECISIONS:
            return move(kind, write=False)
        case ["move", kind, "--write"] if kind in DECISIONS:
            return move(kind, write=True)
        case ["add-improvement", owner, title]:
            try:
                destination = add_improvement(staff.StaffId(owner), title, staff.snapshot())
            except (OSError, ValueError, staff.StaffRefused) as error:
                print(f"Cannot file the improvement: {error}", file=sys.stderr)
                return 1
            prefix = "L" if proposal_issue.moved() else ""
            print(f"List item {prefix}{destination.number}")
            return 0
        case _:
            print(USAGE, file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
