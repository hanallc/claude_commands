"""Move proposal reports, fields and Review messages into the List."""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import TypedDict, cast
from urllib.parse import parse_qs

from scripts.review_links import change_page, new_item_dialog, review_link, send_hold

from scripts.lib.showrunner_state import state_root
from scripts.production import list_exchange, list_records, new_records, obsolete_records, proposal_issue, staff, the_list
from scripts.production.issues import Issue, issue_text_header
from scripts.production.list_records import ItemState, ListItem, ListReport, ReportKind
from scripts.style import style_proposals


class ProposalSource(TypedDict):
    key: str
    path: str
    digest: str
    group: str


@dataclass(frozen=True)
class Proposal:
    report: ListReport
    details: new_records.ProposalDetails
    messages: tuple[list_exchange.FiledExchange, ...]
    group: str


type Proposals = tuple[Proposal, ...]

MOVED_FIELDS = frozenset(("report", "later_reports", "record_details", "filed_exchanges"))


def records() -> Iterable[tuple[str, Path, bool]]:
    docs = Path.home() / "rust/hanadocs/issues"
    for path in sorted([*docs.glob("*.md"), *state_root().glob("*/proposals/*.md")]):
        issue = Issue(path, issue_text_header(path.read_text()).decoded_fields())
        if issue.value("proposal_id"):
            yield f"proposal/{path}", path, issue.value("status") == "open"


def old_links(known: obsolete_records.OldRecords) -> dict[str, str]:
    return {key: row.destination.encode() for key, row in known.targets.items()
            if key.startswith("proposal/") and key not in known.sources}


def digest(_: str, path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _words(text: str, item: ListItem) -> str:
    return text.partition("\n---\n")[2].strip() or item.title


def group(item: ListItem, key: str, path: Path) -> str:
    saved = list_records.report_with_key(item, key)
    if not isinstance(saved, ListReport):
        return "title only"
    words = _words(path.read_text(), item)
    if saved.words == words:
        return "current"
    if saved.words == item.title:
        return "title only"
    if item.state is ItemState.CLOSED:
        return "earlier closed"
    if item.state is ItemState.NEW:
        return "earlier open"
    raise ValueError(f"{key}: {item.id} is {item.state} and holds an earlier edition.")


def saved_sends(known: obsolete_records.OldRecords) -> Iterable[str]:
    """Read pending deliveries and Undo forms without starting the delivery workers."""
    prefixes = ("proposal/", new_item_dialog.KEY_PREFIX + "proposal/")
    status = change_page.DeliveryStatus(review_link.review_root())
    for path in status.read_view().paths:
        slots = cast(change_page.StoredDeliverySlots, json.loads(path.read_bytes()))
        if not (message := slots.get("review_message")):
            continue
        source = Path(message["source"])
        row = message.get("row", source.stem)
        page = change_page.ReviewMessagePage(source, source.parent, (row,), "", message)
        if page.delivery_confirmed():
            continue
        keys = [value for value in (row, message["source"]) if value.startswith(prefixes)]
        if not keys:
            key = f"proposal/{source}"
            if (key in known.targets or key in known.sources or source.parent.name == "proposals"
                    or source.parent == Path.home() / "rust/hanadocs/issues" and source.suffix == ".md"
                    and not source.name.startswith("question-")):
                keys.append(key)
        if (reply := message.get("scoped_reply")) and reply["key"].startswith(prefixes):
            keys.append(reply["key"])
        yield from dict.fromkeys(keys)
    for path in (status.root / send_hold.HOLD_FOLDER).glob("*.json"):
        hold = cast(send_hold.HoldFile, json.loads(path.read_bytes()))
        if hold["state"] == "pending" or hold["state"] == "applying":
            fields = parse_qs(base64.b64decode(hold["body"]).decode())
            for name in ("row", "key", "card"):
                for key in fields.get(name, []):
                    if key.startswith(prefixes):
                        yield key


def _messages(key: str, issue: Issue) -> Iterable[list_exchange.FiledExchange]:
    messages: list[list_exchange.FiledExchange] = []
    for raw in issue.fields.get(proposal_issue.REVIEW_LOG_FIELD, []):
        event = cast(dict[str, str], json.loads(raw))
        words = event["words"]
        if re.fullmatch(r"moved to List item [1-9][0-9]*", words):
            continue
        if words.partition(":")[0] not in ("feedback sent", "Decline"):
            raise ValueError(f"{key}: Unknown proposal event {words.partition(':')[0]}")
        stamp = event.get("time", "")
        asked = datetime.fromisoformat(stamp) if stamp else list_exchange.TimeNotRecorded.ABSENT
        position = proposal_issue.next_proposal_position(key, messages)
        message = proposal_issue.proposal_message(key, position, event["who"], words, asked)
        messages.append(message)
        yield message


def read(row: ProposalSource, item: ListItem) -> Proposals:
    key, path = row["key"], Path(row["path"])
    text = path.read_text()
    if digest(key, path) != row["digest"]:
        raise ValueError(f"{key}: the source digest changed")
    issue = Issue(path, issue_text_header(text).decoded_fields())
    details = proposal_issue.proposal_details(text)
    if (item.state is ItemState.CLOSED and isinstance(item.closed, datetime) and issue.value("status") == "open"
            and style_proposals.is_decision(issue)
            and isinstance(proposal_issue.decision_answer(issue), proposal_issue.ApprovedDecision)):
        # The answer of nate closed the item, but the style work of the decision is still open.
        details["fields"] |= {proposal_issue.OPEN_AT_CLOSE: [item.closed.isoformat()],
                              "date_created": issue.fields["date_created"]}
    saved = list_records.report_with_key(item, key)
    words = _words(text, item)
    if isinstance(saved, ListReport):
        report = saved if row["group"] in ("current", "earlier closed") else replace(saved, words=words)
    else:
        report = ListReport(ReportKind.PROPOSAL, key, words)
    if "review_submission" in details:
        submission = new_item_dialog.read_submission(details["review_submission"])
        scope = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.PROPOSAL,
            proposal_issue.proposal_owner(issue), proposal_issue.submission_identity(issue), submission.request_id)
        if report.submission_scope and report.submission_scope != scope:
            raise ValueError(f"{key}: the report has {report.submission_scope}, but the saved form needs {scope}")
        if not report.submission_scope:
            report = replace(report, submission_scope=scope)
    return (Proposal(report, details, tuple(_messages(key, issue)), row["group"]),)


def _merge(item: ListItem, proposals: Proposals) -> ListItem:
    history = list(item.filed_exchanges)
    details = item.record_details.copy()
    for proposal in proposals:
        key = proposal.report.evidence_key
        details[key] = proposal.details
        item = list_records.with_report(item, proposal.report)
        merge_messages(history, key, proposal.messages)
    return replace(item, record_details=details, filed_exchanges=tuple(history))


def merge_messages(history: list[list_exchange.FiledExchange], key: str,
                   messages: tuple[list_exchange.FiledExchange, ...]) -> None:
    available = {entry.exchange_id: entry for entry in history if entry.source_key == key}
    unmatched: list[list_exchange.FiledExchange] = []
    for message in messages:
        existing = available.pop(message.exchange_id, None)
        if existing is None:
            unmatched.append(message)
        elif (existing.question, existing.asker, existing.asked_at) != (message.question, message.asker, message.asked_at):
            raise ValueError(f"{key}: the item and file disagree on {message.exchange_id}")

    # Match all exact words before comparing the action of any remaining entry.
    remaining: list[list_exchange.FiledExchange] = []
    for message in unmatched:
        for entry in available.values():
            if (entry.question, entry.asker, entry.asked_at) == (message.question, message.asker, message.asked_at):
                del available[entry.exchange_id]
                break
        else:
            remaining.append(message)
    for message in remaining:
        if isinstance(message.asked_at, datetime) and any(
                entry.asker == message.asker and entry.asked_at == message.asked_at
                and entry.question.partition(":")[0] == message.question.partition(":")[0]
                for entry in available.values()):
            raise ValueError(f"{key}: the item and file disagree on {message.exchange_id}")
        history.append(message)


def compare(item: ListItem, proposals: Proposals) -> bool:
    return _merge(item, proposals) == item


def join(first: Proposals, second: Proposals) -> Proposals:
    return first + second


def save(keeper: staff.StaffId, identity: str, proposals: Proposals) -> None:
    the_list.save_proposal(keeper, identity, lambda item: _merge(item, proposals), in_move=True)


def describe(proposals: Proposals) -> str:
    return ", ".join(f"{proposal.group}, {len(proposal.messages)} messages" for proposal in proposals)


def verify(row: ProposalSource, original: ListItem, item: ListItem) -> bool:
    """Check the fields that the move writes. The inventory check reads the other fields during the stop."""
    expected = _merge(original, read(row, original))
    return all(getattr(item, name) == getattr(expected, name) for name in MOVED_FIELDS)


def change_source(planned: ProposalSource) -> None:
    path = Path(planned["path"])
    _ = path.write_bytes(path.read_bytes() + b"\n")


def change_history(keeper: staff.StaffId, identity: str) -> None:
    store = list_records.item_store(keeper)
    fields, body = store.read(identity)
    store.write(identity, {**fields, "record_details": "{}"}, body)
