#!/usr/bin/env python3
"""Register updates, questions and answers for a production.

Question records use the proposals folder or the owner's question folder.
Fixed staff ids identify their askers.
The JSON list stores ordinary reminders only.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Literal, NamedTuple, NotRequired, Protocol, TypedDict, cast, overload
from types import ModuleType
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    # The CLI and its readers must use the same QuestionRecord class.
    sys.modules["scripts.production.update_registration"] = sys.modules[__name__]

from scripts.list_stop.admission import admitted
from scripts.production import list_destination, list_records, list_settings
from scripts.production.production_doc import (
    EnrolledPaths, Production, Refusal, read_production, resolve_production_paths,
)

from scripts.production import change_routing, delivery_state, showrunners, session_staff, showrunner_tree, staff, unit_lookup
from scripts.production.proposals_folder import issues_folder
from scripts.production.store_owner import showrunner_id
from scripts.console_text import check as console_text
from scripts.production import list_exchange, new_item_answer, production_log, record_store
from scripts.production.record_store import has_line_break, state_root
from scripts.production.issues import Issue, frontmatter, issue_text_header, source_paths
from scripts.lib import after_locks, urgency
from scripts.lib.urgency import Urgency, UrgencyError
from scripts.lib.atomic_file import write_locked_atomic, write_text_atomic
from scripts.lib.git_exclude import require_untracked_ignored
from scripts.lib.user_zone import user_zone

from scripts.review_links import new_item_dialog, question_path, reply_proofs, reply_tokens, review_events
from scripts.review_links.new_item_dialog import QuestionId

from scripts.lib import conf, names
from scripts.lib.process_failure import failure_detail
from scripts.lib.step_report import report
from scripts.agents.remote import local_machine
from scripts.production.development_roles import base_kind

if TYPE_CHECKING:
    from scripts.console_text import check as console_text
    from scripts.notify import review


class InputError(Exception):
    pass


STARTED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?$")
UNREADABLE_LIST = "needs-user list unreadable"

@dataclass(frozen=True)
class DueNow:
    pass


@dataclass(frozen=True)
class DeferredUntil:
    at: datetime


@dataclass(frozen=True)
class AwaitingReply:
    """The user sent the asker a follow-up; the question is not due until the asker replies."""
    sent: datetime
    later: datetime | question_path.NoLaterTime = question_path.NO_LATER


OutstandingTiming = DueNow | DeferredUntil | AwaitingReply


def outstanding_later(timing: OutstandingTiming) -> datetime | question_path.NoLaterTime:
    if isinstance(timing, DeferredUntil):
        return timing.at
    if isinstance(timing, AwaitingReply):
        return timing.later
    return question_path.NO_LATER


@dataclass(frozen=True)
class Followup:
    """A follow-up the user sent the asker, and the asker's reply."""
    followup: str
    reply: str


@dataclass(frozen=True)
class Ranking:
    """The item's urgency and the preceding item's text."""
    urgency: Urgency = Urgency()
    follows: str = ""


@dataclass(frozen=True)
class OutstandingReminder:
    since: datetime
    text: str
    timing: OutstandingTiming = DueNow()
    rank: Ranking = Ranking()


@dataclass(frozen=True)
class OutstandingQuestion:
    since: datetime
    text: str
    question: str
    timing: OutstandingTiming = DueNow()
    rank: Ranking = Ranking()
    # The fixed staff id identifies the asker for the answer relay.
    asked_by: str = ""
    followups: tuple[Followup, ...] = ()


@dataclass(frozen=True, kw_only=True)
class SentOutstandingQuestion(OutstandingQuestion):
    key: str
    recipient: staff.StaffId

    @property
    def reference_text(self) -> str:
        return f"{self.text} ({self.key})"

    def read_command(self) -> str:
        return ("~/.claude/scripts/lib/py ~/.claude/scripts/production/update_registration.py answer "
                f"--production {shlex.quote(self.recipient)} --key {shlex.quote(self.key)}")


@dataclass(frozen=True)
class ReviewedOutstandingQuestion:
    since: datetime
    text: str
    question: str
    reviewed: str
    timing: OutstandingTiming = DueNow()
    rank: Ranking = Ranking()
    # The fixed staff id identifies the asker for the answer relay.
    asked_by: str = ""
    followups: tuple[Followup, ...] = ()


@dataclass(frozen=True)
class ReviewUnavailableOutstandingQuestion:
    since: datetime
    text: str
    question: str
    reason: str
    timing: OutstandingTiming = DueNow()
    rank: Ranking = Ranking()
    # The fixed staff id identifies the asker for the answer relay.
    asked_by: str = ""
    followups: tuple[Followup, ...] = ()


Outstanding = (OutstandingReminder | OutstandingQuestion | ReviewedOutstandingQuestion
               | ReviewUnavailableOutstandingQuestion)


def check_keys(fields: dict[str, object], allowed: set[str], where: str) -> None:
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise InputError(f"{where}: unknown field(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def read_parts(value: object, where: str) -> QuestionParts:
    """Read stored question parts; the full question text stays in `question` for every other reader."""
    if not isinstance(value, dict):
        raise InputError(f"{where}.parts: expected an object")
    fields = cast(dict[str, object], value)
    check_keys(fields, {"ask", "context", "items", "recommend", "choices"}, where + ".parts")
    texts = {key: fields.get(key) for key in ("ask", "context", "recommend")}
    lists = {key: fields.get(key) for key in ("items", "choices")}
    if not all(isinstance(text, str) for text in texts.values()) or not all(
            isinstance(entries, list) and all(isinstance(entry, str) for entry in cast(list[object], entries))
            for entries in lists.values()):
        raise InputError(f"{where}.parts: expected text ask, context and recommend, and lists of text items and choices")
    return QuestionParts(ask=cast(str, texts["ask"]), context=cast(str, texts["context"]),
                         items=cast(list[str], lists["items"]), recommend=cast(str, texts["recommend"]),
                         choices=cast(list[str], lists["choices"]))


def question_text(parts: QuestionParts) -> str:
    """Write the parts as one full question for /next, messages, the review and older readers."""
    blocks = [parts["ask"], parts["context"],
              "\n".join(f"{number}. {item}" for number, item in enumerate(parts["items"], 1)),
              f"Recommended: {parts['recommend']}" if parts["recommend"] else "",
              "Choices:\n" + "\n".join(f"- {choice}" for choice in parts["choices"]) if parts["choices"] else ""]
    return "\n\n".join(block for block in blocks if block.strip())


@dataclass(frozen=True)
class ValidQuestionTitle:
    text: str


@dataclass(frozen=True)
class RefusedQuestionTitle:
    reason: str


def check_question_title(text: str) -> ValidQuestionTitle | RefusedQuestionTitle:
    """Check the title before a new or changed question reaches storage."""
    limit = conf.read_or_repository("production").whole("question_title_max_chars")
    if not text.strip() or has_line_break(text):
        return RefusedQuestionTitle("must be one nonempty line; put the rest in --context and --item")
    if len(text) > limit:
        return RefusedQuestionTitle(f"has {len(text)} characters; the limit is {limit}; put the rest in --context and --item")
    return ValidQuestionTitle(text)


def read_ranking(fields: dict[str, object], where: str) -> Ranking:
    """An item's `urgency`, `due`, `marked` and `follows`; none of them is a normal item."""
    follows = fields.get("follows", "")
    if not isinstance(follows, str) or "\n" in follows:
        raise InputError(f"{where}.follows: expected one line of text")
    try:
        return Ranking(urgency.from_fields(fields), follows.strip())
    except UrgencyError as error:
        raise InputError(f"{where}: {error}") from None


def read_pending_followup(value: object, where: str) -> PendingFollowup | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InputError(f"{where}.followup: expected an object")
    fields = cast(dict[str, object], value)
    check_keys(fields, {"text", "sent", "recipient"}, where + ".followup")
    text, sent = fields.get("text"), fields.get("sent")
    if not isinstance(text, str) or not text.strip():
        raise InputError(f"{where}.followup.text: expected the follow-up text")
    if not isinstance(sent, str) or not STARTED.match(sent):
        raise InputError(f"{where}.followup.sent: expected YYYY-MM-DDTHH:MM")
    pending = PendingFollowup(text=text, sent=sent)
    if "recipient" in fields:
        recipient = fields["recipient"]
        if (not isinstance(recipient, str) or not recipient or recipient != recipient.strip()
                or has_line_break(recipient)):
            raise InputError(f"{where}.followup.recipient: expected a staff ID")
        pending["recipient"] = staff.StaffId(recipient)
    return pending


def read_followups(value: object, where: str) -> tuple[Followup, ...]:
    if not isinstance(value, list):
        raise InputError(f"{where}.followups: expected a list")
    exchanges: list[Followup] = []
    for index, entry in enumerate(cast(list[object], value)):
        if not isinstance(entry, dict):
            raise InputError(f"{where}.followups[{index}]: expected an object")
        fields = cast(dict[str, object], entry)
        location = f"{where}.followups[{index}]"
        check_keys(fields, {"followup", "reply", "question_id", "replied_at", "review_unavailable"}, location)
        followup, reply = fields.get("followup"), fields.get("reply")
        if not isinstance(followup, str) or not isinstance(reply, str) or not followup.strip() or not reply.strip():
            raise InputError(f"{where}.followups[{index}]: expected the follow-up and its reply")
        if "question_id" in fields and (not isinstance(fields["question_id"], str) or not fields["question_id"]):
            raise InputError(f"{where}.followups[{index}].question_id: expected an ID")
        if "review_unavailable" in fields and not isinstance(fields["review_unavailable"], str):
            raise InputError(f"{location}.review_unavailable: expected reason text")
        if "replied_at" in fields:
            try:
                stamp = fields["replied_at"]
                if not isinstance(stamp, str):
                    raise ValueError
                _ = datetime.fromisoformat(stamp)
            except ValueError:
                raise InputError(f"{where}.followups[{index}].replied_at: expected a time") from None
        exchanges.append(Followup(followup, reply))
    return tuple(exchanges)


def check_reply_log_positions(value: object, exchanges: int, where: str) -> None:
    if not isinstance(value, dict):
        raise InputError(f"{where}.reply_log_positions: expected an object")
    positions = cast(dict[object, object], value)
    exchange_numbers = {str(number) for number in range(exchanges)}
    if not all(number in exchange_numbers and type(index) is int and index >= 0
               for number, index in positions.items()):
        raise InputError(f"{where}.reply_log_positions: expected exchange numbers and log positions")


def parse_outstanding_entries(entries: object, path: Path) -> list[Outstanding]:
    """Validate reminder and question fields from their owning stores."""
    if not isinstance(entries, list):
        raise InputError(f"{path}: expected a JSON list")
    items: list[Outstanding] = []
    for index, entry in enumerate(cast(list[object], entries)):
        where = f"{path}[{index}]"
        if not isinstance(entry, dict):
            raise InputError(f"{where}: expected an object")
        fields = cast(dict[str, object], entry)
        check_keys(fields, {"since", "text", "after", "question", "parts", "reviewed", "review_unavailable", "urgency",
                            "due", "marked", "follows", "asked_by", "followup", "followups", "review_id", "review_log", "waiting_why",
                            "review_submission", "reply_log_positions", "answered_at", "request_key", "list_withdrawal",
                            "closed_by", "permission_refusals", "permission_refusals_settled", "permission_refusal_reopened_by",
                            "permission_refusal_withdrawn",
                            "studio_filing_error", "refusal_card"}, where)
        refusals = fields.get("permission_refusals", [])
        if not isinstance(refusals, list) or any(not isinstance(key, str) for key in cast(list[object], refusals)):
            raise InputError(f"{where}.permission_refusals: expected a list of refusal IDs")
        if "permission_refusal_reopened_by" in fields and fields["permission_refusal_reopened_by"] not in refusals:
            raise InputError(f"{where}.permission_refusal_reopened_by: expected a covered refusal ID")
        if "permission_refusal_withdrawn" in fields and (not refusals or fields["permission_refusal_withdrawn"] is not True):
            raise InputError(f"{where}.permission_refusal_withdrawn: expected true on a refusal question")
        if "studio_filing_error" in fields and (not refusals or not isinstance(fields["studio_filing_error"], str)):
            raise InputError(f"{where}.studio_filing_error: expected an error for a refusal question")
        if "refusal_card" in fields and (not refusals or _read_refusal_card(fields["refusal_card"]) is None):
            raise InputError(f"{where}.refusal_card: expected refusal card fields")
        settled = fields.get("permission_refusals_settled", [])
        if not isinstance(settled, list) or any(key not in refusals for key in cast(list[object], settled)):
            raise InputError(f"{where}.permission_refusals_settled: expected covered refusal IDs")
        details: new_item_dialog.SubmissionOrigin = new_item_dialog.NoReviewSubmission()
        if "review_submission" in fields:
            try:
                details = new_item_dialog.read_submission(fields["review_submission"])
            except ValueError as error:
                raise InputError(f"{where}.review_submission: {error}") from error
        if "parts" in fields:
            _ = read_parts(fields["parts"], where)
        rank = read_ranking(fields, where)
        since, text, after = fields.get("since"), fields.get("text"), fields.get("after")
        if not isinstance(since, str) or not STARTED.match(since):
            raise InputError(f"{where}.since: expected YYYY-MM-DDTHH:MM")
        try:
            later = question_path.read_legacy_later(after)
        except ValueError as error:
            raise InputError(f"{where}.after: {error}") from error
        if not isinstance(text, str) or not text.strip():
            raise InputError(f"{where}.text: expected nonempty text")
        # Read legacy titles so the replacement can name their problems.
        timing: OutstandingTiming = DueNow() if isinstance(later, question_path.NoLaterTime) else DeferredUntil(later)
        pending = read_pending_followup(fields.get("followup"), where)
        if pending is not None:
            timing = AwaitingReply(datetime.fromisoformat(pending["sent"]), later)
        followups = read_followups(fields.get("followups", []), where)
        if "reply_log_positions" in fields:
            check_reply_log_positions(fields["reply_log_positions"], len(followups), where)
        if "answered_at" in fields:
            answered_at = fields["answered_at"]
            try:
                if not isinstance(answered_at, str):
                    raise ValueError
                _ = datetime.fromisoformat(answered_at)
            except ValueError:
                raise InputError(f"{where}.answered_at: expected a time") from None
        since_at = datetime.fromisoformat(since)
        question = fields.get("question")
        reviewed, unavailable = fields.get("reviewed"), fields.get("review_unavailable")
        asked_by = fields.get("asked_by", "")
        if not isinstance(asked_by, str) or "\n" in asked_by or ("asked_by" in fields and not asked_by.strip()):
            raise InputError(f"{where}.asked_by: expected one non-empty line")
        if "question" not in fields:
            if any(key in fields for key in ("reviewed", "review_unavailable", "asked_by", "followup", "followups")):
                raise InputError(f"{where}: question required for a review result, an asker or a follow-up")
            items.append(OutstandingReminder(since_at, text, timing, rank))
            continue
        if not isinstance(question, str) or not question.strip():
            raise InputError(f"{where}.question: expected non-empty full question")
        if "reviewed" in fields:
            if not isinstance(reviewed, str) or not reviewed.strip() or "review_unavailable" in fields:
                raise InputError(f"{where}.reviewed: expected completed review without an unavailable result")
            items.append(ReviewedOutstandingQuestion(since_at, text, question, reviewed, timing, rank, asked_by, followups))
        elif "review_unavailable" in fields:
            if not isinstance(unavailable, str):
                raise InputError(f"{where}.review_unavailable: expected reason text")
            items.append(ReviewUnavailableOutstandingQuestion(since_at, text, question, unavailable, timing, rank, asked_by,
                                                              followups))
        elif isinstance(details, new_item_dialog.ReviewSubmission):
            identity = QuestionId.parse(fields.get("review_id"))
            if identity is None or not asked_by:
                raise InputError(f"{where}: a sent Question requires a native ID and recipient.")
            recipient = staff.StaffId(asked_by)
            key = new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION, recipient, identity,
                                                 details.request_id)
            items.append(SentOutstandingQuestion(since_at, text, question, timing, rank, asked_by, followups,
                                                 key=key, recipient=recipient))
        else:
            items.append(OutstandingQuestion(since_at, text, question, timing, rank, asked_by, followups))
    return sorted(items, key=lambda item: item.since.replace(tzinfo=item.since.tzinfo or user_zone()).timestamp())


class ReportItem(TypedDict):
    """A report that the user requested until the specified time."""
    text: str
    until: str


def reports_path(name: str, *, identities: QuestionStaff | None = None) -> Path:
    path = outstanding_file(name, identities=identities)
    return path.parent.parent / "reports" / path.name


class InstancePresent(NamedTuple):
    output: str


class InstanceAbsent(NamedTuple):
    pass


class QuestionParts(TypedDict):
    """The parts of a question that the Questions page shows as separate sections."""
    ask: str
    context: str
    items: list[str]
    recommend: str
    choices: list[str]


class PendingFollowup(TypedDict):
    """A follow-up that waits for a reply."""
    text: str
    sent: str
    recipient: NotRequired[staff.StaffId]


class FollowupExchange(TypedDict):
    followup: str
    reply: str
    question_id: NotRequired[str]
    replied_at: NotRequired[str]
    review_unavailable: NotRequired[str]


class WithdrawalListState(StrEnum):
    NEW = "New"
    OTHER = "Other"
    CHECK_LOG = "Check List log"


class ListQuestionWithdrawalFields(TypedDict):
    destination: str
    caller: str
    source: str
    words: str
    closed_at: str
    list_state: NotRequired[WithdrawalListState]
    closer_name: NotRequired[str]
    from_legacy_withdrawal: NotRequired[bool]


class OutstandingItem(TypedDict):
    refusal_card: NotRequired[RefusalCardFields]
    permission_refusals: NotRequired[list[str]]
    permission_refusals_settled: NotRequired[list[str]]
    permission_refusal_reopened_by: NotRequired[str]
    permission_refusal_withdrawn: NotRequired[Literal[True]]
    studio_filing_error: NotRequired[str]
    waiting_why: NotRequired[str]
    review_id: NotRequired[str]
    review_log: NotRequired[str]
    review_submission: NotRequired[dict[str, object]]
    since: str
    text: str
    after: NotRequired[str]
    question: NotRequired[str]
    parts: NotRequired[QuestionParts]
    reviewed: NotRequired[str]
    review_unavailable: NotRequired[str]
    urgency: NotRequired[str]
    due: NotRequired[str]
    marked: NotRequired[str]
    follows: NotRequired[str]
    asked_by: NotRequired[str]
    followup: NotRequired[PendingFollowup]
    followups: NotRequired[list[FollowupExchange]]
    reply_log_positions: NotRequired[dict[str, int]]
    answered_at: NotRequired[str]
    closed_by: NotRequired[str]
    list_withdrawal: NotRequired[ListQuestionWithdrawalFields]


class QuestionRegistration(TypedDict):
    time: str
    text: str
    reviewed: NotRequired[str]
    question: NotRequired[str]
    withdrawn: NotRequired[str]


class AnsweredItem(TypedDict):
    time: str
    name: str
    text: str
    question: NotRequired[str]
    asked_by: NotRequired[str]


@dataclass(frozen=True)
class UnitAsker:
    unit: str


@dataclass(frozen=True)
class ShowrunnerAsker:
    pass


@dataclass(frozen=True)
class AskerNotRecorded:
    reason: str


@dataclass(frozen=True)
class OpenItemWithoutAsker:
    pass


@dataclass(frozen=True)
class StaffAsker:
    member_id: staff.StaffId


@dataclass(frozen=True)
class ProducerQuestions:
    """A producer owns questions without a production document."""

    owner: staff.StaffRow

    @property
    def name(self) -> str:
        return self.owner.name

    @property
    def zone(self) -> ZoneInfo:
        return user_zone()


QuestionScope = Production | ProducerQuestions


def question_owner(reference: str, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Resolve a fixed staff reference or a producer's current name."""
    return record.by_member_reference(reference) or next(
        (row for row in record.rows if base_kind(row.kind) == "producer" and row.name == reference), None)


def question_scope(reference: str | staff.StaffRow, record: staff.StaffSnapshot) -> QuestionScope:
    """Read the question owner without requiring a producer to have a production."""
    owner = reference if isinstance(reference, staff.StaffRow) else question_owner(reference, record)
    return ProducerQuestions(owner) if owner is not None and base_kind(owner.kind) == "producer" else read_production(reference, record)


def question_source(scope: QuestionScope) -> Path | staff.StaffRow:
    """Select a production document or a producer's fixed staff row."""
    return scope.owner if isinstance(scope, ProducerQuestions) else scope.doc


@dataclass(frozen=True)
class QuestionStaff:
    """One command's staff identities and current display labels."""

    record: staff.StaffSnapshot
    sources: session_staff.MemberSources

    @classmethod
    def read(cls, *, sources: list[Path] | None = None) -> QuestionStaff:
        if sources is None:
            return cls.for_record(staff.snapshot())
        record = staff.snapshot()
        return cls(record, session_staff.member_sources(dependencies=sources.append))

    @classmethod
    def for_record(cls, record: staff.StaffSnapshot,
                   sources: session_staff.MemberSources | None = None) -> QuestionStaff:
        if sources is None:
            dependencies = staff.RecordInputs()
            sources = session_staff.member_sources(dependencies=dependencies)
        return cls(record, sources)

    def owner(self, document: Path) -> staff.StaffRow:
        """Select the production owner from the command's staff snapshot."""
        try:
            return unit_lookup.doc_owner(document, self.record)
        except staff.StaffUnreadable as error:
            raise RegistrationFailure("questions", str(error)) from error

    def asker(self, production: QuestionScope, unit: str = "") -> staff.StaffRow:
        parent = production.owner
        if not unit:
            return parent
        row = self.record.by_member_reference(unit)
        if row is not None:
            if base_kind(row.kind) != "unit" or row.parent != staff.ReportsTo(parent.id):
                raise RegistrationFailure("ask", f"{unit} is not a unit of {production.name}")
            return row
        selector = session_staff.UnitMember(production.name, unit)
        found = session_staff.unit_match(selector, self.record, parent=session_staff.RequiredParent(parent))
        if isinstance(found, session_staff.NoSuchMember):
            raise RegistrationFailure("ask", f"{unit} is not a unit of {production.name}")
        return found.row

    def display(self, row: staff.StaffRow) -> tuple[str, str]:
        parent = row if base_kind(row.kind) in ("showrunner", "producer") else self.record.parent_of(row)
        return parent.name if parent else "", row.name

    def documents(self) -> dict[str, staff.StaffRow]:
        """Return local showrunner rows by name."""
        return {row.name: row for row in self.record.rows
                if base_kind(row.kind) == "showrunner" and isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))
                and row.doc.machine == local_machine()}

    def production_of(self, session_id: str) -> str | None:
        """Return the current question owner's staff name."""
        row = self.record.by_current_session(session_id) if session_id else None
        return row.name if row is not None and base_kind(row.kind) in ("showrunner", "producer") else None

    def names(self, name: str, below: bool = False) -> list[str]:
        """Select descendants through fixed parent ids, including owners without timers."""
        owner = question_owner(name, self.record)
        if owner is not None and base_kind(owner.kind) == "producer":
            return [owner.name]
        return showrunner_tree.user_facing(name, below, record=self.record)


QuestionAsker = StaffAsker | UnitAsker | ShowrunnerAsker | AskerNotRecorded | OpenItemWithoutAsker


def question_asker(fields: OutstandingItem | AnsweredItem,
                   missing: OpenItemWithoutAsker | AskerNotRecorded,
                   identities: QuestionStaff | None = None) -> QuestionAsker:
    name = fields.get("asked_by")
    if not isinstance(name, str) or not name.strip():
        return missing
    if identities is not None:
        row = identities.record.by_member_reference(name)
        if row is not None:
            return StaffAsker(row.id)
        if name != SHOWRUNNER_ASKER:
            return AskerNotRecorded(f"staff member {name} is unavailable")
    return ShowrunnerAsker() if name == SHOWRUNNER_ASKER else UnitAsker(name)


@dataclass(frozen=True)
class NoAnswerRelay:
    """The owning showrunner receives the page answer."""


@dataclass(frozen=True)
class AnswerRelay:
    """The CLI line and fixed recipient describe the same relay decision."""

    line: str
    recipient: staff.StaffId | NoAnswerRelay
    unit: str = ""

    def recipient_or_owner(self, owner: staff.StaffId) -> staff.StaffId:
        return self.recipient if isinstance(self.recipient, str) else owner


def answer_relay(production: QuestionScope, name: str, asker: QuestionAsker,
                 identities: QuestionStaff | None = None) -> AnswerRelay:
    identities = identities if identities is not None else QuestionStaff.read()

    def target(line: str, reference: str = "", unit: str = "") -> AnswerRelay:
        row = identities.record.by_member_reference(reference) if reference else None
        if row is None and reference:
            row = next((member for member in identities.record.rows
                        if base_kind(member.kind) == "showrunner" and member.name == reference), None)
        return AnswerRelay(line, row.id if row is not None else NoAnswerRelay(), unit)

    owner = "this production" if name == production.name else f"{name}, below this production"
    if isinstance(asker, OpenItemWithoutAsker):
        return target(f"relay: none; the item belongs to {owner}")
    if isinstance(asker, AskerNotRecorded):
        return target(f"relay: none; {asker.reason}; the item belongs to {owner}")
    if isinstance(asker, StaffAsker):
        row = identities.record.by_member_reference(asker.member_id)
        if row is None:
            return target(f"relay: none; staff member {asker.member_id} is unavailable")
        if base_kind(row.kind) == "producer":
            return target(f"relay: to {row.name} (staff {row.id})", row.id)
        current_owner = production.owner
        current_name, label = identities.display(row)
        if base_kind(row.kind) == "showrunner":
            if row.id == current_owner.id:
                return target("relay: none; this showrunner asked it")
            loaded = names.runtime_names()
            label = loaded.job("showrunner") if isinstance(loaded, names.Names) else "requesting role (display name unavailable)"
        elif row.parent == staff.ReportsTo(current_owner.id):
            current_name = production.name
        if current_name != production.name:
            return target(f"relay: to the showrunner of {current_name}, for {label} (staff {row.id})", current_name, label)
        return target(f"relay: to {label} (staff {row.id})", row.id, label)
    if name != production.name:
        if isinstance(asker, UnitAsker):
            label = asker.unit
        else:
            loaded = names.runtime_names()
            label = loaded.job("showrunner") if isinstance(loaded, names.Names) else "requesting role (display name unavailable)"
        return target(f"relay: to the showrunner of {name}, for {label}", name, label)
    if isinstance(asker, ShowrunnerAsker):
        return target("relay: none; this showrunner asked it")
    return target(f"relay: to {asker.unit}", asker.unit, asker.unit)


def question_relay(record: QuestionRecord, production: QuestionScope, identities: QuestionStaff) -> AnswerRelay:
    if "permission_refusals" in record.item and (asker := identities.record.by_id(record.asker)) is not None:
        return AnswerRelay(f"relay: to {asker.name} (staff {asker.id})", asker.id, asker.name)
    return answer_relay(production, production.name, question_asker(record.item, OpenItemWithoutAsker(), identities),
                        identities)



def relay_line(production: QuestionScope, name: str, asker: QuestionAsker,
               identities: QuestionStaff | None = None) -> str:
    return answer_relay(production, name, asker, identities).line


def answered_items(outstanding: Path, now: datetime) -> list[AnsweredItem]:
    """Read the retained answers, converting JSON fields before replaying them."""
    history = outstanding.with_suffix(".answered.jsonl")
    if not history.exists():
        return []
    retained: list[AnsweredItem] = []
    for line in history.read_text(encoding="utf-8", newline="\n").split("\n"):
        try:
            value = cast(object, json.loads(line))
            if not isinstance(value, dict):
                continue
            fields = cast(dict[str, object], value)
            stamp, name, text = fields.get("time"), fields.get("name"), fields.get("text")
            if not isinstance(stamp, str) or not isinstance(name, str) or not isinstance(text, str):
                continue
            dated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if dated.tzinfo is None or dated < now - timedelta(hours=48):
                continue
            entry = AnsweredItem(time=stamp, name=name, text=text)
            question = fields.get("question")
            if isinstance(question, str):
                entry["question"] = question
            asker = fields.get("asked_by")
            if isinstance(asker, str) and asker.strip():
                entry["asked_by"] = asker
            retained.append(entry)
        except ValueError:
            continue
    return retained


def record_answer(outstanding: Path, name: str, item: OutstandingItem, now: datetime) -> None:
    retained = [entry for entry in answered_items(outstanding, now) if entry["text"] != item["text"]]
    entry = AnsweredItem(time=now.isoformat(), name=name, text=item["text"])
    if "question" in item:
        entry["question"] = item["question"]
    if "asked_by" in item:
        entry["asked_by"] = item["asked_by"]
    write_text_atomic(outstanding.with_suffix(".answered.jsonl"),
                      "".join(json.dumps(saved) + "\n" for saved in [*retained, entry]))


def replay_answer(production: QuestionScope, item: AnsweredItem, identities: QuestionStaff | None = None) -> None:
    dated = datetime.fromisoformat(item["time"].replace("Z", "+00:00"))
    print(f"already answered {dated:%a %b %d %H:%M}")
    print(relay_line(production, item["name"],
                     question_asker(item, AskerNotRecorded("asked_by not recorded in answered record"), identities), identities))
    report("answer", "ok", f"{item['name']}: {item['text']}")


class UnitJudgment(NamedTuple):
    unit: str
    phase: str
    wait: str


class OpenReminder(NamedTuple):
    text: str
    after: str
    rank: Ranking = Ranking()


class QuestionForReview(NamedTuple):
    text: str
    after: str
    question: str
    rank: Ranking = Ranking()


class OpenQuestionWithoutText(NamedTuple):
    text: str
    after: str
    rank: Ranking = Ranking()


OpenForUserItem = OpenReminder | QuestionForReview | OpenQuestionWithoutText


def _state_question_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("The question needs text.")
    return value


class KeepOutstanding(NamedTuple):
    pass


class ReplaceOutstanding(NamedTuple):
    items: tuple[OpenForUserItem, ...]


class KeepReports(NamedTuple):
    pass


class ReplaceReports(NamedTuple):
    items: tuple[ReportItem, ...]


class ShowrunnerState(NamedTuple):
    units: tuple[UnitJudgment, ...]
    merges_held: tuple[str, ...]
    outstanding: KeepOutstanding | ReplaceOutstanding
    reports: KeepReports | ReplaceReports = KeepReports()
    # What the showrunner owes and what sets each off; a resume acts on it first.
    owed: tuple[str, ...] = ()


class RegistrationFailure(Exception):
    def __init__(self, step: str, detail: str, *, rewrite_block: str = "") -> None:
        super().__init__(f"{detail}\n\n{rewrite_block}" if rewrite_block else detail)
        self.step: str = step
        self.detail: str = detail
        self.rewrite_block: str = rewrite_block


def command(step: str, arguments: list[str], *, cwd: Path | None = None) -> str:
    result = subprocess.run(arguments, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RegistrationFailure(step, failure_detail(result))
    return result.stdout.strip()


def notifier(arguments: list[str]) -> str:
    script = Path.home() / ".claude/scripts/message/notifier.sh"
    return command("notifier", ["zsh", str(script), *arguments])


def remove_updates(owner: staff.StaffRow) -> None:
    """Remove the generated schedule files and retain reminders and history."""
    _ = notifier(["remove", f"showrunner-{owner.id}"])
    root = state_root()
    (root / "counts" / owner.id).unlink(missing_ok=True)


def instance(name: str) -> InstancePresent | InstanceAbsent:
    script = Path.home() / ".claude/scripts/message/notifier.sh"
    result = subprocess.run(["zsh", str(script), "status", name], capture_output=True, text=True, check=False)
    if result.returncode == 0:
        return InstancePresent(result.stdout.strip())
    if "no instance" in result.stdout + result.stderr or "no such instance" in result.stdout + result.stderr:
        return InstanceAbsent()
    raise RegistrationFailure("notifier", f"status: {failure_detail(result)}")


class ScheduledUpdates(NamedTuple):
    minutes: int
    aligned: bool


DEFAULT_MINUTES = 15
STALL_WATCH_INTERVAL_MINUTES = 1


class UpdatesOnDemand(NamedTuple):
    """The document has no scheduled update interval."""


def update_schedule(lines: list[str]) -> ScheduledUpdates | UpdatesOnDemand:
    line = next((line for line in lines if line.startswith("- **Updates:**")), "")
    match = re.search(r"every (\d+) minutes", line)
    # Quiet by default (user, 2026-10-13): only a line asking for a schedule makes one.
    if match is None or re.search(r"\bon demand\b", line):
        return UpdatesOnDemand()
    minutes = int(match.group(1))
    if minutes <= 0:
        raise RegistrationFailure("prompt", "Updates interval must be positive")
    return ScheduledUpdates(minutes, "on the hour" in line)


def scheduled_prompt(minutes: int, production: Production) -> str:
    source = Path(__file__).resolve().parents[2] / "commands/showrunner/produce.md"
    document = source.read_text(encoding="utf-8")
    if "The prompt:\n" not in document:
        raise RegistrationFailure("register", "The prompt: marker is missing")
    tail = document.split("The prompt:\n", 1)[1]
    if "\n**A tick**" not in tail:
        raise RegistrationFailure("register", "**A tick** marker is missing")
    template = tail.split("\n**A tick**", 1)[0]
    prompt = "\n".join(line.removeprefix("> ").removeprefix(">") for line in template.strip().splitlines())
    prompt = prompt.replace("<N>", str(minutes)).replace("<zone>", str(production.zone)).replace("<showrunner name>", production.name)
    prompt = prompt.replace("<STATE_DIR>", str(showrunners.session_state_dir(production.owner.id)))
    if not prompt.strip():
        raise RegistrationFailure("prompt", "scheduled prompt is empty")
    return prompt


def adopt_moved_state(production: Production, *, record: staff.StaffSnapshot | None = None) -> list[str]:
    """Copy missing scratchpad state."""
    done: list[str] = []
    try:
        record = staff.snapshot() if record is None else record
        identity = production.owner.id
        copied = showrunners.adopt_session_state(identity, record=record)
        if copied:
            done.append(f"copied {', '.join(copied)} to {showrunners.session_state_dir(identity)}")
    except (OSError, UnicodeError, RegistrationFailure, staff.StaffRefused, staff.StaffUnreadable) as error:
        done.append(f"state move skipped: {error}")
    return done


def status_line(lines: list[str]) -> re.Match[str] | None:
    return next((re.search(r"^> \*\*Status: PRODUCTION — (planned|running|wrapped)\.\*\*", line)
                 for line in lines if line.startswith("> **Status:")), None)


def register(production: Production) -> None:
    from scripts.production.development_roles import is_test_kind
    from scripts.production.production_admission import require_admission
    from scripts.usage import agents_log

    owner = production.owner
    test_role = is_test_kind(owner.kind)
    claude_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    codex_id = os.environ.get("CODEX_THREAD_ID", "")
    codex = bool(codex_id and (codex_id == owner.current_session or not claude_id))
    session_id = codex_id if codex else claude_id
    if not session_id:
        raise RegistrationFailure("register", "the native session ID is required")
    if codex and (staff.runtime_id() != session_id or owner.current_session != session_id):
        raise RegistrationFailure("register", "the Codex thread does not own this production")
    require_admission(production)
    try:
        agents_log.append(session_id, "showrunner", None, datetime.now(timezone.utc))
    except Exception as exc:
        # Recording must never interrupt registration.
        print("agents_log: " + " ".join(str(exc).splitlines()), file=sys.stderr)
    paths = resolve_production_paths(production.doc)
    if isinstance(paths, EnrolledPaths):
        for path in (paths.live_doc, paths.log):
            require_untracked_ignored(paths.main, path.relative_to(paths.main).as_posix())
    else:
        relative = production.doc.relative_to(production.checkout)
        dirty = command("register", ["git", "status", "--porcelain", "--", str(relative)], cwd=production.checkout)
        if dirty:
            raise RegistrationFailure("register", "the production doc has uncommitted edits; commit or discard them first")
    if codex:
        reach = staff.resolve_native_owner(staff.StaffSnapshot((owner,)), session_id)
        host = local_machine()
        if isinstance(reach, staff.LegacyOwner):
            owner = staff.publish_owner(owner, staff.native_id(session_id), "codex", host,
                                        started_at=datetime.now(timezone.utc))
        elif isinstance(reach, staff.StaffOwner):
            if reach.family != "codex" or staff.worktree_host(reach.host) != staff.worktree_host(host):
                raise RegistrationFailure("register", "the Codex owner is recorded for another family or host")
            staff.require_current_owner(reach)
        else:
            raise RegistrationFailure("register", reach.reason)
    for line in adopt_moved_state(production):
        report("state-dir", "ok", line)
    # The staff row owns the timer.
    updates = f"showrunner-{owner.id}"
    _ = notifier(["new", updates, "--to", f"session:{owner.id}", "--every", str(DEFAULT_MINUTES),
                  "--prompt", "scheduled", *(["--test-role", owner.kind] if test_role else [])])
    _ = notifier(["stop", updates])
    if isinstance(instance("stall-watch"), InstanceAbsent):
        run = f"{Path.home()}/.claude/scripts/lib/py {Path.home()}/.claude/scripts/production/stall_watch.py"
        _ = notifier(["new", "stall-watch", "--every", str(STALL_WATCH_INTERVAL_MINUTES), "--run", run])
    report("register", "ok", f"{updates} registered; automatic reports are off")


def production_time(production: Production, stamp: str) -> str:
    zone = production.zone
    if re.fullmatch(r"\d{1,2}:\d{2}", stamp):
        today = datetime.now(zone).date()
        hour, minute = (int(part) for part in stamp.split(":"))
        moment = datetime(today.year, today.month, today.day, hour, minute, tzinfo=zone)
    else:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        moment = moment.replace(tzinfo=zone) if moment.tzinfo is None else moment.astimezone(zone)
    return moment.strftime("%H:%M %Z")


def state_error(step: str, path: Path, key: str, expected: str) -> RegistrationFailure:
    return RegistrationFailure(step, f"{path}: {key} must be {expected}")


def judgment_state(path: Path | None, step: str) -> ShowrunnerState:
    if path is None:
        return ShowrunnerState((), (), KeepOutstanding())
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise state_error(step, path, "root", "an object")
    fields = cast(dict[str, object], value)
    for key in fields:
        if key not in {"units", "merges_held", "open_for_user", "report_to_user", "next"}:
            raise state_error(step, path, key, "a known key")
    raw_units = fields.get("units", [])
    if not isinstance(raw_units, list):
        raise state_error(step, path, "units", "a list")
    units: list[UnitJudgment] = []
    for index, raw in enumerate(cast(list[object], raw_units)):
        key = f"units[{index}]"
        if not isinstance(raw, dict):
            raise state_error(step, path, key, "an object")
        unit = cast(dict[str, object], raw)
        for field in unit:
            if field not in {"unit", "phase", "wait"}:
                raise state_error(step, path, f"{key}.{field}", "a known key")
        for field in ("unit", "phase", "wait"):
            if field in unit and not isinstance(unit[field], str):
                raise state_error(step, path, f"{key}.{field}", "text")
        units.append(UnitJudgment(cast(str, unit.get("unit", "")),
                                  cast(str, unit.get("phase", "not stated")),
                                  cast(str, unit.get("wait", "not stated"))))
    raw_held = fields.get("merges_held", [])
    if not isinstance(raw_held, list) or not all(isinstance(item, str) for item in cast(list[object], raw_held)):
        raise state_error(step, path, "merges_held", "a list of text")
    raw_next = fields.get("next", [])
    if not isinstance(raw_next, list) or not all(isinstance(item, str) and item.strip() and "\n" not in item
                                                 for item in cast(list[object], raw_next)):
        raise state_error(step, path, "next", "a list of one-line text")
    outstanding: KeepOutstanding | ReplaceOutstanding = KeepOutstanding()
    if "open_for_user" in fields:
        raw_open = fields["open_for_user"]
        if not isinstance(raw_open, list):
            raise state_error(step, path, "open_for_user", "a list")
        items: list[OpenForUserItem] = []
        for index, raw in enumerate(cast(list[object], raw_open)):
            key = f"open_for_user[{index}]"
            if isinstance(raw, str):
                if not raw.strip():
                    raise state_error(step, path, key, "nonempty text")
                items.append(OpenReminder(raw, ""))
                continue
            if not isinstance(raw, dict):
                raise state_error(step, path, key, "text or an object")
            item = cast(dict[str, object], raw)
            for field in item:
                if field not in {"text", "after", "question", "urgency", "due", "follows"}:
                    raise state_error(step, path, f"{key}.{field}", "a known key")
            rank = item_ranking(item, path, step, key)
            if not isinstance(item.get("text"), str) or not cast(str, item["text"]).strip():
                raise state_error(step, path, f"{key}.text", "nonempty text")
            after = item.get("after", "")
            if not isinstance(after, str):
                raise state_error(step, path, f"{key}.after", "YYYY-MM-DDTHH:MM")
            try:
                _ = question_path.read_legacy_later(after or None)
            except ValueError:
                raise state_error(step, path, f"{key}.after", "YYYY-MM-DDTHH:MM") from None
            if "question" in item:
                try:
                    question = _state_question_text(item["question"])
                except ValueError:
                    raise state_error(step, path, f"{key}.question", "nonempty text") from None
                items.append(QuestionForReview(cast(str, item["text"]), after, question, rank))
            else:
                items.append(OpenQuestionWithoutText(cast(str, item["text"]), after, rank))
        outstanding = ReplaceOutstanding(tuple(items))
    return ShowrunnerState(tuple(units), tuple(cast(list[str], raw_held)), outstanding,
                           report_items(fields, path, step), tuple(cast(list[str], raw_next)))


def item_ranking(item: dict[str, object], path: Path, step: str, key: str) -> Ranking:
    """An item's `urgency` (user, blocks, soon, normal or later), `due` (with soon) and `follows`
    (the text of the item it comes after); none of them is a normal item."""
    follows = item.get("follows", "")
    if not isinstance(follows, str) or "\n" in follows:
        raise state_error(step, path, f"{key}.follows", "one line of text")
    level, due = item.get("urgency", ""), item.get("due", "")
    if not isinstance(level, str) or not isinstance(due, str):
        raise state_error(step, path, f"{key}.urgency", "text")
    try:
        return Ranking(urgency.read(level, due), follows.strip())
    except urgency.UrgencyError:
        raise state_error(step, path, f"{key}.urgency", "user, blocks, soon with `due`, normal or later") from None


def report_items(fields: dict[str, object], path: Path, step: str) -> KeepReports | ReplaceReports:
    """`report_to_user`: what the user asked to be told about, each until an ISO time."""
    if "report_to_user" not in fields:
        return KeepReports()
    raw_reports = fields["report_to_user"]
    if not isinstance(raw_reports, list):
        raise state_error(step, path, "report_to_user", "a list")
    reports: list[ReportItem] = []
    for index, raw in enumerate(cast(list[object], raw_reports)):
        key = f"report_to_user[{index}]"
        if not isinstance(raw, dict):
            raise state_error(step, path, key, "an object")
        item = cast(dict[str, object], raw)
        for field in item:
            if field not in {"text", "until"}:
                raise state_error(step, path, f"{key}.{field}", "a known key")
        text, until = item.get("text"), item.get("until")
        if not isinstance(text, str) or not text.strip() or "\n" in text:
            raise state_error(step, path, f"{key}.text", "one nonempty line of text")
        if not isinstance(until, str):
            raise state_error(step, path, f"{key}.until", "an ISO time")
        try:
            _ = datetime.fromisoformat(until)
        except ValueError:
            raise state_error(step, path, f"{key}.until", "an ISO time") from None
        reports.append(ReportItem(text=text, until=until))
    return ReplaceReports(tuple(reports))


def outstanding_file(reference: str, *, identities: QuestionStaff | None = None) -> Path:
    root = state_root()
    identities = identities if identities is not None else QuestionStaff.read()
    member = question_owner(reference, identities.record)
    identity = member.id if member is not None and base_kind(member.kind) == "producer" else showrunner_id(reference, record=identities.record)
    return root / "outstanding" / f"{identity}.json"


def outstanding_path(production: QuestionScope) -> Path:
    return outstanding_path_for_owner(production.owner.id)


def outstanding_path_for_owner(owner: staff.StaffId) -> Path:
    return state_root() / "outstanding" / f"{owner}.json"


@dataclass(frozen=True)
class QuestionFolder:
    """The question folder and its fixed production owner."""

    path: Path
    owner: staff.StaffId


@dataclass(frozen=True)
class QuestionOwnerUnavailable:
    """The document has no local showrunner row to own its questions."""

    document: Path


def question_folder(document: Path | staff.StaffRow, identities: QuestionStaff | staff.StaffSnapshot, *,
                    lines: list[str] | None = None) -> QuestionFolder | QuestionOwnerUnavailable:
    """Select the production's question folder from its document and staff context."""
    if isinstance(document, staff.StaffRow):
        if base_kind(document.kind) != "producer":
            raise RegistrationFailure("questions", f"{document.id}: expected a producer")
        return QuestionFolder(record_store.default_question_folder(document.id), document.id)
    members = identities.record if isinstance(identities, QuestionStaff) else identities
    owner = members.by_doc(local_machine(), document)
    if owner is None or base_kind(owner.kind) != "showrunner":
        return QuestionOwnerUnavailable(document)
    assert isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
    folder = issues_folder(owner.doc.path, lines=lines)
    return QuestionFolder(folder if folder is not None else record_store.default_question_folder(owner.id), owner.id)


@dataclass(frozen=True)
class ParseQuestionFromFields:
    """Parse a Question that a writer constructed in memory."""


@dataclass(frozen=True)
class QuestionRecord:
    """A question issue with a fixed asker and its existing queue fields."""

    path: Path
    owner: staff.StaffId
    asker: staff.StaffId
    item: OutstandingItem
    status: str
    read_snapshot: Outstanding | ParseQuestionFromFields = field(
        default=ParseQuestionFromFields(), repr=False, compare=False)

    source_name: str = field(default="", compare=False)
    pending_id: str = ""
    delivery_id: str = field(default="", compare=False)
    reply_unavailable: str = field(default="", compare=False)
    supersedes: str = field(default="", compare=False)
    answer_words: str = field(default="", compare=False)
    check_owner: Callable[[list_records.ItemOwner], None] | None = field(default=None, compare=False)
    guard_action: QuestionAction | None = field(default=None, compare=False)
    # An answer that nate gave in a session closes the question with no saved words.
    closing_action: QuestionAction | None = field(default=None, compare=False)

    @property
    def assigned_id(self) -> QuestionId:
        """Read the registration number after allocation. A List question uses its item number by default."""
        return QuestionId(self.item.get("review_id", self.path.stem))

    def parsed_snapshot(self) -> Outstanding:
        """Reuse the parse from the record read."""
        if isinstance(self.read_snapshot, ParseQuestionFromFields):
            return parse_outstanding_entries([self.item], self.path)[0]
        return self.read_snapshot


def list_question_path(path: Path) -> bool:
    if path.parent.name == "unallocated-list":
        return re.fullmatch(r"Q[1-9][0-9]*[.]md", path.name) is not None
    return path.parent.name == "list" and re.fullmatch(r"L[1-9][0-9]*[.]md", path.name) is not None


def question_link(record: QuestionRecord) -> Path:
    identity = _numbered_question_id(record) or record.path.stem
    return state_root() / "list-question-links" / record.owner / identity


def list_question_paths(owner: staff.StaffId, sources: list[Path] | None = None) -> Iterator[Path]:
    if not owner:
        return
    folder = record_store.list_root() / "list-question-links" / owner
    for link in source_paths(folder, "*", sources=sources):
        identity = link.name.removeprefix(".wrap-")
        if QuestionId.parse(identity) is None:
            continue
        if sources is not None:
            sources.append(link)
        keeper, _, name = link.read_text(encoding="utf-8").strip().partition("/")
        if name == identity + ".md" and identity.startswith("Q"):
            pending = list_records.UnallocatedQuestions(staff.StaffId(keeper)).path("L" + identity[1:])
            if pending.is_file():
                yield pending
            continue
        if not re.fullmatch(r"L[1-9][0-9]*[.]md", name):
            raise OSError(f"Invalid List destination in {link}.")
        path = list_records.folder(staff.StaffId(keeper)) / name
        if path.is_file():
            yield path


def question_metadata(record: QuestionRecord) -> str:
    fields = dict(record.item)
    for name in ("question", "followup", "followups"):
        _ = fields.pop(name, None)
    # The proof store uses the same identity for the old note and the registration.
    _ = fields.pop("request_key", None)
    if "review_submission" in record.item:
        fields["review_submission"], _, _ = reply_proofs.extract_submission(record.item["review_submission"])
    return json.dumps([record.owner, record.status, fields], ensure_ascii=False)


class ListQuestionMetadata(NamedTuple):
    owner: staff.StaffId
    status: str
    fields: dict[str, object]


def read_question_metadata(identity: str, registration: str) -> ListQuestionMetadata:
    """Read the owner, status and fields from one registered List question."""
    problem = f"{identity}: invalid List question registration."
    try:
        data = cast(object, json.loads(registration))
        if isinstance(data, list):
            owner, status, fields = cast(list[object], data)
            if (isinstance(owner, str) and isinstance(status, str) and status in ("open", "closed")
                    and isinstance(fields, dict)):
                return ListQuestionMetadata(list_records.staff_id(owner, "question owner"), status,
                                            cast(dict[str, object], fields))
    except ValueError as error:
        raise list_records.ListError(problem) from error
    raise list_records.ListError(problem)


def _list_issue(path: Path, sources: list[Path] | None = None) -> Issue:
    row = list_records.load_question_item(path, sources)
    if not row.question_registration or not row.conversation:
        return Issue(path, {})
    owner, status, fields = read_question_metadata(row.id, row.question_registration)
    if "review_submission" in fields and path.stem.startswith("L"):
        _ = fields.setdefault("review_id", path.stem)
    conversation = row.conversation
    fields["question"] = conversation.messages[0].words
    if conversation.turn is list_exchange.ConversationTurn.CLOSED:
        status = "closed"
    replies = conversation.replies()
    asks = {message.id: message for message in conversation.messages
            if message.action is list_exchange.ConversationAction.ASK and message.sender is list_exchange.Nate.USER}
    pending = next((message for message in reversed(asks.values())
                    if message.recipient is not None and message.id not in replies and message.id not in conversation.cancelled), None)
    if pending is not None and isinstance(pending.time, datetime):
        if pending is not conversation.messages[0]:
            fields["waiting_why"] = pending.words
        fields["followup"] = {"text": pending.words, "sent": pending.time.isoformat(timespec="minutes"), "recipient": pending.recipient}
    else:
        _ = fields.pop("followup", None)
    pairs = [(ask, replies[key]) for key, ask in asks.items() if key in replies]
    exchanges = [{"followup": ask.words, "reply": reply.words,
                  **({"replied_at": reply.time.isoformat()} if isinstance(reply.time, datetime) else {}),
                  **({"review_unavailable": reply.review_unavailable} if reply.review_unavailable else {}),
                  **({"question_id": ask.source_slot} if ask.source_slot else {})}
                 for ask, reply in pairs]
    if exchanges:
        fields["followups"] = exchanges
        events = list(review_events.decode(str(fields.get("review_log", ""))))
        slots: dict[str, int] = {}
        for index, (ask, reply) in enumerate(pairs):
            if not isinstance(reply.time, datetime):
                continue
            author = reply.sender.name if isinstance(reply.sender, list_exchange.RecordedAnswerer) else reply.sender
            words = "Answer: " + reply.words
            position = next((i for i, entry in enumerate(events) if i not in slots.values()
                             and entry.time == reply.time and entry.who == author and entry.words == words
                             and (not ask.source_slot or not entry.feedback_request_id
                                  or entry.feedback_request_id.removeprefix("answer:") == ask.source_slot)), len(events))
            if position == len(events):
                events.append(review_events.ReviewLog(reply.time, author, words))
            slots[str(index)] = position
        fields["review_log"] = review_events.encode(tuple(events))
        fields["reply_log_positions"] = slots
        latest = next(reply for key, reply in reversed(replies.items()) if key in asks)
        if isinstance(latest.time, datetime):
            fields["answered_at"] = latest.time.isoformat()
    name = path.name
    if isinstance(row.native_question, list_records.NativeQuestionItem) and row.native_question.source_key.startswith("question/"):
        name = row.native_question.source_key.rsplit("/", 1)[-1]
    return Issue(path, {"record_type": ["question"], "source_name": [name], "status": [status],
                        "pending_id": [pending.id if pending else ""], "production_id": [owner],
                        "asked_by": [str(fields["asked_by"])], "registration": [json.dumps(fields)]})


def _allocate_question(record: QuestionRecord, members: staff.StaffSnapshot, form_key: str = "") -> QuestionRecord:
    if record_store.list_keeper(conf.read_or_repository("console"), members) is None:
        store = list_records.UnallocatedQuestions(record.owner)
        return replace(record, path=store.path("L" + record.assigned_id[1:]))
    allocate = cast(Callable[[staff.StaffId, staff.StaffSnapshot, str], Path], _list_module().allocate_question)
    return replace(record, path=allocate(record.asker, members, form_key))


def question_form_key(record: QuestionRecord) -> str:
    """Use the same exchange key for reservation and publication."""
    details = new_item_dialog.read_submission(record.item.get("review_submission"))
    return f"submission/question/{details.request_id}"


def _reserve_list_question(record: QuestionRecord, members: staff.StaffSnapshot) -> QuestionRecord:
    """Use the reserved item number for the registration and all reply proofs."""
    form_key = question_form_key(record) if "review_submission" in record.item else ""
    filed = _allocate_question(record, members, form_key)
    return replace(filed, item={**record.item, "review_id": QuestionId(filed.path.stem)})


def _create_question(record: QuestionRecord, members: staff.StaffSnapshot) -> None:
    create = cast(Callable[[QuestionRecord, staff.StaffSnapshot], None],
                  import_module("scripts.review_links.answer_sources").create_question)
    create(record, members)


def staff_question_source_key(record: QuestionRecord) -> str:
    """Identify the native question in the List."""
    return f"question/{record.owner}/{record.source_name or record.path.name}"


def question_records(production: QuestionScope, identities: QuestionStaff, *, strict: bool = False) -> list[QuestionRecord]:
    return question_records_for_document(question_source(production), identities, strict=strict)


def question_records_for_document(doc: Path | staff.StaffRow, identities: QuestionStaff, *, include_unrouted: bool = False,
                                  lines: list[str] | None = None,
                                  sources: list[Path] | None = None, statuses: tuple[str, ...] = (),
                                  owner_ids: set[staff.StaffId] | None = None, strict: bool = False) -> list[QuestionRecord]:
    """Read canonical question records without requiring unrelated checkpoint fields."""
    try:
        folder = question_folder(doc, identities, lines=lines)
    except (OSError, UnicodeError):
        if strict or sources is not None:
            raise
        assert isinstance(doc, Path)
        row = identities.record.by_doc(local_machine(), doc)
        folder = (QuestionFolder(record_store.default_question_folder(row.id), row.id)
                  if row is not None and base_kind(row.kind) == "showrunner" else QuestionOwnerUnavailable(doc))
    if isinstance(folder, QuestionOwnerUnavailable):
        try:
            source = issues_folder(folder.document, lines=lines) if include_unrouted else None
        except OSError:
            source = None
        if source is None:
            return []
    else:
        source = folder.path
    owner = folder.owner if isinstance(folder, QuestionFolder) else staff.StaffId("")
    require_complete = strict or sources is not None
    roots = record_store.known_folders(record_store.RecordKind.QUESTION, owner, (source,),
                                       document=doc if isinstance(doc, Path) else None, strict=require_complete)
    paths = record_store.stored_paths(roots, sources=sources, strict=require_complete)
    if sources is not None:
        # Use the Question filename in the shared current folder. The proposal reader reads its other headers.
        shared = source.resolve() if isinstance(doc, Path) and owner and source != record_store.default_question_folder(owner) else None
        paths = (path for path in paths if path.parent != shared or path.name.startswith("question-"))
    return selected_question_records(sorted({*paths, *list_question_paths(owner, sources)}), statuses, owner_ids, sources, owner, strict=strict)


def review_question_path(folder: QuestionFolder, request_id: str) -> Path:
    digest = hashlib.sha256(request_id.encode()).hexdigest()
    return folder.path / f"question-{folder.owner}-review-{digest}.md"


def find_review_question_in_folder(folder: QuestionFolder,
                                   lookup: new_item_dialog.ReviewSubmissionLookup,
                                   *, other_folders: Iterable[Path] = (),
                                   document: Path | None = None) -> QuestionRecord | None:
    paths = _known_question_paths(folder.owner, folder.path, *other_folders, document=document,
                                  strict=True, require_document=False)
    for path in paths:
        fields = _question_fields(path, folder.owner)
        if fields is None:
            continue
        registration = fields.value("registration")
        if isinstance(lookup, new_item_dialog.ByRequestId) and lookup.value not in registration:
            continue
        if isinstance(lookup, new_item_dialog.ByItemId) and _stored_question_id(fields) != lookup.value:
            continue
        for record in _question_records([fields], legacy_owner=folder.owner):
            if "review_submission" in record.item and (isinstance(lookup, new_item_dialog.ByItemId)
                    or new_item_dialog.read_submission(record.item["review_submission"]).request_id == lookup.value):
                return record
    return None


# TEMPORARY: removed in List 2973 phase 4
def read_question_record(path: Path, owner: str = "", *, index_only: bool = False) -> QuestionRecord:
    """Read one question at its native path."""
    fields = (_list_issue(path).fields if list_question_path(path) else record_store.read_question_index_header(path, None)
              if index_only else record_store.read_header(path, strict=True))
    records = _question_records([Issue(path, fields)], legacy_owner=owner)
    if len(records) != 1:
        raise OSError(f"Cannot read a saved question at {path}.")
    return records[0]


# TEMPORARY: removed in List 2973 phase 4
def read_review_question(path: Path, owner: str = "") -> QuestionRecord:
    """Read one sent question at its native path."""
    # TEMPORARY: removed in List 2973 phase 4
    record = read_question_record(path, owner)
    if "review_submission" not in record.item:
        raise OSError(f"Cannot read a saved question at {path}.")
    return record


# TEMPORARY: removed in List 2973 phase 4
def selected_question_records(paths: list[Path], statuses: tuple[str, ...], owner_ids: set[staff.StaffId] | None,
                              sources: list[Path] | None = None, owner: str = "", *, strict: bool = True,
                              allowed_owners: tuple[staff.StaffId, ...] = (), shown_id: str = "",
                              index_only: bool = False) -> list[QuestionRecord]:
    """Select by status and owner before decoding the question registration."""
    def wanted(issue: Issue) -> bool:
        nonlocal moved
        production = record_store.record_owner(record_store.RecordKind.QUESTION, issue, owner)
        if issue.value("record_type") != "question":
            return False
        if allowed_owners and production not in allowed_owners or owner and production != owner:
            return False
        if owner_ids is not None:
            owner_ids.add(production)
        status = issue.value("status")
        if statuses and status == "open" and not list_question_path(issue.path):
            moved = list_settings.is_moved(list_settings.Family.QUESTIONS, sources=sources) if moved is None else moved
            status = "closed" if moved else status
        if statuses and status in ("open", "closed") and status not in statuses:
            return False
        if not shown_id:
            return True
        try:
            fields = cast(object, json.loads(issue.value("registration")))
        except (ValueError, RecursionError):
            return False
        identity = cast(dict[str, object], fields).get("review_id", issue.path.stem) if isinstance(fields, dict) else ""
        return isinstance(identity, str) and identity.casefold() == shown_id

    moved: bool | None = None
    issues: list[Issue] = []
    keys = frozenset(("record_type", "status", "production_id"))
    if shown_id:
        keys = keys | {"registration"}
    for path in paths:
        if list_question_path(path):
            issue = _list_issue(path, sources)
            if wanted(issue):
                issues.append(issue)
            continue
        if index_only:
            fields = record_store.read_question_index_header(path, sources, keys=keys, select=wanted)
        elif strict:
            fields = record_store.read_header(path, sources=sources, strict=True)
            if not wanted(Issue(path, fields)):
                continue
        else:
            fields = record_store.read_header(path, sources=sources, keys=keys, select=wanted)
        if fields:
            issues.append(Issue(path, fields))
    return _question_records(issues, legacy_owner=owner, sources=sources)


def question_records_for_owner(owner: staff.StaffId, *, statuses: tuple[str, ...] = (),
                               owner_ids: set[staff.StaffId] | None = None, strict: bool = False,
                               document: Path | None = None) -> list[QuestionRecord]:
    paths = sorted(_known_question_paths(owner, document=document, strict=strict))
    return selected_question_records(paths, statuses, owner_ids, owner=owner, strict=strict)


def unowned_question_records(identities: QuestionStaff, *, statuses: tuple[str, ...] = (),
                             owner_ids: set[staff.StaffId] | None = None) -> list[QuestionRecord]:
    """Read state questions outside the stores of showrunners."""
    records: list[QuestionRecord] = []
    for owner, row in record_store.store_owners(record_store.RecordKind.QUESTION, identities.record).items():
        if row is None or base_kind(row.kind) != "showrunner":
            records.extend(question_records_for_owner(owner, statuses=statuses, owner_ids=owner_ids))
    return records


def _question_records(issues: list[Issue], *, legacy_owner: str = "",
                      sources: list[Path] | None = None) -> list[QuestionRecord]:
    """Read canonical question fields. After the move of the questions, each old file is a closed record."""
    records: list[QuestionRecord] = []
    moved: bool | None = None
    for issue in issues:
        if issue.value("record_type") != "question":
            continue
        path = issue.path
        try:
            raw = cast(object, json.loads(issue.value("registration")))
        except (ValueError, RecursionError) as error:
            raise RegistrationFailure("questions", f"{path}: invalid question registration: {error}") from error
        if not isinstance(raw, dict):
            raise RegistrationFailure("questions", f"{path}: invalid question registration")
        fields = cast(dict[str, object], raw)
        try:
            parsed, = parse_outstanding_entries([fields], path)
        except (InputError, ValueError) as error:
            raise RegistrationFailure("questions", f"{path}: invalid question registration: {error}") from error
        item = cast(OutstandingItem, cast(object, fields))
        if item.get("studio_filing_error") == "The List file is locked by another writer.":
            # The old reason did not identify the lock.
            item["studio_filing_error"] = StudioFilingReason.LOCK_BUSY
        asker = item.get("asked_by", "")
        if not asker or asker != issue.value("asked_by"):
            raise RegistrationFailure("questions", f"{path}: invalid question asker")
        status = issue.value("status")
        if status not in {"open", "closed"}:
            raise RegistrationFailure("questions", f"{path}: question status must be open or closed")
        if status == "open" and not list_question_path(path):
            moved = list_settings.is_moved(list_settings.Family.QUESTIONS, sources=sources) if moved is None else moved
            status = "closed" if moved else status
        closed_by = issue.value("closed_by") or fields.get("closed_by", "")
        if not isinstance(closed_by, str) or "\n" in closed_by or "\r" in closed_by:
            raise RegistrationFailure("questions", f"{path}: invalid question closer")
        if closed_by:
            item["closed_by"] = closed_by
        owner = record_store.record_owner(record_store.RecordKind.QUESTION, issue, legacy_owner)
        records.append(QuestionRecord(path, owner, staff.StaffId(asker), item, status, parsed,
                                      source_name=issue.value("source_name") if list_question_path(path) else "",
                                      pending_id=issue.value("pending_id") if list_question_path(path) else ""))
    return records


def pending_review_reply(record: QuestionRecord) -> bool:
    """Return whether a sent Question still accepts a scoped reply."""
    return record.status == "open" and "review_submission" in record.item and "followup" in record.item


@contextmanager
def wrap_question_locks(*owners: staff.StaffId, existing_only: bool = False, wait: bool = True) -> Generator[None]:
    """Lock Question stores in staff ID order."""
    with ExitStack() as locks:
        for owner in sorted(set(owners)):
            path = outstanding_path_for_owner(owner)
            _ = locks.enter_context(outstanding_lock(path, existing_only=existing_only) if wait else
                                    outstanding_lock(path, existing_only=existing_only, wait=False))
            _ = locks.enter_context(_question_number_lock(owner, existing_only=existing_only, wait=wait))
        yield


def close_questions(document: Path, identities: QuestionStaff) -> None:
    """Close the production's questions and retain their records for history."""
    owner = identities.owner(document).id
    with outstanding_lock(outstanding_file(owner, identities=identities)), _question_number_lock(owner):
        closing = [replace(record, status="closed") for record in question_records_for_document(document, identities, strict=True)
                   if record.status == "open" and not pending_review_reply(record)]
        texts = [_question_text(record) for record in closing]
        with _committed_question_writes() as closed, _question_sequence() as numbers, ExitStack() as rollback:
            for record, text in zip(closing, texts, strict=True):
                _ = rollback.enter_context(record_store.keep_file_on_error(record.path))
                # TEMPORARY: removed in List 2973 phase 2
                _write_question_text(record, text, numbers, closed=closed)


def _question_fields(path: Path, owner: staff.StaffId) -> Issue | None:
    issue = _list_issue(path) if list_question_path(path) else Issue(path, record_store.read_header(path, strict=True))
    if issue.value("record_type") == "question" and record_store.record_owner(record_store.RecordKind.QUESTION, issue, owner) == owner:
        return issue
    return None


def _stored_question_id(issue: Issue) -> str:
    registration = issue.value("registration")
    try:
        item = cast(object, json.loads(registration))
    except ValueError:
        # Reserve a legible ID even if a different field is damaged.
        match = re.search(r'(?:^|[,{])\s*"review_id"\s*:\s*"(' + QuestionId.pattern + r')"', registration)
        return match[1] if match else ""
    if isinstance(item, dict):
        identity = cast(dict[object, object], item).get("review_id")
        if number := QuestionId.parse(identity):
            return number
    return ""


def _question_ids(owner: staff.StaffId, paths: Iterable[Path]) -> Iterator[tuple[Issue, str]]:
    for path in paths:
        if (fields := _question_fields(path, owner)) is not None and (identity := _stored_question_id(fields)):
            yield fields, identity


def _known_question_paths(owner: staff.StaffId, *folders: Path, document: Path | None = None,
                          strict: bool = False, require_document: bool = True) -> Iterator[Path]:
    roots = record_store.known_folders(record_store.RecordKind.QUESTION, owner, folders, document=document,
                                       strict=strict, require_document=require_document)
    yield from record_store.stored_paths(roots, strict=strict)
    yield from list_question_paths(owner)


def _question_number_lock(owner: staff.StaffId, *, existing_only: bool = False, wait: bool = True) -> AbstractContextManager[None]:
    if list_settings.is_moved(list_settings.Family.QUESTIONS):
        return nullcontext()
    path = state_root() / "review-folders" / owner / "question-numbers"
    return outstanding_lock(path, existing_only=existing_only) if wait else outstanding_lock(path, existing_only=existing_only, wait=False)


class UnreadableQuestionNumber(OSError):
    """An unreadable record prevents a safe Question ID allocation."""


def question_number_at(path: Path) -> str:
    """Read the ID of a Question from its header."""
    if list_question_path(path):
        return _stored_question_id(_list_issue(path))
    try:
        fields = record_store.number_fields(path, frozenset(("record_type", "registration")))
        return _stored_question_id(fields) if fields.value("record_type") == "question" else ""
    except (OSError, RecursionError) as error:
        raise UnreadableQuestionNumber(str(error)) from error


def question_numbers(*, existing_only: bool = False, wait: bool = True) -> AbstractContextManager[record_store.LockedRecordNumbers]:
    kind = record_store.RecordKind.QUESTION
    if wait:
        return record_store.record_numbers(kind, question_number_at, existing_only=existing_only)
    return record_store.record_numbers(kind, question_number_at, existing_only=existing_only, wait=False)


# TEMPORARY: removed in List 2973 phase 2
def _publish_question(record: QuestionRecord, *, record_history: Callable[[], None] | None = None,
                      allow_unnumbered_reply: bool = False, wait: bool = True) -> QuestionId | None:
    """Save the record and assign an ID if this is its first numbered write."""
    if list_settings.is_moved(list_settings.Family.QUESTIONS):
        write_question_record(record, before_write=record_history)
        return _numbered_question_id(record)
    sequence = question_numbers() if wait else question_numbers(wait=False)
    with _committed_question_writes() as closed, sequence as numbers:
        identity = _numbered_question_id(record)
        if not identity:
            try:
                identity = QuestionId(numbers.next_id(record.path.parent))
            except OSError as error:
                refusal = "permission_refusals" in record.item
                if not refusal and not (allow_unnumbered_reply and isinstance(error, UnreadableQuestionNumber)):
                    raise
                if refusal:
                    print(f"refused-actions: cannot assign a question number: {error}", file=sys.stderr)
        saved = replace(record, item={**record.item, "review_id": identity}) if identity else record
        text = _question_text(saved)
        if record_history is not None:
            record_history()
        # TEMPORARY: removed in List 2973 phase 2
        _write_question_text(saved, text, numbers, closed=closed)
        if identity:
            record.item["review_id"] = identity
        return identity


def _numbered_question_id(record: QuestionRecord) -> QuestionId | None:
    return QuestionId.parse(record.item.get("review_id"))


def _current_legacy_question(record: QuestionRecord) -> QuestionRecord:
    """Check that an unnumbered selection still refers to the same Question."""
    fields = _question_fields(record.path, record.owner)
    if fields is None:
        raise RegistrationFailure("questions", f"{record.path}: the selected Question changed")
    current, = _question_records([fields], legacy_owner=record.owner)
    previous = current.item.copy()
    _ = previous.pop("review_id", None)
    expected = record.item.copy()
    _ = expected.pop("review_id", None)
    if replace(current, item=previous) != replace(record, item=expected):
        raise RegistrationFailure("questions", f"{record.path}: the selected Question changed")
    return current


def _question_sequence(*, wait: bool = True) -> AbstractContextManager[record_store.LockedRecordNumbers | None]:
    """Only the source route needs the Q sequence."""
    if list_settings.is_moved(list_settings.Family.QUESTIONS):
        return nullcontext()
    return question_numbers() if wait else question_numbers(wait=False)


def _publish_question_proof(filed: QuestionRecord, identity: reply_proofs.NoteIdentity,
                            proof: reply_proofs.NoteProof, *, moved: bool) -> AbstractContextManager[None]:
    if moved:
        return reply_proofs.publishing(identity, proof, published=filed.path.is_file)
    return reply_proofs.publishing(identity, proof)


def _file_question(record: QuestionRecord,
                   before_write: Callable[[str, Path], None] = lambda _id, _path: None, *,
                   reply_proof: reply_tokens.ReplyProof = reply_tokens.MISSING_REPLY_PROOF
                   ) -> QuestionRecord:
    if "review_submission" in record.item and "followup" in record.item:
        pending = record.item["followup"]
        _ = pending.setdefault("recipient", record.owner)
        since, sent = (datetime.fromisoformat(value) for value in (record.item["since"], pending["sent"]))
        record.item["since"] = since.replace(tzinfo=since.tzinfo or user_zone()).astimezone(timezone.utc).isoformat(timespec="minutes")
        pending["sent"] = sent.replace(tzinfo=sent.tzinfo or user_zone()).astimezone(timezone.utc).isoformat(timespec="minutes")
    with _question_number_lock(record.owner), _question_sequence() as numbers:
        folder = record.path.parent
        members = staff.snapshot()
        if numbers is None:
            filed = _reserve_list_question(record, members)
            identity = filed.assigned_id
        else:
            identity = numbers.next_id(folder)
            filed = _allocate_question(replace(record, item={**record.item, "review_id": identity}), members)
        _ = _question_text(filed, new_record=True)
        try:
            with ExitStack() as publication:
                if numbers is None:
                    before_write(identity, filed.path)
                else:
                    _ = publication.enter_context(numbers.write(
                        filed.path, identity, record.owner, folder=folder, new_record=True,
                        before_write=lambda path=filed.path: before_write(identity, path)))
                details = new_item_dialog.read_submission(filed.item.get("review_submission"))
                with _publish_question_proof(filed, details.proof_identity(identity), reply_proofs.NoteProof(reply=reply_proof),
                                             moved=numbers is None):
                    _create_question(filed, members)
        except record_store.ReusedReviewRecord:
            filed = find_review_question_in_folder(QuestionFolder(folder, record.owner),
                                                  new_item_dialog.ByRequestId(new_item_dialog.read_submission(
                                                      record.item.get("review_submission")).request_id))
            if filed is None:
                raise OSError("Cannot find the saved question.") from None
            before_write(filed.assigned_id, filed.path)
        return filed


# TEMPORARY: removed in List 2973 phase 2
def write_question_record(record: QuestionRecord, *, assign_id: bool = False,
                          before_write: Callable[[], None] | None = None) -> None:
    if assign_id and not _numbered_question_id(record):
        with _question_number_lock(record.owner):
            # TEMPORARY: removed in List 2973 phase 2
            _ = _publish_question(record, record_history=before_write)
        return
    text = _question_text(record)
    if before_write is not None:
        before_write()
    # TEMPORARY: removed in List 2973 phase 2
    _write_question_text(record, text)


def refusal_review_owner(asker: staff.StaffRow, members: staff.StaffSnapshot) -> staff.StaffRow:
    row = asker
    while base_kind(row.kind) != "showrunner" and (parent := members.parent_of(row)) is not None:
        row = parent
    if base_kind(row.kind) == "showrunner" and row.id not in members.pending_retire:
        return row
    settings = conf.read_or_repository("console", missing_keys_from_repository=True)
    identity = staff.StaffId(settings.values("owner.default").get("owner.default", ""))
    owner = members.by_id(identity)
    if owner is None or base_kind(owner.kind) != "showrunner" or owner.id in members.pending_retire:
        raise ValueError("The configured default Review owner is unavailable.")
    return owner


@dataclass(frozen=True)
class RefusalAnswer:
    label: str
    effect: str


class RefusalCardFields(TypedDict):
    context: str
    reason: str
    tool: str
    command: str
    omitted: int
    answers: list[list[str]]


@dataclass(frozen=True)
class RefusalCard:
    context: str
    reason: str
    tool: str
    command: str
    omitted: int
    answers: tuple[RefusalAnswer, ...]

    def fields(self) -> RefusalCardFields:
        return RefusalCardFields(context=self.context, reason=self.reason, tool=self.tool, command=self.command,
                                 omitted=self.omitted, answers=[[answer.label, answer.effect] for answer in self.answers])


def _read_refusal_card(value: object) -> RefusalCard | None:
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    context, reason, tool, command = (fields.get(key) for key in ("context", "reason", "tool", "command"))
    if not all(isinstance(field, str) for field in (context, reason, tool, command)):
        return None
    omitted, choices = fields.get("omitted"), fields.get("answers")
    if type(omitted) is not int or omitted < 0 or not isinstance(choices, list):
        return None
    answers: list[RefusalAnswer] = []
    for choice in cast(list[object], choices):
        if not isinstance(choice, list):
            return None
        values = cast(list[object], choice)
        if len(values) != 2:
            return None
        label, effect = values
        if not isinstance(label, str) or not isinstance(effect, str) or not label.strip() or not effect.strip():
            return None
        answers.append(RefusalAnswer(label, effect))
    if len(answers) < 2:
        return None
    return RefusalCard(cast(str, context), cast(str, reason), cast(str, tool), cast(str, command),
                       omitted, tuple(answers))


def refusal_card(item: OutstandingItem) -> RefusalCard | None:
    return _read_refusal_card(item.get("refusal_card"))


def check_refusal_question(question: str) -> str:
    title = question.strip()
    if not title.endswith("?") or title.count("?") != 1 or title == "?" or record_store.has_line_break(question):
        raise ValueError("Give --question as one question on one line with a question mark at the end.")
    return title


@dataclass(frozen=True)
class RefusalQuestion:
    identity: str
    action: str
    command: str
    reason: str
    why: str
    answers: tuple[RefusalAnswer, ...]
    question: str
    tool: str = ""
    omitted: int = 0


class RefusalQuestionAlreadyFiled(ValueError):
    """The saved question prevents a new filing."""


def file_refusal_question(asker: staff.StaffRow, now: datetime, draft: RefusalQuestion, *,
                          refuse_open: bool = False) -> QuestionRecord:
    """Save a refusal card and file its Studio item."""
    with staff.slot_operation(asker.id, asker.name):
        members = staff.snapshot()
        current = members.by_id(asker.id)
        if current is None:
            raise ValueError(f"The staff row for {asker.name} is unavailable.")
        record, filename = _saved_refusal_question(current.id, draft.identity)
        if record is not None:
            if (refuse_open and not record.item.get("studio_filing_error")
                    and not _refusal_needs_filing(record)):
                identity = _numbered_question_id(record) or record.path.stem
                raise RefusalQuestionAlreadyFiled(
                    f"Question {identity} is open for this refusal. Withdraw it, then file again.")
        else:
            owner = refusal_review_owner(current, members)
            path = record_store.default_question_folder(owner.id) / filename
            record = _save_refusal_question(path, owner.id, current, now, draft)
    file_open_refusal_in_studio(record, members)
    return record


def _matching_question_paths(folders: tuple[Path, ...], accepts: Callable[[str], bool]) -> Iterator[Path]:
    """Select question names before checking if their files are readable."""
    def matches(name: str) -> bool:
        return name.endswith(".md") and accepts(name)

    for folder in folders:
        try:
            yield from (path for path in folder.iterdir() if matches(path.name))
        except FileNotFoundError:
            continue

    def check_archive(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    for archive in record_store.archive_folders(folders):
        for folder, _, filenames in archive.walk(on_error=check_archive):
            yield from (folder / filename for filename in filenames if matches(filename))


def _refusal_paths_by_owner(asker: staff.StaffId) -> Iterator[tuple[staff.StaffId, tuple[Path, ...]]]:
    prefix = f"question-{asker}-refusal-"
    folders = record_store.owner_state_paths(state_root(), "questions", "archive", strict=True)

    def prefix_match(name: str) -> bool:
        return name.startswith(prefix)

    # List 2973 phase 5 removes the old refusal folders.
    links = state_root() / "list-question-links"
    owners = dict.fromkeys(staff.StaffId(folder.parent.name) for folder in folders)
    if links.is_dir():
        owners.update(dict.fromkeys(staff.StaffId(folder.name) for folder in links.iterdir() if folder.is_dir()))
    for owner in owners:
        paths = tuple(list_question_paths(owner)) + tuple(dict.fromkeys(_matching_question_paths((record_store.default_question_folder(owner),), prefix_match)))
        if paths:
            yield owner, paths


def _read_refusal_question(path: Path, owner: staff.StaffId) -> QuestionRecord:
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError(f"{path}: expected a question file")
    # TEMPORARY: removed in List 2973 phase 4
    return read_question_record(path, owner)


def _covers_refusal(record: QuestionRecord, asker: staff.StaffId, identity: str | None) -> bool:
    ids = record.item.get("permission_refusals")
    return (record.asker == asker and ids is not None
            and (identity is None or identity in ids or identity.removeprefix(f"{asker}/") in ids))


def _refusal_file_stem(asker: staff.StaffId, identity: str) -> str:
    """Give each refusal a stable file stem."""
    digest = hashlib.sha256(identity.removeprefix(f"{asker}/").encode()).hexdigest()
    # The digit at offset 12 separates these names from the old UUID4 names.
    return f"question-{asker}-refusal-{digest[:12]}8{digest[12:31]}"


class UnreadableRefusalQuestion(OSError):
    """An unreadable question stops refusal filing."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path: Path = path


def _saved_refusal_question(asker: staff.StaffId, identity: str) -> tuple[QuestionRecord | None, str]:
    stem = _refusal_file_stem(asker, identity)
    names = re.compile(rf"{re.escape(stem)}([a-f0-9]{{32}})?\.md")
    next_number = 0
    closed = ""
    unreadable_candidate: Path | None = None
    for owner, paths in _refusal_paths_by_owner(asker):
        for path in paths:
            match = names.fullmatch(path.name)
            try:
                record = _read_refusal_question(path, owner)
            except (OSError, ValueError, RegistrationFailure) as error:
                print(f"refused-actions: cannot read a refusal question at {path}: {error}", file=sys.stderr)
                if match:
                    raise UnreadableRefusalQuestion(path, "The saved question for this refusal could not be read.") from None
                if is_refusal_question_file(path.name):
                    # A legacy 64-digit hash can also have an 8 at offset 12.
                    suffix = path.stem.rsplit("-refusal-", 1)[-1]
                    if re.fullmatch(r"[a-f0-9]{12}8[a-f0-9]{19}", suffix) is None:
                        unreadable_candidate = unreadable_candidate or path
                continue
            covers = _covers_refusal(record, asker, identity)
            if covers:
                if record.status == "open":
                    return record, path.name
                closed = closed or _closed_refusal_filing_error(record, identity)
            if match is None:
                continue
            if not covers:
                raise OSError("The saved question has a different refusal ID.")
            next_number = max(next_number, int(match[1] or "0", 16) + 1)
    if closed:
        raise RefusalQuestionAlreadyFiled(closed)
    if unreadable_candidate is not None:
        raise UnreadableRefusalQuestion(unreadable_candidate,
                                        "An older question could not be read. It may already cover this refusal.")
    # Use the 64-digit name format for cards filed after a withdrawal.
    suffix = f"{next_number:032x}" if next_number else ""
    return None, f"{stem}{suffix}.md"


def _closed_refusal_filing_error(record: QuestionRecord, identity: str) -> str:
    item = record.item
    number = _numbered_question_id(record) or record.path.stem
    events = review_events.decode(item.get("review_log", ""))
    episode = item.get("permission_refusal_reopened_by", "")
    answered = any(event.who == "nate" and event.feedback_request_id == episode
                   and event.words.startswith(("answer: ", "feedback sent: ")) for event in events)
    if answered or "answered_at" in item:
        return f"Question {number} for this refusal has an answer. Act on it, then run resumed {identity}."
    if closed_by_nate(item):
        # A close by nate ends the card for this refusal.
        return f"nate closed question {number} for this refusal. File no new question for it."
    if "list_withdrawal" in item or "permission_refusal_withdrawn" in item:
        return ""
    # A legacy withdrawal named its closer. Bulk closure omitted the closer.
    if "closed_by" in item and not (events and events[-1].words == "work resumed"):
        return ""
    return f"Question {number} for this refusal is closed. Run resumed {identity}."


def staff_question_exchange_id(item: OutstandingItem) -> str:
    """Identify the current opening of the source question."""
    return staff_question_episode_id(item.get("permission_refusal_reopened_by", ""))


def staff_question_episode_id(identity: str) -> str:
    """Identify the opening for a saved refusal ID."""
    return "refusal:" + hashlib.sha256(identity.encode()).hexdigest() if identity else "initial"


@contextmanager
def save_studio_refusal_end(record: QuestionRecord, moment: datetime, source: str) -> Generator[None]:
    """Save the exact source close with its Studio edit under the owner's lock."""
    current = current_open_question(record, "withdraw")
    if ("permission_refusals" not in current.item
            or staff_question_exchange_id(current.item) != staff_question_exchange_id(record.item)):
        raise RegistrationFailure("withdraw", "The refusal question changed. Open the item again.")
    item = current.item.copy()
    events = review_events.decode(item.get("review_log", ""))
    event = review_events.ReviewLog(moment, "nate", "Closed in Studio.")
    item["review_log"] = review_events.encode(review_events.append(events, event))
    item["closed_by"] = source
    closed = replace(current, item=item, status="closed")
    with _committed_question_writes() as commits, record_store.keep_file_on_error(current.path):
        # TEMPORARY: removed in List 2973 phase 2
        _write_question_text(closed, _question_text(closed), closed=commits)
        yield


def file_studio_refusal_end(record: QuestionRecord, members: staff.StaffSnapshot) -> None:
    """File the saved close after the Studio edit releases the List lock."""
    _file_list_exchange(record, members)


class StudioFilingReason(StrEnum):
    NONE = ""
    READ_LIST = "The List file could not be read."
    LIST_LOCKED = "Another process has locked the List file."
    LOCK_BUSY = "Another process holds a lock."
    SAVE_ITEM = "The List item could not be saved."


def studio_filing_reason(error: Exception, *, reading: bool = False) -> StudioFilingReason:
    """Get a plain reason from the type and cause of the failure."""
    list_module = import_module("scripts.production.the_list")
    read_errors = (list_records.IncompleteListScan,
                   cast(type[OSError], list_module.SavedReadFailed))
    reason = StudioFilingReason.NONE
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, record_store.ListWriteLockBusy):
            return StudioFilingReason.LIST_LOCKED
        if isinstance(cause, BlockingIOError):
            reason = StudioFilingReason.LOCK_BUSY
        reading |= isinstance(cause, read_errors)
        cause = cause.__cause__
    if reason:
        return reason
    return StudioFilingReason.READ_LIST if reading else StudioFilingReason.SAVE_ITEM


def _list_module() -> ModuleType:
    # the_list imports this module, so it loads here when it is needed.
    return import_module("scripts.production.the_list")


def _refusal_needs_filing(record: QuestionRecord) -> bool:
    needs_filing = cast(Callable[[QuestionRecord], bool], _list_module().refusal_needs_filing)
    return needs_filing(record)


def closed_by_nate(item: OutstandingItem) -> bool:
    return item.get("closed_by") in (list_records.PAGE_SOURCE, "nate")


def file_open_refusal_in_studio(record: QuestionRecord, members: staff.StaffSnapshot) -> None:
    """File an open refusal or finish a saved close in Studio."""
    if "permission_refusals" not in record.item:
        return
    if record.status == "closed":
        if closed_by_nate(record.item):
            if _refusal_needs_filing(record):
                _file_list_exchange(record, members, required=True)
        else:
            _finish_refusal_studio_close(record, required=True, members=members)
        return
    reading = True
    try:
        if _refusal_needs_filing(record):
            # Check the pending exchange before filing can change the List.
            read_pending = cast(Callable[[str], object], _list_module().pending_exchanges)
            _ = read_pending(staff_question_source_key(record))
            reading = False
            _file_list_exchange(record, members, required=True)
    except (OSError, ValueError, RegistrationFailure) as error:
        _save_refusal_studio_error(record, studio_filing_reason(error, reading=reading))
        raise
    if "studio_filing_error" in record.item:
        _save_refusal_studio_error(record, StudioFilingReason.NONE)


def _save_refusal_studio_error(record: QuestionRecord, reason: StudioFilingReason) -> None:
    """Save the filing error without changing the question or its status.

    Wait for the question lock: a short write by another process must not drop the fault or keep a cleared one.
    """
    try:
        with wrap_question_locks(record.owner):
            current = _read_refusal_question(record.path, record.owner)
            if (current.status != "open" or current.owner != record.owner or current.asker != record.asker
                    or current.item.get("permission_refusals") != record.item.get("permission_refusals")):
                return
            if current.item.get("studio_filing_error", "") != reason:
                item = current.item.copy()
                if reason:
                    item["studio_filing_error"] = reason
                else:
                    _ = item.pop("studio_filing_error", None)
                _ = _write_registration(current, item)
            if reason:
                record.item["studio_filing_error"] = reason
            else:
                _ = record.item.pop("studio_filing_error", None)
    except (OSError, ValueError, RegistrationFailure) as error:
        print(f"refused-actions: cannot save the Studio filing error for {record.path}: {error}", file=sys.stderr)


def refusal_command_cut_note(omitted: int) -> str:
    if omitted <= 0:
        return ""
    return f"The command is cut. {omitted} more {'character is' if omitted == 1 else 'characters are'} not shown."


REFUSED_COMMAND_MARK = "**Refused command**"
REFUSED_COMMAND_FENCE = re.compile(r"(?m)^(?P<fence>`{3,})[^`\n]*\n(?P<command>[\s\S]*?)\n(?P=fence)$")
OLD_REFUSAL_LEAD = "The permission check refused this "


@dataclass(frozen=True)
class RefusedCommandText:
    """A saved refusal question body, split around the refused command."""

    before: str
    tool: str
    command: str
    after: str


def refused_command_text(text: str, *, refusal: bool) -> RefusedCommandText | None:
    """Find the refused command in a saved question body.

    A body from this version has the Refused command mark. An older body has the command
    in a fence or in indented lines. Without refusal, only an older body with the permission check lead counts.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    head, mark, tail = text.partition(f"\n\n{REFUSED_COMMAND_MARK}\n\n")
    if mark:
        tool = ""
        if tail.startswith("Tool: "):
            line, _, tail = tail.partition("\n\n")
            tool = line.removeprefix("Tool: ")
        if (fence := REFUSED_COMMAND_FENCE.match(tail)) is None:
            return None
        return RefusedCommandText(head, tool, fence["command"], tail[fence.end():].strip("\n"))
    if not refusal and not text.startswith(OLD_REFUSAL_LEAD):
        return None
    if (fence := REFUSED_COMMAND_FENCE.search(text)) is not None:
        return RefusedCommandText(text[:fence.start()].strip("\n"), "", fence["command"], text[fence.end():].strip("\n"))
    parts = text.split("\n\n")
    for index, part in enumerate(parts):
        lines = part.splitlines()
        if index and lines and all(line.startswith("    ") for line in lines):
            return RefusedCommandText("\n\n".join(parts[:index]), "", "\n".join(line[4:] for line in lines),
                                      "\n\n".join(parts[index + 1:]))
    return None


def _save_refusal_question(path: Path, owner: staff.StaffId, asker: staff.StaffRow, now: datetime,
                           draft: RefusalQuestion) -> QuestionRecord:
    title = check_refusal_question(draft.question)
    why = draft.why.strip()
    context = f"{why}{'' if why.endswith(('.', '?', '!')) else '.'} {draft.action}"
    choices = [f"{answer.label}: {answer.effect}" for answer in draft.answers]
    # Show an inline run instruction to the reader in the Console command form.
    checked_choices = [re.sub(r"(?i)\b(?:(?:nate|you) )?(?:re)?runs?\s+(?=`)", "Run this command: ", choice)
                       for choice in choices]
    words = question_text(QuestionParts(ask="", context=context, items=[], recommend="", choices=checked_choices))
    key = console_text.draft_key("refusal-question", asker.id, draft.identity)
    console_text.require(words, "question", identity=key, title=title, keep_title=True)
    card = RefusalCard(context, draft.reason, draft.tool, draft.command, draft.omitted, draft.answers)
    longest = max((len(match[0]) for match in re.finditer(r"`+", draft.command)), default=0)
    fence = "`" * max(3, longest + 1)
    tool = (f"Tool: {card.tool}", "") if card.tool else ()
    cut = ("", note, "") if (note := refusal_command_cut_note(draft.omitted)) else ()
    choices = tuple(f"- **{answer.label}**: {answer.effect}" for answer in draft.answers)
    body = "\n".join((context, "", draft.reason, "", *choices, "", "**Refused command**", "",
                       *tool, fence, draft.command, fence, *cut))
    item = OutstandingItem(since=now.astimezone(timezone.utc).isoformat(timespec="minutes"), text=title, asked_by=asker.id,
                           permission_refusals=[draft.identity], question=body, refusal_card=card.fields())
    record = QuestionRecord(path, owner, asker.id, item, "open")
    members = staff.snapshot()
    with wrap_question_locks(owner, wait=False), _question_sequence(wait=False) as numbers:
        if numbers is None:
            record = _reserve_list_question(record, members)
            _create_question(record, members)
        else:
            try:
                identity = numbers.next_id(path.parent)
            except OSError as error:
                raise OSError(f"cannot assign a question number: {error}") from error
            record.item["review_id"] = identity
            record = _allocate_question(record, members)
            with numbers.write(record.path, identity, owner, folder=path.parent, new_record=True):
                _create_question(record, members)
    console_text.clear_refusal(key)
    return record


class RefusalQuestionClose(Enum):
    CLOSED = "closed an open card"
    ALREADY_CLOSED = "found only closed cards"
    ABSENT = "found no cards"


def close_refusal_questions(asker: staff.StaffRow, now: datetime,
                            identity: str | None = None) -> RefusalQuestionClose:
    """Close matching refusal cards, including cards saved under former owners."""
    outcome = RefusalQuestionClose.ABSENT
    unreadable = False
    open_question_failed = False
    for owner, paths in _refusal_paths_by_owner(asker.id):
        closed_records: list[tuple[QuestionRecord, bool]] = []
        with wrap_question_locks(owner, wait=False):
            for path in paths:
                try:
                    record = _read_refusal_question(path, owner)
                except (OSError, ValueError, RegistrationFailure) as error:
                    unreadable = True
                    print(f"refused-actions: cannot read a refusal question at {path}: {error}", file=sys.stderr)
                    continue
                if not _covers_refusal(record, asker.id, identity):
                    continue
                if record.status != "open" and outcome is RefusalQuestionClose.ABSENT:
                    outcome = RefusalQuestionClose.ALREADY_CLOSED
                try:
                    events = review_events.decode(record.item.get("review_log", ""))
                except (ValueError, TypeError, KeyError) as error:
                    open_question_failed |= record.status == "open"
                    print(f"refused-actions: cannot read the review log at {path}: {error}", file=sys.stderr)
                    continue
                if record.status != "open":
                    if events and events[-1].words == "work resumed":
                        closed_records.append((record, False))
                    continue
                item = record.item.copy()
                event = review_events.ReviewLog(now, asker.name, "work resumed")
                item["review_log"] = review_events.encode(review_events.append(events, event))
                item["closed_by"] = asker.name
                closed = replace(record, item=item, status="closed")
                # TEMPORARY: removed in List 2973 phase 2
                _ = _publish_question(closed, wait=False)
                closed_records.append((closed, True))
                outcome = RefusalQuestionClose.CLOSED
        for closed, just_closed in closed_records:
            _finish_refusal_studio_close(closed, required=just_closed)
    # An old filename can identify the asker without identifying each refusal.
    if open_question_failed or (unreadable and (identity is None or outcome is RefusalQuestionClose.ABSENT)):
        raise OSError("Cannot confirm that the requested refusal questions are closed.")
    return outcome


def _finish_refusal_studio_close(record: QuestionRecord, *, required: bool,
                                members: staff.StaffSnapshot | None = None) -> None:
    """Update a Studio item that still shows the resumed refusal as open."""
    has_open_prompt = cast(Callable[[QuestionRecord], bool],
                           import_module("scripts.production.the_list").refusal_still_open_in_studio)
    try:
        if has_open_prompt(record):
            _file_list_exchange(record, members if members is not None else staff.snapshot(), required=True)
    except (OSError, ValueError, RegistrationFailure) as error:
        if required:
            raise
        print(f"refused-actions: cannot update a previously closed Studio question: {error}", file=sys.stderr)


@contextmanager
def _committed_question_writes() -> Generator[list[Path]]:
    """Retire pushes after publication and rollback contexts exit successfully."""
    closed: list[Path] = []
    yield closed
    if closed:
        from scripts.notify import question_pushes

        for path in closed:
            question_pushes.answer_saved(path)


# TEMPORARY: removed in List 2973 phase 2
def _write_question_text(record: QuestionRecord, text: str | None,
                         numbers: record_store.LockedRecordNumbers | None = None, *,
                         write: Callable[[Path, str], None] | None = None, preview: bool = False,
                         closed: list[Path] | None = None) -> None:
    if text is None:
        return
    if not record_store.in_record_scope(record.path):
        raise RegistrationFailure("questions", f"{record.path}: outside the private record folder")
    if list_question_path(record.path):
        if not preview:
            save = cast(Callable[[QuestionRecord], None], _list_module().save_question_registration)
            with (_committed_question_writes() if closed is None else nullcontext(closed)) as committed:
                save(record)
                if record.status == "closed":
                    committed.append(record.path)
        return
    if list_settings.is_moved(list_settings.Family.QUESTIONS, writing=True):
        raise RegistrationFailure("questions", f"{record.path}: the List item holds this question. The old file is read only.")
    write = write_text_atomic if write is None else write
    with (_committed_question_writes() if closed is None else nullcontext(closed)) as committed:
        if identity := _numbered_question_id(record):
            sequence = nullcontext(numbers) if numbers is not None else question_numbers(existing_only=preview)
            with sequence as locked, locked.write(record.path, identity, record.owner, preview=preview):
                if not preview:
                    write(record.path, text)
                    record_store.prepare_question_encoding(record.path)
        elif not preview:
            publication = (record_store.record_number_lock(record_store.RecordKind.QUESTION)
                           if numbers is None else nullcontext())
            with publication, record_store.keep_file_on_error(record.path):
                write(record.path, text)
                record_store.prepare_question_encoding(record.path)
        if not preview and record.status == "closed":
            committed.append(record.path)


def _serialized_registration(item: OutstandingItem) -> str:
    fields = item.copy()
    _ = fields.pop("closed_by", None)
    return json.dumps(fields, ensure_ascii=False)


def _closer_header(item: OutstandingItem) -> str:
    return f"closed_by: {json.dumps(who, ensure_ascii=False)}" if (who := item.get("closed_by")) else ""


def _question_text(record: QuestionRecord, *, new_record: bool = False) -> str | None:
    item = record.item
    stored = _question_records([_list_issue(record.path) if list_question_path(record.path) else
                                Issue(record.path, record_store.read_header(record.path, strict=True))],
                               legacy_owner=record.owner) if not new_record and record.path.exists() else []
    old = stored[0].item if stored else None
    old_id = old.get("review_id", "") if old is not None else ""
    identity = item.get("review_id", "")
    if stored and (stored[0].owner != record.owner or old_id and identity and old_id != identity):
        raise RegistrationFailure("questions", f"{record.path}: the selected Question changed")
    old_text = old["text"] if old is not None else None
    old_ask = old["parts"]["ask"] if old is not None and "parts" in old else None
    titles = {"text": item["text"]}
    if "parts" in item:
        titles["ask"] = item["parts"]["ask"]
    for field, title in titles.items():
        previous = old_text if field == "text" else old_ask
        if title != previous:
            checked = check_question_title(title)
            if isinstance(checked, RefusedQuestionTitle):
                raise RegistrationFailure("questions", f"{field}: {checked.reason}")
    if "waiting_why" not in item:
        if stored and stored[0].item.get("waiting_why"):
            item["waiting_why"] = stored[0].item.get("waiting_why", "")
    if "review_id" not in item:
        if stored and stored[0].item.get("review_id"):
            item["review_id"] = stored[0].item.get("review_id", "")
    if "review_log" not in item:
        if stored and stored[0].item.get("review_log"):
            item["review_log"] = stored[0].item.get("review_log", "")
    if "question" not in item:
        raise RegistrationFailure("questions", f"{record.path}: the question text is missing")
    for fields in (item, old):
        if fields is not None and (
                "request_key" in fields or reply_proofs.has_legacy_submission(fields.get("review_submission", {}))):
            raise RegistrationFailure("questions", "Move the question proof before editing this note.")
    if stored and replace(record, item=item) == stored[0]:
        return None
    closer = [_closer_header(item)] if item.get("closed_by") else []
    return "\n".join([
        "---", "record_type: question", "tags: [question]", f"status: {record.status}",
        f"production_id: {record.owner}", f"asked_by: {record.asker}", *closer,
        "registration: " + _serialized_registration(item), "---", "",
        f"# {item['text']}", "", item["question"], "",
    ])


def write_review_submission(record: QuestionRecord, fields: dict[str, object]) -> QuestionRecord:
    """Replace submission fields under the Question locks."""
    item = record.item.copy()
    if reply_proofs.has_legacy_submission(item.get("review_submission", {})):
        raise RegistrationFailure("questions", "Move the question proof before editing this note.")
    item["review_submission"] = fields
    return _write_registration(record, item)


def _write_registration(record: QuestionRecord, item: OutstandingItem) -> QuestionRecord:
    if list_question_path(record.path):
        changed = replace(record, item=item)
        _write_question_text(changed, _question_text(changed))
        return changed
    text = record.path.read_text(encoding="utf-8", newline="")
    # TEMPORARY: removed in List 2973 phase 2
    _write_question_text(record, _registration_text(record, item, text), write=write_locked_atomic)
    return replace(record, item=item)


def _registration_text(record: QuestionRecord, item: OutstandingItem, text: str) -> str:
    header = issue_text_header(text)
    fields = header.located_fields(frozenset(("registration",))).get("registration", [])
    if header.closing and fields and fields[-1].values:
        value = fields[-1].values[0]
        end = len(header.opening) + sum(map(len, header.lines))
        head = text[:value.start] + _serialized_registration(item) + text[value.start + len(value.text):end]
        head = re.sub(r"(?m)^closed_by:[^\r\n]*(?:\r\n|\n|\r)", "", head)
        newline = header.opening[len(header.opening.rstrip("\r\n")):]
        closer = _closer_header(item)
        return head + (closer + newline if closer else "") + text[end:]
    raise RegistrationFailure("questions", f"{record.path}: the registration field is missing")


def review_submission(record: QuestionRecord) -> new_item_dialog.ReviewSubmission:
    details = new_item_dialog.read_submission(record.item.get("review_submission"))
    identity = details.proof_identity(record.item.get("review_id", ""))
    return details.with_reply_proof(reply_proofs.read(identity).reply)


def _staff_question_identity(record: QuestionRecord) -> reply_proofs.StaffQuestionIdentity:
    return reply_proofs.StaffQuestionIdentity(record.owner, _numbered_question_id(record) or record.path.name)


def question_request(record: QuestionRecord) -> reply_proofs.StaffQuestionRequestKey | reply_proofs.NoStaffQuestionRequest:
    return reply_proofs.read(_staff_question_identity(record)).request


def move_reply_proof(path: Path, *, run: reply_proofs.ProofMoveRun, legacy_owner: str = "") -> int:
    owner = staff.StaffId(legacy_owner)
    if not owner:
        try:
            fields = frontmatter(path, sources=[], keys=frozenset(("production_id",)))
        except FileNotFoundError:
            return 0
        owner = record_store.record_owner(record_store.RecordKind.QUESTION, Issue(path, fields), legacy_owner)
    with wrap_question_locks(owner, existing_only=run.dry_run):
        text = record_store.read_note_for_proof_move(path)
        if isinstance(text, record_store.VanishedReviewNote):
            return 0
        records = _question_records([record_store.record_text_fields(path, text)], legacy_owner=legacy_owner)
        if len(records) != 1:
            raise RegistrationFailure("questions", f"{path}: cannot read a saved Question")
        record = records[0]
        if record.owner != owner:
            raise RegistrationFailure("questions", f"{path}: the question owner changed")
        removal = reply_proofs.prepare_note_removal(text, reply_proofs.ProofNoteLayout.QUESTION)
        proofs: list[tuple[reply_proofs.NoteIdentity, reply_proofs.NoteProof]] = []
        if not isinstance(removal.proof.reply, reply_tokens.MissingReplyProof):
            details = new_item_dialog.read_submission(removal.submission)
            identity = details.proof_identity(record.item.get("review_id", ""))
            proofs.append((identity, reply_proofs.NoteProof(reply=removal.proof.reply)))
        if not isinstance(removal.proof.request, reply_proofs.NoStaffQuestionRequest):
            proofs.append((_staff_question_identity(record), reply_proofs.NoteProof(request=removal.proof.request)))
        if not list_question_path(path) and list_settings.is_moved(list_settings.Family.QUESTIONS):
            # The registration and the old note use the same proof identity. Keep the note intact.
            if not run.dry_run:
                for proof_key, proof in proofs:
                    if reply_proofs.read(proof_key) == reply_proofs.NoteProof():
                        with reply_proofs.publishing(proof_key, proof, moving=True):
                            pass
            return 0
        return run.apply(path, text, removal, proofs,
                         # TEMPORARY: removed in List 2973 phase 2
                         lambda changed: _write_question_text(record, changed, write=write_locked_atomic,
                                                              preview=run.dry_run, closed=[]),
                         open_item=record.status == "open")


def question_review_event(item: OutstandingItem, now: datetime, who: str, words: str) -> review_events.ReviewLog:
    """Keep the answer identity on a refusal card that reopened under the old rules."""
    event = item.get("permission_refusal_reopened_by", "") if who == "nate" and words.startswith(
        ("answer: ", "feedback sent: ")) else ""
    return review_events.ReviewLog(now.astimezone(timezone.utc), who, words, event)


def record_review_log(source: Path | QuestionRecord, words: str, who: str = "nate", *,
                      owner: staff.StaffId | None = None, check: Callable[[], object] | None = None) -> None:
    """Keep the user's action on the canonical question record."""
    if isinstance(source, Path):
        # List 2973 phase 5 removes the legacy path reader.
        record = read_question_record(source, owner or "")
    else:
        record = source
    if owner is not None and record.owner != owner:
        raise RegistrationFailure("questions", f"{record.path}: the question owner changed")
    with (outstanding_lock(state_root() / "outstanding" / f"{record.owner}.json"), _question_number_lock(record.owner)):
        if check is not None:
            _ = check()
        record = _current_question(record, "questions")
        if "list_withdrawal" in record.item and who == "nate" and words.startswith("answer: "):
            raise RegistrationFailure("answer", "This question is no longer open.")
        events = review_events.decode(record.item.get("review_log", ""))
        event = question_review_event(record.item, datetime.now().astimezone(user_zone()), who, words)
        record.item["review_log"] = review_events.encode(review_events.append(events, event))
        # TEMPORARY: removed in List 2973 phase 2
        _ = _publish_question(record)
    if who == "nate" and words.startswith("answer: "):
        _file_list_exchange(record, staff.snapshot())


def store_questions(production: QuestionScope, entries: list[OutstandingItem], identities: QuestionStaff, *,
                    write_list: Callable[[], None] = lambda: None, last: tuple[OutstandingItem, ...] = (),
                    request: reply_proofs.StaffQuestionRequestKey | reply_proofs.NoStaffQuestionRequest
                    = reply_proofs.NO_STAFF_REQUEST) -> None:
    """Check all record changes. Save the new Ask after its list and legacy records."""
    final_items = {id(entry) for entry in last}
    questions = [entry for entry in entries if "question" in entry and id(entry) not in final_items]
    questions.extend(last)
    existing = native_question_records(production, identities, strict=True)
    if not questions and not existing:
        write_list()
        return
    document = question_source(production)
    folder = question_folder(document, identities)
    if isinstance(folder, QuestionOwnerUnavailable):
        raise RegistrationFailure("questions", f"{folder.document}: no showrunner staff row")
    owner = folder.owner
    current = {record.item['review_id']: record for record in existing if record.status == 'open' and 'review_id' in record.item}
    legacy = {(record.asker, record.item['text']): record for record in existing
              if record.status == 'open' and 'review_id' not in record.item}
    with (_question_number_lock(owner),
          _committed_question_writes() as closed,
          _question_sequence() as numbers,
          ExitStack() as rollback):
        retained: set[Path] = set()
        plans: list[tuple[QuestionRecord, str | None]] = []
        names: set[str] = set()
        if numbers is not None:
            names = {path.name for path in _known_question_paths(owner, folder.path, strict=True)}
        new_questions: list[QuestionRecord] = []
        filed_questions = {(record.asker, record.item["text"]): record for record in existing
                           if numbers is None and record.status == "open" and list_question_path(record.path)}
        ceiling = numbers.high_water if numbers is not None else 0

        def plan(record: QuestionRecord) -> None:
            nonlocal ceiling
            if numbers is not None:
                if not _numbered_question_id(record):
                    ceiling = max(ceiling, numbers.floor(record.path.parent)) + 1
                    record = replace(record, item={**record.item, "review_id": f"Q{ceiling}"})
                ceiling = max(ceiling, numbers.number(record.assigned_id))
            plans.append((record, _question_text(record)))

        for entry in questions:
            item = entry.copy()
            row = question_member(production, item, identities)
            item["asked_by"] = row.id
            selected = current.get(item.get("review_id", ""))
            if selected is None and (id(entry) not in final_items or isinstance(request, reply_proofs.NoStaffQuestionRequest)):
                selected = legacy.get((row.id, item["text"]))
            if selected is None and "review_id" not in item and id(entry) not in final_items:
                if filed := filed_questions.get((row.id, item["text"])):
                    # A previous run saved the item before it could remove the JSON entry.
                    retained.add(filed.path)
                    entry["review_id"] = filed.assigned_id
                    continue
            if selected is None and numbers is None:
                record = _reserve_list_question(QuestionRecord(folder.path, owner, row.id, item, "open"), identities.record)
                entry["review_id"] = record.assigned_id
                if id(entry) not in final_items:
                    _ = _question_text(record, new_record=True)
                    new_questions.append(record)
                    continue
            elif selected is None:
                digest = hashlib.sha256(f"{owner}:{row.id}:{item['text']}".encode()).hexdigest()
                path = record_store.free_record_path(folder.path / f"question-{row.id}-{digest[:16]}.md", names)
                names.add(path.name)
                record = QuestionRecord(path, owner, row.id, item, "open")
            else:
                selected = _current_question(selected, "questions")
                if identity := _numbered_question_id(selected):
                    item["review_id"] = identity
                record = replace(selected, item=item)
            retained.add(record.path)
            plan(record)
        final = plans[len(plans) - len(last):]
        if last:
            del plans[-len(last):]
        for record in existing:
            if record.status == "open" and record.path not in retained:
                plan(replace(_current_question(record, "questions"), status="closed"))

        def write(record: QuestionRecord, text: str | None) -> None:
            if text is not None:
                _ = rollback.enter_context(record_store.keep_file_on_error(record.path))
                # TEMPORARY: removed in List 2973 phase 2
                _write_question_text(record, text, numbers, closed=closed)

        for record, text in plans:
            write(record, text)
        for record in new_questions:
            _create_question(record, identities.record)
        write_list()
        for record, text in final:
            if record.path.exists():
                write(record, text)
                continue
            filed = record if numbers is None else _allocate_question(record, identities.record)
            with (nullcontext() if numbers is None else
                  numbers.write(filed.path, filed.assigned_id, owner, folder=folder.path, new_record=True)):
                if isinstance(request, reply_proofs.NoStaffQuestionRequest):
                    _create_question(filed, identities.record)
                else:
                    with _publish_question_proof(filed, _staff_question_identity(filed), reply_proofs.NoteProof(request=request),
                                                 moved=numbers is None):
                        _create_question(filed, identities.record)


class _FileSavedQuestion(Protocol):
    def __call__(self, record: QuestionRecord, members: staff.StaffSnapshot, /, *, required: bool = False) -> None: ...


def _file_list_exchange(record: QuestionRecord, members: staff.StaffSnapshot, *, required: bool = False) -> None:
    file_exchange = cast(_FileSavedQuestion, import_module("scripts.review_links.answer_sources").file_saved_question)
    if required:
        file_exchange(record, members, required=True)
    else:
        file_exchange(record, members)


def question_member(production: QuestionScope, item: OutstandingItem, identities: QuestionStaff) -> staff.StaffRow:
    reference = item.get("asked_by", "")
    row = identities.record.by_member_reference(reference) if reference else None
    if row is None:
        row = identities.asker(production, "" if reference == SHOWRUNNER_ASKER else reference)
    return row


def migrate_questions(production: Production, *, identities: QuestionStaff | None = None) -> None:
    """Move legacy question identities into issue records without changing queue keys."""
    identities = identities if identities is not None else QuestionStaff.read()
    path = outstanding_path(production)
    with outstanding_lock(path):
        legacy = legacy_entries(path)
        existing = open_entries(production, identities)
        native = native_question_records(production, identities, strict=True)
        requests = {record.item.get("review_id", ""): question_request(record)
                    for record in native if _numbered_question_id(record)}
        recorded = {(record.asker, record.item["text"]) for record in native
                    if isinstance(requests.get(record.item.get("review_id", ""), reply_proofs.NO_STAFF_REQUEST),
                                  reply_proofs.NoStaffQuestionRequest)}
        questions = {(question_member(production, entry, identities).id, entry["text"],
                      requests.get(entry.get("review_id", ""), reply_proofs.NO_STAFF_REQUEST)): entry
                     for entry in existing if "question" in entry}
        for entry in legacy:
            if "question" in entry:
                key = (question_member(production, entry, identities).id, entry["text"])
                if key not in recorded:
                    _ = questions.setdefault((*key, reply_proofs.NO_STAFF_REQUEST), entry)
        reminders = [entry for entry in legacy if "question" not in entry]
        def write_list() -> None:
            if any("question" in entry for entry in legacy):
                write_text_atomic(path, json.dumps(reminders) + "\n")

        with record_store.keep_file_on_error(path):
            store_questions(production, [*reminders, *questions.values()], identities, write_list=write_list)
    report("migrate-questions", "ok", "recorded")


def questions_table(production: QuestionScope, *, identities: QuestionStaff | None = None) -> None:
    """Print question issues without including proposals or ordinary reminders."""
    identities = identities if identities is not None else QuestionStaff.read()
    records = [record for record in question_records(production, identities) if record.status == "open"]
    if not records:
        print("no open questions")
        return
    print("| Asked by | Question | Date | State |")
    print("| --- | --- | --- | --- |")
    zone = production.zone
    now = datetime.now(zone)
    for record in records:
        row = identities.record.by_member_reference(record.asker)
        label = identities.display(row)[1] if row is not None else f"unavailable staff {record.asker}"
        item = record.item
        state = "waiting for your answer"
        parsed = record.parsed_snapshot()
        later = outstanding_later(parsed.timing)
        if not isinstance(later, question_path.NoLaterTime) and question_path.later_active(
                question_path.resolve_later_time(later, zone), now):
            state = "deferred until " + item.get("after", "")
        if "review_unavailable" in item:
            state += "; review unavailable"
        title = parsed.reference_text if isinstance(parsed, SentOutstandingQuestion) else item["text"]
        cells = (label, title, item["since"], state)
        print("| " + " | ".join(" ".join(cell.split()).replace("|", "\\|") for cell in cells) + " |")


_held_outstanding_locks: ContextVar[frozenset[Path]] = ContextVar("held_outstanding_locks", default=frozenset())


@contextmanager
def outstanding_lock(outstanding: Path, *, existing_only: bool = False, wait: bool = True) -> Generator[None]:
    """Lock the owner's records. Reuse the lock in the same call context."""
    path = outstanding.with_suffix(".lock").resolve()
    held = _held_outstanding_locks.get()
    if path in held:
        yield
        return
    if not existing_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = path.open("r" if existing_only else "a", encoding="utf-8")
    except FileNotFoundError:
        if not existing_only:
            raise
        yield
        return
    with after_locks.lock_scope(), stream as lock:
        wait = wait and not record_store.holds_list_lock()
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            if wait:
                raise
            owner = outstanding.parent.name if outstanding.name == "question-numbers" else outstanding.stem
            raise record_store.QuestionOwnerLockBusy(
                f"another writer holds the question lock for {owner}. Run the command again."
            ) from error
        token = _held_outstanding_locks.set(held | {path})
        try:
            yield
        finally:
            _held_outstanding_locks.reset(token)


def legacy_entries(outstanding: Path) -> list[OutstandingItem]:
    """Read legacy entries only for migration and reminder filtering."""
    if not outstanding.exists():
        return []
    raw = cast(object, json.loads(outstanding.read_text(encoding="utf-8")))
    _ = parse_outstanding_entries(raw, outstanding)
    return cast(list[OutstandingItem], raw)


def stored_entries(outstanding: Path) -> list[OutstandingItem]:
    """Read reminders without treating legacy JSON questions as live records."""
    if not outstanding.exists():
        return []
    raw = cast(object, json.loads(outstanding.read_text(encoding="utf-8")))
    if not isinstance(raw, list):
        raise InputError(f"{outstanding}: expected a JSON list")
    reminders: list[object] = [cast(object, entry) for entry in cast(list[object], raw)
                 if not isinstance(entry, dict) or "question" not in entry]
    _ = parse_outstanding_entries(reminders, outstanding)
    return cast(list[OutstandingItem], reminders)


def open_entries(production: QuestionScope, identities: QuestionStaff) -> list[OutstandingItem]:
    """Read reminders and open question records from their owning stores."""
    return [*stored_entries(outstanding_path(production)),
            *(record.item.copy() for record in native_question_records(production, identities) if record.status == "open")]


def native_question_records(production: QuestionScope, identities: QuestionStaff, *, strict: bool = False) -> list[QuestionRecord]:
    """Read staff questions for registration and list replacement."""
    return [record for record in question_records(production, identities, strict=strict) if "review_submission" not in record.item]


class QuestionStoreUnreadable(InputError, ValueError):
    """The canonical question store or its reminder list is invalid."""


def read_open_fields(path: Path | None, *, production: QuestionScope | None = None,
                     identities: QuestionStaff | None = None, document: Path | staff.StaffRow | None = None,
                     sources: list[Path] | None = None) -> list[OutstandingItem]:
    """Read reminders and canonical questions. A source collector requires complete reads."""
    document = question_source(production) if production is not None else document
    if path is None and document is None:
        return []
    try:
        if path is not None and sources is not None:
            sources.append(path)
        entries = stored_entries(path) if path is not None else []
        identities = identities if identities is not None else QuestionStaff.read(sources=sources)
        if document is None:
            row = identities.record.by_id(staff.StaffId(cast(Path, path).stem))
            document = (row if row is not None and base_kind(row.kind) == "producer"
                        else row.doc.path if row is not None and isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) else None)
            if document is None:
                return entries
        if sources is not None and isinstance(document, Path):
            sources.append(document)
        entries.extend(item for record in question_records_for_document(
            document, identities, sources=sources, statuses=("open",))
                       if record.status == "open" and (item := _open_question_view(record, sources)) is not None)
        return entries
    except (RegistrationFailure, InputError) as error:
        raise QuestionStoreUnreadable(str(error)) from error


def _open_question_view(record: QuestionRecord, sources: list[Path] | None) -> OutstandingItem | None:
    read = cast(Callable[[QuestionRecord, list[Path] | None], list_exchange.Conversation | None],
                import_module("scripts.review_links.answer_sources").saved_question_conversation)
    conversation = read(record, sources)
    fields = record.item.copy()
    if conversation is None:
        return fields
    membership = conversation.membership()
    if membership is list_exchange.ConversationMembership.CLOSED:
        return None
    if membership is list_exchange.ConversationMembership.WAITING:
        replies = conversation.replies()
        pending = next((message for message in reversed(conversation.messages)
                        if message.action is list_exchange.ConversationAction.ASK and message.id not in replies
                        and message.id not in conversation.cancelled and message.recipient == conversation.turn), None)
        if pending is not None and isinstance(pending.time, datetime):
            fields["followup"] = {"text": pending.words, "sent": pending.time.isoformat(timespec="minutes"),
                                  "recipient": staff.StaffId(conversation.turn)}
    else:
        _ = fields.pop("followup", None)
    return fields


def read_open_items(path: Path | None, *, production: QuestionScope | None = None,
                    identities: QuestionStaff | None = None, document: Path | staff.StaffRow | None = None,
                    sources: list[Path] | None = None) -> list[Outstanding]:
    """Parse open reminders and questions with the same source collector."""
    entries = read_open_fields(path, production=production, identities=identities, document=document, sources=sources)
    location = path or (document if isinstance(document, Path) else Path("questions"))
    return parse_outstanding_entries(entries, location)


def due(items: list[Outstanding], now: datetime) -> list[Outstanding]:
    """Return the items whose deferred time has passed."""
    return [item for item in items
            if isinstance(item.timing, DueNow) or (isinstance(item.timing, DeferredUntil) and item.timing.at <= now)]


def read_all_open_fields() -> list[OutstandingItem]:
    """Read local open fields with one staff context and skip unreadable stores."""
    root = state_root()
    paths = {path.stem: path for path in (root / "outstanding").glob("*.json")}
    fields: list[OutstandingItem] = []
    identities = QuestionStaff.for_record(staff.initial_snapshot())
    documents: dict[str, Path] = {row.id: cast(staff.LiveDoc | staff.WrappedDoc, row.doc).path
                                  for row in identities.documents().values()}
    for identity in sorted(set(paths) | set(documents)):
        try:
            fields.extend(read_open_fields(paths.get(identity), document=documents.get(identity), identities=identities))
        except (OSError, ValueError):
            continue
    return fields


def _legacy_questions_to_keep(production: QuestionScope, path: Path, identities: QuestionStaff,
                              entries: Sequence[OutstandingItem], *, last: tuple[OutstandingItem, ...] = (),
                              request: reply_proofs.StaffQuestionRequestKey | reply_proofs.NoStaffQuestionRequest
                              = reply_proofs.NO_STAFF_REQUEST) -> list[OutstandingItem]:
    legacy = [entry for entry in legacy_entries(path) if "question" in entry]
    if not legacy:
        return []
    recorded: set[tuple[staff.StaffId, str]] = set()
    keyed: set[str] = set()
    for record in native_question_records(production, identities):
        if isinstance(question_request(record), reply_proofs.NoStaffQuestionRequest):
            recorded.add((record.asker, record.item["text"]))
        elif number := _numbered_question_id(record):
            keyed.add(number)
    supplied = {(question_member(production, entry, identities).id, entry["text"]) for entry in entries
                if "question" in entry and entry.get("review_id", "") not in keyed
                and (isinstance(request, reply_proofs.NoStaffQuestionRequest) or all(entry is not item for item in last))}
    kept: list[OutstandingItem] = []
    for entry in legacy:
        key = (question_member(production, entry, identities).id, entry["text"])
        if key not in recorded and key not in supplied:
            kept.append(entry)
            supplied.add(key)
    return kept


def write_open_entries(production: QuestionScope, entries: list[OutstandingItem], identities: QuestionStaff, *,
                       last: tuple[OutstandingItem, ...] = (), before_list: Callable[[], None] = lambda: None,
                       request: reply_proofs.StaffQuestionRequestKey | reply_proofs.NoStaffQuestionRequest
                       = reply_proofs.NO_STAFF_REQUEST) -> None:
    """Keep unrecorded legacy questions before replacing their JSON list."""
    path = outstanding_path(production)
    legacy = _legacy_questions_to_keep(production, path, identities, entries, last=last, request=request)
    if legacy:
        entries = [*entries, *legacy]
    reminders = [entry for entry in entries if "question" not in entry]
    text = json.dumps(reminders) + "\n"

    exists = path.exists()
    change_list = bool(reminders or exists) and (not exists or path.read_text(encoding="utf-8") != text)

    def write_list() -> None:
        before_list()
        if change_list:
            write_text_atomic(path, text)

    with record_store.keep_file_on_error(path) if change_list else nullcontext():
        store_questions(production, entries, identities, write_list=write_list, last=last, request=request)


# An item can wait longer than a week, so the day is named in full.
WHEN = "%a %b %d %H:%M"


class OpenItem(NamedTuple):
    name: str
    item: Outstanding
    asker_label: str = ""

    def line(self) -> str:
        """The item in full, led by its production and any level it has."""
        text = self.item.text if isinstance(self.item, OutstandingReminder) else self.item.question
        if not isinstance(self.item, OutstandingReminder):
            text += "".join(f"\nFollow-up: {each.followup}\nReply: {each.reply}" for each in self.item.followups)
        if isinstance(self.item, SentOutstandingQuestion):
            text += "\n" + (self.item.key if isinstance(self.item.timing, AwaitingReply) else self.item.read_command())
        level = urgency.cell(self.item.rank.urgency)
        asker = f", asked by {self.asker_label}" if self.asker_label else ""
        since = self.item.since
        if since.tzinfo is not None:
            since = since.astimezone(user_zone())
        return f"{self.name}{f' [{level}]' if level else ''}, since {since:{WHEN}}{asker}: {text}"


class OpenLists(NamedTuple):
    due: list[urgency.Entry[OpenItem]]
    deferred: list[OpenItem]
    unreadable: list[str]
    # Questions with a follow-up that waits for the asker's reply.
    awaiting: list[OpenItem]


def question_queue(production: QuestionScope, below: bool = False) -> str:
    """The queue name for the production question that /next displayed."""
    return question_queue_name(production.owner.id, below)


def question_queue_name(owner: str, below: bool = False) -> str:
    """The queue name of the questions that the showrunner with this staff id owns."""
    return urgency.scope_queue(f"question-{owner}", below)


def question_entry(owner: str, item: OutstandingItem, path: Path) -> urgency.Entry[OutstandingItem]:
    """The queue entry of one stored question, keyed as `open_lists` keys it."""
    return ranked_question_entry(owner, item, parse_outstanding_entries([item], path)[0])


def ranked_question_entry(owner: str, item: OutstandingItem, parsed: Outstanding) -> urgency.Entry[OutstandingItem]:
    key = parsed.key if isinstance(parsed, SentOutstandingQuestion) else item_key(owner, item["text"])
    return urgency.Entry(key, item, parsed.rank.urgency, parsed.since,
                         after=item_key(owner, parsed.rank.follows) if parsed.rank.follows else "")


def item_key(name: str, text: str) -> str:
    return f"{name}: {text}"


def open_lists(production: QuestionScope, below: bool = False, *, identities: QuestionStaff | None = None) -> OpenLists:
    """Read due items, deferred items and unreadable lists from the selected productions."""
    identities = identities if identities is not None else QuestionStaff.read()
    zone = production.zone
    now = datetime.now(zone)
    due: list[urgency.Entry[OpenItem]] = []
    deferred: list[OpenItem] = []
    awaiting: list[OpenItem] = []
    unreadable: list[str] = []
    documents = identities.documents()
    documents.update({row.name: row for row in identities.record.rows if row.kind == "producer"})
    for name in identities.names(production.name, below):
        if name not in documents:
            print(f"questions: {name}: ownership evidence is unavailable", file=sys.stderr)
            unreadable.append(name)
            continue
        try:
            items = read_open_items(outstanding_file(name, identities=identities),
                                    production=production if name == production.name else None, identities=identities)
        except (InputError, OSError, ValueError):
            unreadable.append(name)
            continue
        for item in items:
            label = ""
            if not isinstance(item, OutstandingReminder) and item.asked_by:
                asker = identities.record.by_member_reference(item.asked_by)
                label = identities.display(asker)[1] if asker is not None else item.asked_by
            opened = OpenItem(name, item, label)
            if isinstance(item.timing, DeferredUntil) and question_path.later_active(
                    question_path.resolve_later_time(item.timing.at, zone), now):
                deferred.append(opened)
            elif isinstance(item.timing, AwaitingReply):
                awaiting.append(opened)
            else:
                owner = documents[name].id
                key = item.key if isinstance(item, SentOutstandingQuestion) else item_key(owner, item.text)
                due.append(urgency.Entry(key, opened, item.rank.urgency,
                                         item.since, after=item_key(owner, item.rank.follows) if item.rank.follows else ""))
    deferred.sort(key=lambda found: (
        question_path.resolve_later_time(cast(DeferredUntil, found.item.timing).at, zone).timestamp(), found.name))
    return OpenLists(urgency.queue_order(due, question_queue(production, below)), deferred, unreadable, awaiting)


def open_items(production: Production) -> None:
    """Print in full what waits on the user: this production's own items.

    Replies show only the count, so this list is what the showrunner gives when the user asks what
    the open questions are. Each line is led by the production that owns the item.
    """
    lists = open_lists(production)
    for number, entry in enumerate(lists.due, 1):
        print(f"{number}. {entry.item.line()}")
    for found in lists.deferred:
        key = f" ({found.item.key})" if isinstance(found.item, SentOutstandingQuestion) else ""
        print(f"deferred until {cast(DeferredUntil, found.item.timing).at:{WHEN}}: {found.name}: "
              + (found.item.text if isinstance(found.item, OutstandingReminder) else found.item.question) + key)
    for found in lists.awaiting:
        key = f" ({found.item.key})" if isinstance(found.item, SentOutstandingQuestion) else ""
        print(f"waiting for the asker's reply since {cast(AwaitingReply, found.item.timing).sent:{WHEN}}: {found.name}: "
              + found.item.text + key)
    for name in lists.unreadable:
        print(f"{name}: {UNREADABLE_LIST}")
    report("open", "ok", f"{len(lists.due)} due, {len(lists.deferred)} deferred"
           + (f", {len(lists.awaiting)} waiting for a reply" if lists.awaiting else "")
           + (f", {len(lists.unreadable)} unreadable" if lists.unreadable else ""))


def next_item(production: Production) -> None:
    """Print the one question /next shows: the one shown last until it is answered, else the first due."""
    lists = open_lists(production)
    shown = urgency.top(lists.due, question_queue(production))
    print(shown.item.line() if shown is not None else "no question is open")
    report("next", "ok", f"{max(len(lists.due) - 1, 0)} more due")


def mark_important(production: QuestionScope, words: str | ByQuestionKey) -> None:
    """Mark the selected item important."""
    _ = act_on_question(production, words, "mark-important", QuestionStaff.read())


# What `ask` records as the asker when the showrunner files its own question.
SHOWRUNNER_ASKER = "showrunner"


@dataclass(frozen=True)
class QuestionFromReview:
    words: str
    waiting_why: str
    details: new_item_dialog.ReviewSubmission
    before_write: Callable[[str, Path], None]


@dataclass(frozen=True)
class QuestionFromStaff:
    title_change: review.QuestionTitleChange | Literal["keep title"] = "keep title"


@dataclass(frozen=True)
class KeyedStaffQuestion:
    """A caller can retry this question with the same request key."""

    request_key: reply_proofs.StaffQuestionRequestKey = field(repr=False)


_QUESTION_FROM_STAFF = QuestionFromStaff()


def _prefer_registered_questions(matches: list[QuestionRecord]) -> list[QuestionRecord]:
    """Keep the List record when the move saved both copies of one question."""
    if len(matches) < 2 or not list_settings.is_moved(list_settings.Family.QUESTIONS):
        return matches
    registered = [record for record in matches if list_question_path(record.path)]
    return registered or matches


def keyed_question(production: QuestionScope, identities: QuestionStaff, key: reply_proofs.StaffQuestionRequestKey) -> QuestionRecord | None:
    records = native_question_records(production, identities, strict=True)
    if any("request_key" in record.item and (list_question_path(record.path)
           or not list_settings.is_moved(list_settings.Family.QUESTIONS)) for record in records):
        raise RegistrationFailure("ask", "Move the question proofs before retrying a staff question.")
    matches = _prefer_registered_questions([record for record in records if question_request(record) == key])
    if len(matches) > 1:
        raise RegistrationFailure("ask", "More than one question for this request.")
    return matches[0] if matches else None


def numbered_question(owner: staff.StaffId, identity: str, *folders: Path, request_id: str = "") -> QuestionRecord | None:
    """Read one staff question by its fixed owner and number."""
    return _find_question(owner, identity, "questions", *folders, request_id=request_id)

def _ask_recipient(production: QuestionScope, text: str, parts: QuestionParts,
                   identities: QuestionStaff, outgoing: QuestionFromReview) -> QuestionRecord:
    document = question_source(production)
    folder = question_folder(document, identities)
    if isinstance(folder, QuestionOwnerUnavailable):
        raise RegistrationFailure("ask", f"{folder.document}: no showrunner staff row")
    sent = datetime.now(timezone.utc).isoformat(timespec="minutes")
    item = OutstandingItem(since=sent, text=text, question=outgoing.words, asked_by=folder.owner,
                           parts={**parts, "context": outgoing.words},
                           followup=PendingFollowup(text=outgoing.words, sent=sent),
                           waiting_why=outgoing.waiting_why,
                           review_submission=new_item_dialog.stored_submission(outgoing.details))
    path = review_question_path(folder, outgoing.details.request_id)
    record = QuestionRecord(path, folder.owner, folder.owner, item, "open")
    with outstanding_lock(outstanding_path(production)):
        return _file_question(record, outgoing.before_write, reply_proof=outgoing.details.reply_proof)


def _ask_text(title: str, parts: QuestionParts) -> str:
    for option, value in (("--text", title), ("--ask", parts["ask"])):
        checked = check_question_title(value)
        if isinstance(checked, RefusedQuestionTitle):
            raise ValueError(f"{option} {checked.reason}")
    if parts["choices"] and (len(parts["choices"]) < 2 or not parts["recommend"].strip()):
        raise ValueError("a question with choices needs at least two --choice and one --recommend")
    return question_text(parts)


def _prepare_ask_rewrite(draft: review.ConsoleDraft, original: QuestionParts) -> review.ConsoleDraft:
    asked, *blocks = draft.text.split("\n\n")
    parts = QuestionParts(ask=asked, context="", items=[], recommend="", choices=[])
    if original["choices"]:
        heading, *choices = (blocks.pop() if blocks else "").split("\n")
        if heading != "Choices:" or not choices or any(not line.startswith("- ") for line in choices):
            raise ValueError("The rewrite needs a choice section.")
        parts["choices"] = [line[2:] for line in choices]
    if original["recommend"]:
        prefix, _, recommendation = (blocks.pop() if blocks else "").partition(": ")
        if prefix != "Recommended" or not recommendation.strip():
            raise ValueError("The rewrite needs a recommendation.")
        parts["recommend"] = recommendation
    if original["items"]:
        items = re.split(r"\n(?=\d+\. )", blocks.pop() if blocks else "")
        for number, item in enumerate(items, 1):
            prefix, separator, words = item.partition(". ")
            if not separator or prefix != str(number):
                raise ValueError("The rewrite needs numbered items.")
            parts["items"].append(words)
    parts["context"] = "\n\n".join(blocks)
    return replace(draft, text=_ask_text(draft.title, parts))


@overload
def ask(production: QuestionScope, text: str, parts: QuestionParts, unit: str, rank: Ranking, *,
        identities: QuestionStaff | None = None,
        outgoing: QuestionFromStaff = _QUESTION_FROM_STAFF) -> None: ...


@overload
def ask(production: QuestionScope, text: str, parts: QuestionParts, unit: str, rank: Ranking, *,
        identities: QuestionStaff | None = None, outgoing: QuestionFromReview | KeyedStaffQuestion) -> QuestionRecord: ...


def ask(production: QuestionScope, text: str, parts: QuestionParts, unit: str, rank: Ranking, *,
        identities: QuestionStaff | None = None,
        outgoing: QuestionFromReview | QuestionFromStaff | KeyedStaffQuestion = _QUESTION_FROM_STAFF) -> QuestionRecord | None:
    """Review and file a question with its asker's fixed staff id; its parts keep their layout on the Questions page."""
    identities = identities if identities is not None else QuestionStaff.read()
    if isinstance(outgoing, QuestionFromReview):
        return _ask_recipient(production, text, parts, identities, outgoing)
    if isinstance(outgoing, KeyedStaffQuestion):
        if not outgoing.request_key.strip():
            raise RegistrationFailure("ask", "the request key is empty")
        saved = keyed_question(production, identities, outgoing.request_key)
        if saved is not None:
            _file_list_exchange(saved, identities.record)
            return saved
    asker = identities.asker(production, unit)
    try:
        question = _ask_text(text, parts)
    except ValueError as error:
        raise RegistrationFailure("ask", str(error)) from error
    outstanding = outstanding_path(production)
    if not isinstance(outgoing, KeyedStaffQuestion) and any(
            entry["text"] == text for entry in open_entries(production, identities)):
        raise RegistrationFailure("ask", f"{text}: an item with this text is already open")
    from scripts.notify import review

    if isinstance(outgoing, KeyedStaffQuestion):
        key = review.QuestionKey(production.name, f"{text} [{outgoing.request_key}]", request_key=outgoing.request_key)
    else:
        key = review.QuestionKey(production.name, text, title_change=outgoing.title_change)
    # The review can take a minute, so it runs before the lock: `questions` is not held up by it.
    accepted = review_open_question(key, QuestionForReview(text, "", question, rank),
                                    prepare_rewrite=lambda draft: _prepare_ask_rewrite(draft, parts),
                                    keep_title=True)
    if isinstance(accepted, HeldRegistrationQuestion):
        retry = ""
        if isinstance(outgoing, QuestionFromStaff):
            quoted_title = shlex.quote(text)
            if quoted_title == text:
                quoted_title = f"'{text}'"
            retry = f"\nTo change the title on a retry, pass --revise-title {quoted_title}."
        refusal = question_review_details(accepted.outcome)
        raise RegistrationFailure("ask", f"question held for review: {text}: {refusal.findings}{retry}",
                                  rewrite_block=refusal.rewrite_block)
    now = datetime.now(production.zone)
    entry = OutstandingItem(since=now.astimezone(timezone.utc).isoformat(timespec="minutes"), text=text, question=question,
                            asked_by=asker.id, parts=parts)
    if isinstance(accepted, ReviewedQuestion):
        entry["reviewed"] = accepted.reviewed
    else:
        entry["review_unavailable"] = accepted.reason
    store_ranking(entry, rank)
    with outstanding_lock(outstanding):
        if isinstance(outgoing, KeyedStaffQuestion):
            saved = keyed_question(production, identities, outgoing.request_key)
            if saved is not None:
                _file_list_exchange(saved, identities.record)
                return saved
        entries = open_entries(production, identities)
        if not isinstance(outgoing, KeyedStaffQuestion):
            if any(stored["text"] == text for stored in entries):
                raise RegistrationFailure("ask", f"{text}: an item with this text is already open")
            if any("question" in stored and stored["text"] == text
                   and question_member(production, stored, identities).id == asker.id
                   for stored in legacy_entries(outstanding)):
                raise RegistrationFailure("ask", f"{text}: a legacy question from this asker is already open")
        entries.append(entry)
        with record_store.keep_file_on_error(outstanding.with_suffix(".history.jsonl")):
            write_open_entries(production, entries, identities, last=(entry,),
                               before_list=lambda: record_question_history(outstanding, [entry], now),
                               request=outgoing.request_key if isinstance(outgoing, KeyedStaffQuestion)
                               else reply_proofs.NO_STAFF_REQUEST)
        console_text.clear_refusal(key)
        if isinstance(outgoing, KeyedStaffQuestion):
            saved = keyed_question(production, identities, outgoing.request_key)
            if saved is None:
                raise RegistrationFailure("ask", f"{text}: cannot read the filed question")
            return saved
    filed = accepted.reviewed if isinstance(accepted, ReviewedQuestion) else question
    if "review_id" in entry:
        print(entry["review_id"])
    print("filed question: " + filed)
    report("ask", "ok", f"{text}: on the open-questions list of {production.name}, not shown to the user")
    return None


@dataclass(frozen=True)
class ByQuestionKey:
    key: str


@dataclass(frozen=True)
class StoredReminder:
    """A reminder and the fixed owner of its list."""

    owner: staff.StaffId
    item: OutstandingItem


@dataclass(frozen=True)
class NoTitleMatch:
    """The requested title does not identify an existing item."""


type OpenItemRecord = QuestionRecord | StoredReminder
type QuestionMutation = Literal["answer", "withdraw", "mark-important", "reply", "followup"]
type QuestionAction = QuestionMutation | Literal["questions"]


def open_item_key(record: OpenItemRecord) -> str:
    if isinstance(record, StoredReminder):
        identity = hashlib.sha256(json.dumps([record.item["since"], record.item["text"]]).encode()).hexdigest()
        return f"reminder/{record.owner}/{identity}"
    if "review_submission" in record.item:
        details = new_item_dialog.read_submission(record.item["review_submission"])
        return new_item_dialog.submission_key(new_item_dialog.SubmissionKind.QUESTION, record.owner,
                                             record.item.get("review_id", ""), details.request_id)
    identity = _numbered_question_id(record)
    return f"question/{record.owner}/{identity}" if identity else ""


def open_question_items(path: Path, document: Path | staff.StaffRow | None,
                        identities: QuestionStaff) -> list[OpenItemRecord]:
    """Read open items and sent Questions in earlier native folders."""
    owner = staff.StaffId(path.stem)
    try:
        items: list[OpenItemRecord] = [StoredReminder(owner, item) for item in stored_entries(path)]
        if document is not None:
            items.extend(question_records_for_document(document, identities, statuses=("open",)))
        else:
            paths = sorted(_known_question_paths(owner))
            items.extend(selected_question_records(paths, ("open",), None, owner=owner))
        return items
    except (RegistrationFailure, InputError) as error:
        raise QuestionStoreUnreadable(str(error)) from error


def _question_lookup_title(text: str) -> str:
    return text.strip()


def resolve_question_title(words: str, records: list[OpenItemRecord], action: QuestionAction, *,
                           partial: bool = False, history: Sequence[AnsweredItem] = ()
                           ) -> OpenItemRecord | AnsweredItem | NoTitleMatch:
    """Resolve one title before checking what the selected item permits."""
    wanted = _question_lookup_title(words)

    def contains(item: OutstandingItem | AnsweredItem) -> bool:
        return bool(wanted) and (wanted in item["text"] or wanted in item.get("question", ""))

    matches: Sequence[OpenItemRecord | AnsweredItem] = (
        [record for record in records if record.item["text"] == wanted]
        or [item for item in history if item["text"] == wanted]
        or [record for record in records if partial and contains(record.item)]
        or [item for item in history if contains(item)]
    )
    if not matches:
        return NoTitleMatch()
    if len(matches) == 1:
        return matches[0]
    message = f"{len(matches)} open items match {wanted!r}"
    keys = [key for record in matches if not isinstance(record, dict) and (key := open_item_key(record))]
    legacy = [f"Legacy Question {record.item['text']!r} at {record.path}"
              for record in matches if isinstance(record, QuestionRecord) and not _numbered_question_id(record)]
    if keys:
        message += ". Matching keys: " + ", ".join(keys)
    if legacy:
        message += ". " + ". ".join(legacy)
    if not keys and not legacy:
        message += "; name one by its text"
    raise RegistrationFailure(action, message)


@contextmanager
def select_question(production: QuestionScope, selector: str | ByQuestionKey, action: QuestionMutation,
                    identities: QuestionStaff, *, only_open: bool = False
                    ) -> Generator[OpenItemRecord | AnsweredItem]:
    """Resolve one item in the command's scope and retain its native identity."""
    own = outstanding_path(production)
    local_only = only_open or action == "followup"
    names = [production.name] if local_only else identities.names(production.name, below=True)
    paths = {name: own if name == production.name else outstanding_file(name, identities=identities) for name in names}
    if isinstance(selector, ByQuestionKey) and selector.key.startswith(new_item_dialog.KEY_PREFIX):
        scoped = new_item_dialog.read_submission_key(selector.key)
        if scoped.kind != new_item_dialog.SubmissionKind.QUESTION:
            raise RegistrationFailure(action, "This sent Question is outside the selected production.")
        lookup = cast(Callable[[new_item_dialog.ScopedSubmissionKey, staff.StaffSnapshot], AbstractContextManager[Path]],
                      import_module("scripts.review_links.review_submissions").sent_question_path)
        with lookup(scoped, identities.record) as path:
            # TEMPORARY: removed in List 2973 phase 4
            current = read_review_question(path)
            if current.owner not in {item_path.stem for item_path in paths.values()}:
                raise RegistrationFailure(action, "This sent Question is outside the selected production.")
            yield current
        return

    records: list[OpenItemRecord] = []
    history: list[AnsweredItem] = []
    for name, path in paths.items():
        row = identities.record.by_id(staff.StaffId(path.stem))
        if path == own:
            document = question_source(production)
        elif row is not None and isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
            document = row.doc.path
        else:
            document = None
        if isinstance(selector, ByQuestionKey) and selector.key.startswith("question/"):
            owner, _, identity = selector.key.removeprefix("question/").partition("/")
            if owner == path.stem and QuestionId.parse(identity) is not None:
                location = question_folder(document, identities) if document is not None else None
                folders = (location.path,) if isinstance(location, QuestionFolder) else ()
                found = _find_question(staff.StaffId(owner), identity, action, *folders,
                                       document=document if isinstance(document, Path) else None)
                if found is not None and found.status == "open" and "review_submission" not in found.item:
                    yield found
                    return
            continue
        records.extend(open_question_items(path, document, identities))
        if action == "answer" and not only_open and isinstance(selector, str):
            for item in answered_items(path, datetime.now(production.zone)):
                item["name"] = name
                history.append(item)

    if isinstance(selector, ByQuestionKey):
        candidates = [record for record in records if open_item_key(record) == selector.key]
        if len(candidates) != 1:
            raise RegistrationFailure(action, f"The key {selector.key!r} does not select one open item in this production.")
        yield candidates[0]
        return
    selected = resolve_question_title(selector, records, action, history=history,
                                      partial=action == "mark-important" or action == "answer" and not only_open)
    if isinstance(selected, NoTitleMatch):
        if action == "reply":
            raise RegistrationFailure(action, f"0 questions with a follow-up match {selector.strip()!r}; name one by its exact text")
        if action == "followup":
            raise RegistrationFailure(action, f"{selector}: no open question with this text in {production.name}")
        match_text = "exact text" if action == "withdraw" else "text"
        raise RegistrationFailure(action, f"0 open items match {selector.strip()!r}; name one by its {match_text}")
    yield selected


def _question_request_id(record: QuestionRecord) -> str:
    if "review_submission" in record.item:
        return new_item_dialog.read_submission(record.item["review_submission"]).request_id
    return ""


def _find_question(owner: staff.StaffId, identity: str, action: QuestionAction, *folders: Path,
                   request_id: str = "", document: Path | None = None) -> QuestionRecord | None:
    paths = _known_question_paths(owner, *folders, document=document, strict=True)
    issues = [fields for fields, number in _question_ids(owner, paths) if number == identity]
    found = [record for record in _question_records(issues, legacy_owner=owner) if _question_request_id(record) == request_id]
    found = _prefer_registered_questions(found)
    if len(found) > 1:
        raise RegistrationFailure(action, f"{owner}/{identity}: more than one Question has this ID")
    return found[0] if found else None


def _current_question(record: QuestionRecord, action: QuestionAction) -> QuestionRecord:
    identity = _numbered_question_id(record)
    if not identity:
        return _current_legacy_question(record)
    folders = () if list_question_path(record.path) else (record.path.parent,)
    current = _find_question(record.owner, identity, action, *folders, request_id=_question_request_id(record))
    if current is None:
        raise RegistrationFailure(action, f"{record.owner}/{identity}: no longer open")
    return current


def current_open_question(record: QuestionRecord, action: QuestionAction) -> QuestionRecord:
    """Find the selected ID again under the owner's lock."""
    current = _current_question(record, action)
    if current.status != "open":
        raise RegistrationFailure(action, f"{record.owner}/{_numbered_question_id(current) or current.path.name}: no longer open")
    return current


def write_selected_item(selected: OpenItemRecord, production: QuestionScope, action: QuestionAction,
                        change: Callable[[OutstandingItem, datetime], None], *, close: bool = False,
                        history: Callable[[Path, OutstandingItem, datetime], None] | None = None,
                        closed_by: str = "", protect_followup: bool = False, answer_words: str = "") -> OutstandingItem:
    """Write one selected Question or reminder under its owner's lock."""
    return _write_selected_item(selected, production.zone, action, change, close=close, history=history,
                                closed_by=closed_by, protect_followup=protect_followup, answer_words=answer_words)


def _write_selected_item(selected: OpenItemRecord, zone: ZoneInfo, action: QuestionAction,
                         change: Callable[[OutstandingItem, datetime], None], *, close: bool,
                         history: Callable[[Path, OutstandingItem, datetime], None] | None,
                         closed_by: str = "", protect_followup: bool = False, answer_words: str = "") -> OutstandingItem:
    path = state_root() / "outstanding" / f"{selected.owner}.json"
    suffix = ".answered.jsonl" if action == "answer" else ".history.jsonl"
    retained_history = (nullcontext() if history is None
                        else record_store.keep_file_on_error(path.with_suffix(suffix)))
    with outstanding_lock(path), retained_history:
        now = datetime.now(zone)
        if isinstance(selected, QuestionRecord):
            followup_check: AbstractContextManager[Callable[[QuestionRecord], str] | None] = nullcontext(None)
            if protect_followup and not list_question_path(selected.path):
                locked_followup = cast(Callable[[str], AbstractContextManager[Callable[[QuestionRecord], str]]],
                                       import_module("scripts.production.the_list").locked_staff_question_followup_check)
                followup_check = locked_followup(f"question/{selected.owner}/{selected.path.name}")
            with followup_check as check_followup, _question_number_lock(selected.owner):
                current = current_open_question(selected, action)
                if check_followup is not None and (reason := check_followup(current)):
                    raise RegistrationFailure(action, reason)
                change(current.item, now)
                if close and closed_by:
                    current.item["closed_by"] = closed_by
                save_history = None if history is None else lambda: history(path, current.item, now)
                saved = replace(current, status="closed" if close else current.status,
                                guard_action=action if protect_followup else None, answer_words=answer_words,
                                closing_action=action if close else None, delivery_id=selected.delivery_id)
                # TEMPORARY: removed in List 2973 phase 2
                _ = _publish_question(saved, record_history=save_history)
            if action in ("answer", "withdraw"):
                _file_list_exchange(saved, staff.snapshot())
            return current.item

        entries = legacy_entries(path)
        key = open_item_key(selected)
        indices = [index for index, item in enumerate(entries)
                   if "question" not in item and open_item_key(StoredReminder(selected.owner, item)) == key]
        if len(indices) != 1:
            raise RegistrationFailure(action, f"{selected.item['text']}: no longer open")
        index = indices[0]
        item = entries[index]
        change(item, now)
        if close:
            del entries[index]
        text = json.dumps(entries) + "\n"
        with record_store.keep_file_on_error(path):
            if history is not None:
                history(path, item, now)
            if path.read_text(encoding="utf-8") != text:
                write_text_atomic(path, text)
        return item


_NO_QUESTION_RELAY = AnswerRelay("", NoAnswerRelay())


@dataclass(frozen=True)
class FollowupToAsker:
    """Use the question's relay to select the recipient."""


_FOLLOWUP_TO_ASKER = FollowupToAsker()


def act_on_question(production: QuestionScope, selector: str | ByQuestionKey, action: QuestionMutation,
                    identities: QuestionStaff, *, words: str = "", only_open: bool = False,
                    adopt: bool = False, followup_recipient: staff.StaffId | FollowupToAsker = _FOLLOWUP_TO_ASKER,
                    from_review: bool = False, closer_name: str | None = None
                    ) -> AnswerRelay:
    """Apply an action only after resolving and checking its selected item."""
    with select_question(production, selector, action, identities, only_open=only_open) as selected:
        if isinstance(selected, QuestionRecord) and "review_submission" in selected.item:
            if action == "reply":
                raise RegistrationFailure(action, "Use the scoped reply for the sent Question from Review.")
            if action not in ("answer", "mark-important"):
                raise RegistrationFailure(action, "This command cannot change a sent Question. Use Review.")
            scope = production if selected.owner == production.owner.id else question_scope(selected.owner, identities.record)
            closer = "nate" if from_review else production.owner.name if closer_name is None else closer_name
            review_sent_question(selected, scope, "read" if action == "answer" else "mark-important", "", read_by=closer)
            report(action, "ok", f"Marked {open_item_key(selected)} {'read' if action == 'answer' else 'important'}.")
            return _NO_QUESTION_RELAY

        def adopt_state() -> None:
            if adopt and isinstance(production, Production):
                for line in adopt_moved_state(production, record=identities.record):
                    report("state-dir", "ok", line)

        if isinstance(selected, dict):
            adopt_state()
            replay_answer(production, selected, identities)
            return answer_relay(production, selected["name"], question_asker(
                selected, AskerNotRecorded("asked_by not recorded in answered record"), identities), identities)

        row = identities.record.by_id(selected.owner)
        name = row.name if row is not None else str(selected.owner)
        title = selected.item["text"]

        def record_asker(item: OutstandingItem) -> None:
            if isinstance(selected, QuestionRecord):
                scope = production if selected.owner == production.owner.id else question_scope(selected.owner, identities.record)
                item["asked_by"] = question_member(scope, item, identities).id

        closed_by = "nate" if from_review else production.owner.name if closer_name is None else closer_name
        if action == "withdraw":
            _withdraw_selected_item(selected, production.zone, record_asker, closed_by=closed_by)
            adopt_state()
            report(action, "ok", f"{name}: {title}")
            return _NO_QUESTION_RELAY
        if action in ("reply", "followup") and not isinstance(selected, QuestionRecord):
            raise RegistrationFailure(action, f"{title}: the selected item is a reminder")
        if action == "reply":
            assert isinstance(selected, QuestionRecord)
            reply_record(selected, words, name, identities=identities)
            adopt_state()
            return _NO_QUESTION_RELAY

        followup_relay = _NO_QUESTION_RELAY

        def change(item: OutstandingItem, now: datetime) -> None:
            nonlocal followup_relay
            match action:
                case "answer":
                    record_asker(item)
                    if "permission_refusals" in item:
                        item["answered_at"] = now.astimezone(timezone.utc).isoformat()
                case "mark-important":
                    mark_item_important(item, now)
                case "followup":
                    if "followup" in item:
                        raise RegistrationFailure(action, f"{title}: a follow-up already waits for the asker's reply")
                    if isinstance(followup_recipient, str):
                        followup_relay = AnswerRelay("", followup_recipient)
                    else:
                        followup_relay = answer_relay(
                            production, name, question_asker(item, OpenItemWithoutAsker(), identities), identities)
                    recipient = followup_relay.recipient_or_owner(selected.owner)
                    item["followup"] = PendingFollowup(text=words.strip(), sent=now.astimezone(timezone.utc).isoformat(timespec="minutes"),
                                                       recipient=recipient)
                    item["waiting_why"] = review_events.require_waiting_why(words)

        close = action == "answer"
        updated = write_selected_item(selected, production, action, change, close=close,
                                      history=(lambda path, item, now: record_answer(path, name, item, now))
                                      if close else None, closed_by=closed_by,
                                      protect_followup=close and not from_review)
        adopt_state()
        if action == "followup":
            return followup_relay
        if action == "answer":
            relay = (question_relay(replace(selected, item=updated), production, identities)
                     if isinstance(selected, QuestionRecord) and "permission_refusals" in updated else
                     answer_relay(production, name, question_asker(updated, OpenItemWithoutAsker(), identities), identities))
            print(relay.line)
            report(action, "ok", f"{name}: {title}")
            return relay
        report(action, "ok", title if action == "mark-important" else f"{name}: {title}")
        return _NO_QUESTION_RELAY


def mark_item_important(item: OutstandingItem, now: datetime) -> None:
    for field in ("urgency", "due", "marked"):
        _ = item.pop(field, None)
    store_ranking(item, Ranking(urgency.mark(now.replace(tzinfo=None))))


def answer(production: QuestionScope, words: str | ByQuestionKey, *, identities: QuestionStaff | None = None,
           only_open: bool = False, from_review: bool = False) -> AnswerRelay:
    """Answer the selected item and resolve its asker's current staff row."""
    identities = identities if identities is not None else QuestionStaff.read()
    return act_on_question(production, words, "answer", identities, only_open=only_open, from_review=from_review)


def withdraw(production: QuestionScope, words: str | ByQuestionKey, *, identities: QuestionStaff | None = None) -> None:
    """Remove one selected item without an answer or relay."""
    identities = identities if identities is not None else QuestionStaff.read()
    _ = act_on_question(production, words, "withdraw", identities)


def _withdraw_selected_item(selected: OpenItemRecord, zone: ZoneInfo,
                            record_asker: Callable[[OutstandingItem], None], *, closed_by: str) -> None:
    def withdraw_item(item: OutstandingItem, _now: datetime) -> None:
        record_asker(item)
        if "permission_refusals" in item:
            item["permission_refusal_withdrawn"] = True

    def history(path: Path, item: OutstandingItem, now: datetime) -> None:
        record_question_history(path, [item], now, withdrawn=True)

    _ = _write_selected_item(selected, zone, "withdraw", withdraw_item,
                             close=True, history=history, closed_by=closed_by, protect_followup=True)


class NoCloserName(Enum):
    ABSENT = "no closer name saved"


@dataclass(frozen=True)
class ListQuestionWithdrawal:
    destination: list_destination.ListDestination
    caller: staff.StaffId
    source: str
    words: str
    closed_at: datetime
    list_state: WithdrawalListState
    closer_name: str | NoCloserName = NoCloserName.ABSENT
    from_legacy_withdrawal: bool = False


class NoListQuestionWithdrawal(Enum):
    ABSENT = "no List close saved on the source"


class MissingStaffQuestion(Enum):
    ABSENT = "no staff question with this source key"


# TEMPORARY: removed in List 2973 phase 4
def read_filed_staff_question(owner: staff.StaffId, filename: str, members: staff.StaffSnapshot, *,
                              use_default_on_folder_error: bool = False
                              ) -> QuestionRecord | MissingStaffQuestion:
    """Find the source question by its filing key."""
    document = record_store.local_document(members.by_id(owner))
    try:
        folders = record_store.known_folders(record_store.RecordKind.QUESTION, owner, document=document, strict=True)
    except (OSError, ValueError, TypeError):
        if not use_default_on_folder_error:
            raise
        folders = (record_store.default_question_folder(owner),)
    candidates = dict.fromkeys(_matching_question_paths(folders, lambda name: name == filename))
    candidates.update(dict.fromkeys(path for path in list_question_paths(owner) if path.name == filename or (filename.startswith("Q") and _list_issue(path).value("source_name") == filename)))
    paths = [path for path in candidates if stat.S_ISREG(path.stat().st_mode)]
    records = selected_question_records(paths, (), None, owner=owner, strict=True)
    if len(records) > 1:
        raise ValueError(f"Cannot find one source question for {owner}/{filename}.")
    if records:
        record = records[0]
        return record if "review_submission" not in record.item else MissingStaffQuestion.ABSENT
    return MissingStaffQuestion.ABSENT


def is_refusal_question_file(filename: str) -> bool:
    return re.fullmatch(r"question-[A-Za-z0-9][A-Za-z0-9_.-]*-refusal-(?:[a-f0-9]{32}|[a-f0-9]{64})\.md", filename) is not None


@contextmanager
def filed_staff_question_lock(owner: staff.StaffId, filename: str) -> Generator[None]:
    """Lock the source owner before changing a filed question."""
    lock = (wrap_question_locks(owner) if is_refusal_question_file(filename)
            else outstanding_lock(outstanding_path_for_owner(owner)))
    with lock:
        yield


def list_question_withdrawal(record: QuestionRecord) -> ListQuestionWithdrawal | NoListQuestionWithdrawal:
    if "list_withdrawal" not in record.item:
        return NoListQuestionWithdrawal.ABSENT
    fields = cast(dict[str, object], cast(object, record.item["list_withdrawal"]))
    match fields:
        case {"destination": str(address), "caller": str(caller), "source": str(source),
              "words": str(words), "closed_at": str(stamp)} if record.status == "closed" and caller and words.strip():
            moment = datetime.fromisoformat(stamp)
            if moment.utcoffset() is not None:
                try:
                    list_state = WithdrawalListState(cast(str, fields.get("list_state", WithdrawalListState.CHECK_LOG)))
                except ValueError as error:
                    raise ValueError(f"{record.path}: invalid List withdrawal state") from error
                closer_name = fields.get("closer_name", NoCloserName.ABSENT)
                legacy = fields.get("from_legacy_withdrawal", False)
                if ((closer_name is not NoCloserName.ABSENT
                        and (not isinstance(closer_name, str) or not closer_name.strip()
                             or closer_name.splitlines() != [closer_name]))
                        or not isinstance(legacy, bool)):
                    raise ValueError(f"{record.path}: invalid List withdrawal")
                return ListQuestionWithdrawal(list_destination.ListDestination.decode(address), staff.StaffId(caller),
                                              source, words, moment, list_state, closer_name, legacy)
        case _:
            pass
    raise ValueError(f"{record.path}: invalid List withdrawal")


def save_list_question_withdrawal(record: QuestionRecord, withdrawal: ListQuestionWithdrawal, *,
                                  replaces: ListQuestionWithdrawal | None = None) -> QuestionRecord:
    """Publish the withdrawal before filing. The caller holds the owner's lock."""
    with _question_number_lock(record.owner):
        if record.status == "closed":
            current = _current_question(record, "withdraw")
            expected = NoListQuestionWithdrawal.ABSENT if replaces is None else replaces
            if current.status != "closed" or list_question_withdrawal(current) != expected:
                raise RegistrationFailure("withdraw", "The source question changed. Try the close again.")
        else:
            current = current_open_question(record, "withdraw")
        item = current.item.copy()
        fields = ListQuestionWithdrawalFields(
            destination=withdrawal.destination.encode(), caller=withdrawal.caller, source=withdrawal.source,
            words=withdrawal.words, closed_at=withdrawal.closed_at.isoformat(), list_state=withdrawal.list_state)
        if isinstance(withdrawal.closer_name, str):
            fields["closer_name"] = withdrawal.closer_name
        if withdrawal.from_legacy_withdrawal:
            fields["from_legacy_withdrawal"] = True
        item["list_withdrawal"] = fields
        item["closed_by"] = withdrawal.source
        saved = replace(current, item=item, status="closed")
        if list_question_path(current.path) or list_settings.is_moved(list_settings.Family.QUESTIONS):
            # The caller saves the withdrawal with the close under the List lock.
            return saved
        if current.status == "closed":
            text = current.path.read_text(encoding="utf-8", newline="")
            # TEMPORARY: removed in List 2973 phase 2
            _write_question_text(saved, _registration_text(current, item, text), closed=[])
        else:
            path = outstanding_path_for_owner(current.owner)
            with record_store.keep_file_on_error(path.with_suffix(".history.jsonl")):
                # TEMPORARY: removed in List 2973 phase 2
                _ = _publish_question(saved, record_history=lambda: record_question_history(
                    path, [item], withdrawal.closed_at, withdrawn=True))
        return saved


def followup(production: QuestionScope, text: str | ByQuestionKey, words: str, *,
             identities: QuestionStaff | None = None,
             recipient: staff.StaffId | FollowupToAsker = _FOLLOWUP_TO_ASKER) -> AnswerRelay:
    """Send the asker a follow-up and record that the Question waits for a reply."""
    if not words.strip():
        raise RegistrationFailure("followup", "the follow-up is empty")
    identities = identities if identities is not None else QuestionStaff.read()
    return act_on_question(production, text, "followup", identities, words=words, followup_recipient=recipient)


def set_waiting_why(record: QuestionRecord, text: str) -> None:
    from scripts.review_links.review_events import require_waiting_why
    reason = require_waiting_why(text)
    with outstanding_lock(state_root() / "outstanding" / (record.owner + ".json")):
        # TEMPORARY: List 2973 phase 4 removes old Question reads.
        current = read_question_record(record.path, record.owner)
        if current.status != "open" or "followup" not in current.item:
            raise RegistrationFailure("waiting-why", "The item is not Waiting.")
        current.item["waiting_why"] = reason
        # TEMPORARY: removed in List 2973 phase 2
        write_question_record(current)


def _reply_text(text: str) -> str:
    return text.strip()


def answer_followup(entry: OutstandingItem, text: str, *, review_unavailable: str | None = None) -> None:
    """Move one pending follow-up into its answered exchanges."""
    pending = entry.pop("followup", None)
    if pending is None:
        raise RegistrationFailure("reply", f"{entry['text']}: no follow-up waits for a reply")
    exchange = FollowupExchange(followup=pending["text"], reply=_reply_text(text))
    if review_unavailable is not None:
        exchange["review_unavailable"] = review_unavailable
    entry["followups"] = [*entry.get("followups", []), exchange]


def record_followup_reply(entry: OutstandingItem, words: str, who: str, *,
                          review_unavailable: str | None = None) -> None:
    """Save the reply and its log position together."""
    events = review_events.decode(entry.get("review_log", ""))
    exchange = len(entry.get("followups", []))
    answer_followup(entry, words, review_unavailable=review_unavailable)
    entry.setdefault("reply_log_positions", {})[str(exchange)] = len(events)
    event = review_events.ReviewLog(datetime.now(timezone.utc), who, "Answer: " + _reply_text(words))
    entry["answered_at"] = event.time.isoformat()
    entry["review_log"] = review_events.encode((*events, event))


def review_sent_question(record: QuestionRecord, scope: QuestionScope,
                         action: Literal["answer", "feedback", "question", "read", "mark-important"], words: str,
                         new_reply_proof: reply_tokens.ReplyTokenProof | reply_tokens.MintReplyProof
                         = reply_tokens.MINT_REPLY_PROOF, *, read_by: str = "nate", superseded: str = "") -> None:
    """Apply the user's action to the exact sent question under its locks."""
    with outstanding_lock(outstanding_path(scope)), _question_number_lock(record.owner):
        current = current_open_question(record, "mark-important" if action == "mark-important" else "answer")
        if action == "read" and "followup" in current.item:
            raise RegistrationFailure(action, "The recipient still needs to reply.")
        now = datetime.now(scope.zone)
        if action == "mark-important":
            mark_item_important(current.item, now)
            # TEMPORARY: removed in List 2973 phase 2
            write_question_record(current)
            return
        now = now.astimezone(timezone.utc)
        pending = current.item.pop("followup", None)
        events = review_events.decode(current.item.get("review_log", ""))
        if superseded:
            events = review_events.append(events, review_events.ReviewLog(now, "nate", superseded))
        if pending is not None:
            events = review_events.append(events, review_events.ReviewLog(now, "nate", "Superseded followup: " + pending["text"]))
        if action == "question":
            current.item["followup"] = PendingFollowup(text=words, sent=now.isoformat(timespec="minutes"),
                                                       recipient=record.owner)
            current.item["waiting_why"] = review_events.require_waiting_why(words)
        else:
            current = replace(current, status="closed")
        label = "feedback sent" if action == "feedback" else action
        event = (review_events.ReviewLog(now, read_by, "Marked read") if action == "read"
                 else review_events.ReviewLog(now, "nate", label + ": " + words))
        current.item["review_log"] = review_events.encode(review_events.append(events, event))
        if action == "question":
            proof = new_reply_proof if isinstance(new_reply_proof, reply_tokens.ReplyTokenProof) else reply_tokens.mint()
            fields = current.item.get("review_submission", {})
            details = new_item_dialog.read_submission(fields)
            wait = details.next_reply_wait(current.item.get("review_id", ""), proof)
            current.item["review_submission"] = {**fields, "reply_wait_revision": wait.reply_wait_revision}
            current = replace(current, supersedes=current.pending_id)
        # TEMPORARY: removed in List 2973 phase 2
        write_question_record(current)


def _submission_reply_target(path: Path, key: new_item_dialog.ScopedSubmissionKey, words: str, token: str,
                             owner: staff.StaffId) -> tuple[QuestionRecord, bool]:
    # TEMPORARY: removed in List 2973 phase 4
    current = read_review_question(path, owner)
    details = review_submission(current)
    if current.owner != owner or current.item.get("review_id") != key.item_id or details.request_id != key.request_id:
        raise record_store.SubmissionError("The selected Question changed.")
    new_item_dialog.require_reply_token(details, token)
    exchanges = current.item.get("followups", [])
    # List 2495: a repeat of words that saved in a rewritten form matches that saved form.
    saved = console_text.saved_form(words, reply_review_key(current, key.request_id))
    repeated = current.status == "open" and "followup" not in current.item and bool(
        exchanges and exchanges[-1]["reply"] == saved)
    if not repeated and not pending_review_reply(current):
        raise record_store.SubmissionError("This item no longer accepts this reply.")
    return current, repeated


def reply_to_submission(path: Path, key: new_item_dialog.ScopedSubmissionKey, words: str, token: str, *,
                        owner: staff.StaffId) -> bool:
    """Review and save a reply to a question sent by the user."""
    return prepare_submission_reply(path, key, words, token, owner=owner)()


class _SaveSourceReply(Protocol):
    def __call__(self, record: QuestionRecord, members: staff.StaffSnapshot, *,
                 words: str, question_id: str, prompt: str) -> bool | None: ...


def _save_list_reply(record: QuestionRecord, members: staff.StaffSnapshot, *,
                     words: str, question_id: str, prompt: str) -> bool | None:
    save = cast(_SaveSourceReply, import_module("scripts.review_links.answer_sources").save_source_reply)
    result = save(record, members, words=words, question_id=question_id, prompt=prompt)
    if result is None and list_question_path(record.path):
        raise RegistrationFailure("reply", "Cannot select one open List question.")
    return result


def prepare_submission_reply(path: Path, key: new_item_dialog.ScopedSubmissionKey, words: str, token: str, *,
                             owner: staff.StaffId) -> Callable[[], bool]:
    """Review the reply and return a function that checks and saves it."""
    words = _reply_text(words)
    selected, repeated = _submission_reply_target(path, key, words, token, owner)
    review_key = reply_review_key(selected, key.request_id)
    settled = (console_text.Settled(words) if repeated
               else review_console_reply(selected, words, key.request_id, key=review_key))

    def save() -> bool:
        with (outstanding_lock(state_root() / "outstanding" / (owner + ".json")),
              _question_number_lock(owner)):
            current, same_answer = _submission_reply_target(path, key, words, token, owner)
            if same_answer:
                return False
            if current != selected:
                raise record_store.SubmissionError("The selected Question changed.")
            if (followup := current.item.get("followup")) is not None:
                saved_reply = _save_list_reply(replace(current, reply_unavailable=settled.unavailable or ""),
                                               staff.snapshot(), words=settled.words,
                                               question_id=current.pending_id or key.request_id, prompt=followup["text"])
                if saved_reply is not None:
                    console_text.clear_refusal(review_key)
                    return saved_reply
            record_followup_reply(current.item, settled.words, current.owner, review_unavailable=settled.unavailable)
            # TEMPORARY: removed in List 2973 phase 2
            write_question_record(current)
            console_text.clear_refusal(review_key)
            return True

    return save


def _native_reply_target(record: QuestionRecord, text: str, question_id: str
                         ) -> tuple[QuestionRecord, delivery_state.NoQuestion | delivery_state.OpenQuestion |
                                    delivery_state.AnsweredQuestion]:
    identity = _numbered_question_id(record)
    if identity:
        # TEMPORARY: removed in List 2973 phase 4
        current = read_question_record(record.path, record.owner)
        if current.owner != record.owner or _numbered_question_id(current) != identity:
            raise RegistrationFailure("reply", f"{record.path}: The selected Question changed.")
    else:
        current = _current_legacy_question(record)
    if current.status != "open":
        raise RegistrationFailure("reply", f"{record.owner}/{identity or record.path.name}: no longer open")
    delivery = change_routing.delivery_path(change_routing.review_root(), current.path, current.path.stem)
    if "review_submission" in current.item:
        raise RegistrationFailure("reply", "Use the scoped reply from the Review item.")
    exchange = change_routing.delivery_slots(delivery).question
    if question_id and list_question_path(current.path):
        conversation = list_records.load_question_item(current.path).conversation
        if conversation is None:
            raise RegistrationFailure("reply", "The selected Question changed.")
        ask = next((message for message in conversation.messages
                    if message.action is list_exchange.ConversationAction.ASK and message.recipient is not None
                    and question_id in (message.id, message.source_slot) and message.id not in conversation.cancelled), None)
        if ask is None or ask.id in conversation.replies():
            raise RegistrationFailure("reply", "The selected Question is not open.")
        current.item["followup"] = PendingFollowup(text=ask.words, sent="")
        return current, delivery_state.NoQuestion()
    if question_id or isinstance(exchange, delivery_state.OpenQuestion):
        saved = console_text.saved_form(text.strip(), reply_review_key(current, question_id))
        _ = delivery_state.question_exchange_for_reply(exchange, question_id, saved)
    if "followup" not in current.item:
        raise RegistrationFailure("reply", f"{current.item['text']}: no open follow-up waits for a reply")
    return current, exchange


def _repeated_native_reply(record: QuestionRecord, text: str, question_id: str) -> bool:
    """Check the selected Ask or the replies since the latest Ask for a repeat."""
    identity = _numbered_question_id(record)
    try:
        # TEMPORARY: removed in List 2973 phase 4
        current = read_question_record(record.path, record.owner) if identity else _current_legacy_question(record)
    except (RegistrationFailure, OSError):
        return False
    exchanges = current.item.get("followups", [])
    if current.status != "open" or not exchanges:
        return False
    if list_question_path(current.path):
        conversation = list_records.load_question_item(current.path).conversation
        if conversation is None:
            return False
        saved = console_text.saved_form(text.strip(), reply_review_key(current, question_id))
        asks = {ask.id for ask in conversation.messages
                if ask.action is list_exchange.ConversationAction.ASK and ask.recipient is not None
                and ask.id not in conversation.cancelled
                and (not question_id or question_id in (ask.id, ask.source_slot))}
        replies = conversation.replies()
        matches: set[str] = set()
        for message in reversed(conversation.messages):
            # A new Ask permits the same words again. Read marks do not start a new Ask.
            if not question_id and message.id in asks:
                break
            if message.reply_to in asks and replies.get(message.reply_to) == message and message.words == saved:
                matches.add(message.reply_to)
        if len(matches) > 1:
            raise RegistrationFailure("reply", "More than one Ask has this reply. Give the Ask ID.")
        return bool(matches)
    elif "followup" in current.item:
        return False
    return exchanges[-1]["reply"] == console_text.saved_form(text.strip(), reply_review_key(current, question_id))


def reply_record(record: QuestionRecord, text: str, who: str, *, identities: QuestionStaff, question_id: str = '') -> None:
    """Review and save the reply to the selected question."""
    prepare_reply_record(record, text, who, identities=identities, question_id=question_id)()


def prepare_reply_record(record: QuestionRecord, text: str, who: str, *,
                         identities: QuestionStaff, question_id: str = '') -> Callable[[], None]:
    """Review the reply and return a function that checks and saves it."""
    text = _reply_text(text)
    if not text:
        raise RegistrationFailure("reply", "the reply is empty")
    scope = question_scope(record.owner, identities.record)
    if _repeated_native_reply(record, text, question_id):
        # List 2495: a repeat with the same original words is a success with no second save.
        return lambda: report("reply", "ok", f"{scope.name}: {record.item['text']}: the reply is already saved")
    selected, exchange = _native_reply_target(record, text, question_id)
    review_key = reply_review_key(selected, question_id)
    settled = review_console_reply(selected, text, question_id, key=review_key)

    def save() -> None:
        with outstanding_lock(outstanding_path(scope)), _question_number_lock(record.owner):
            current, current_exchange = _native_reply_target(record, text, question_id)
            if (current, current_exchange) != (selected, exchange):
                raise RegistrationFailure("reply", "The selected Question changed.")
            if not isinstance(exchange, delivery_state.AnsweredQuestion) and (followup := current.item.get("followup")) is not None:
                identity = question_id or current.pending_id or staff_question_exchange_id(current.item)
                saved_reply = _save_list_reply(replace(current, reply_unavailable=settled.unavailable or ""),
                                               identities.record, words=settled.words,
                                               question_id=identity, prompt=followup["text"])
                if saved_reply is not None:
                    console_text.clear_refusal(review_key)
                    report("reply", "ok", f"{scope.name}: {current.item['text']}: the reply is saved")
                    return
            record_followup_reply(current.item, settled.words, who, review_unavailable=settled.unavailable)
            # TEMPORARY: removed in List 2973 phase 2
            _ = _publish_question(current, allow_unnumbered_reply=True)
        console_text.clear_refusal(review_key)
        _file_list_exchange(current, identities.record)
        report("reply", "ok", f"{scope.name}: {current.item['text']}: back on the open-questions list with the reply")

    return save


def reply(production: QuestionScope, words: str | ByQuestionKey, text: str, *,
          identities: QuestionStaff | None = None) -> None:
    """Record the asker's reply to the selected follow-up."""
    if not text.strip():
        raise RegistrationFailure("reply", "the reply is empty")
    identities = identities if identities is not None else QuestionStaff.read()
    _ = act_on_question(production, words, "reply", identities, words=text)


def state_block(production: Production, state: ShowrunnerState, timestamp: str) -> str:
    open_lines = ", ".join(item.reference_text if isinstance(item, SentOutstandingQuestion) else item.text
                           for item in read_open_items(outstanding_path(production), production=production))
    fields = (", ".join(state.merges_held), open_lines, "; ".join(state.owed))
    return production_log.format_state(f"### STATE {timestamp}", fields)


def append_log(production: Production, event: str, path: Path | None, before_compaction: bool, *,
               check_length: bool = False) -> None:
    timestamp = production_time(production, datetime.now(production.zone).isoformat())
    line = f"- {timestamp}: {event}"
    empty = not event.strip()
    if check_length:
        limit = conf.read_or_repository("production", missing_keys_from_repository=True).whole("log_event_max_chars")
        if empty or has_line_break(event) or len(line) > limit:
            raise RegistrationFailure("log", f"Use one line of at most {limit} characters for one event. "
                                      + "Include the time and the actor. The command adds the time.")
    elif empty or "\n" in event:
        raise RegistrationFailure("log", "event must be one nonempty line")
    state = judgment_state(path, "log")

    def refresh(count: int) -> str:
        return state_block(production, state, timestamp) if count % 10 == 0 or before_compaction else ""

    count, refreshed = production_log.append_lines(production.log, (line,), refresh_state=refresh)
    report("log", "ok", f"event {count}" + (" with STATE" if refreshed else ""))


def record_question_history(outstanding: Path, items: list[OutstandingItem], now: datetime, *, withdrawn: bool = False) -> None:
    """Retain two days of registrations, including questions that have closed."""
    history = outstanding.with_suffix(".history.jsonl")
    retained: list[QuestionRegistration] = []
    cutoff = now - timedelta(hours=48)
    if history.exists():
        for line in history.read_text(encoding="utf-8", newline="\n").split("\n"):
            try:
                value = cast(object, json.loads(line))
                if not isinstance(value, dict):
                    continue
                fields = cast(dict[str, object], value)
                stamp, text = fields.get("time"), fields.get("text")
                if not isinstance(stamp, str) or not isinstance(text, str):
                    continue
                dated = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if dated.tzinfo is not None and dated >= cutoff:
                    entry = QuestionRegistration(time=stamp, text=text)
                    for field in ("question", "reviewed", "withdrawn"):
                        content = fields.get(field)
                        if isinstance(content, str):
                            if field == "question":
                                entry["question"] = content
                            elif field == "reviewed":
                                entry["reviewed"] = content
                            else:
                                entry["withdrawn"] = content
                    retained.append(entry)
            except ValueError:
                continue
    for item in items:
        entry = next((entry for entry in retained if entry["text"] == item["text"]
                      and entry.get("question") == item.get("question")), None)
        if entry is None:
            entry = QuestionRegistration(time=now.isoformat(), text=item["text"])
            if "question" in item:
                entry["question"] = item["question"]
            if "reviewed" in item:
                entry["reviewed"] = item["reviewed"]
            retained.append(entry)
        if withdrawn:
            entry["withdrawn"] = now.isoformat()
    write_text_atomic(history, "".join(json.dumps(item) + "\n" for item in retained))


def store_ranking(entry: OutstandingItem, rank: Ranking) -> None:
    """Store only what is not normal: the level, its time, and the item this one comes after."""
    for key, value in urgency.fields(rank.urgency).items():
        if key == "urgency":
            entry["urgency"] = value
        elif key == "due":
            entry["due"] = value
        else:
            entry["marked"] = value
    if rank.follows:
        entry["follows"] = rank.follows


def keep_question_fields(entry: OutstandingItem, previous: Outstanding) -> None:
    if not isinstance(previous, OutstandingReminder):
        entry["question"] = previous.question
        if previous.asked_by:
            entry["asked_by"] = previous.asked_by
    if isinstance(previous, ReviewedOutstandingQuestion):
        entry["reviewed"] = previous.reviewed
    elif isinstance(previous, ReviewUnavailableOutstandingQuestion):
        entry["review_unavailable"] = previous.reason


def keep_layout_fields(entry: OutstandingItem, stored: OutstandingItem) -> None:
    """Keep the parts and follow-ups that a showrunner's list does not carry."""
    if "parts" in stored:
        entry["parts"] = stored["parts"]
    if "permission_refusals" in stored:
        entry["permission_refusals"] = stored["permission_refusals"]
    if "refusal_card" in stored:
        entry["refusal_card"] = stored["refusal_card"]
    if "followup" in stored:
        entry["followup"] = stored["followup"]
    if "followups" in stored:
        entry["followups"] = stored["followups"]
    if "reply_log_positions" in stored:
        entry["reply_log_positions"] = stored["reply_log_positions"]
    if "waiting_why" in stored:
        entry["waiting_why"] = stored["waiting_why"]
    if "review_id" in stored:
        entry["review_id"] = stored["review_id"]


class HeldRegistrationQuestion(NamedTuple):
    outcome: console_text.HeldDraft


class ReviewedQuestion(NamedTuple):
    text: str
    reviewed: str


class ReviewUnavailableQuestion(NamedTuple):
    text: str
    question: str
    reason: str


AcceptedQuestion = ReviewedQuestion | ReviewUnavailableQuestion


def _prepare_state_question_rewrite(draft: review.ConsoleDraft, original_title: str, *,
                                    occupied_titles: set[str], submitted_titles: Counter[str]) -> review.ConsoleDraft:
    checked = check_question_title(draft.title)
    if isinstance(checked, RefusedQuestionTitle):
        raise ValueError(checked.reason)
    _ = _state_question_text(draft.text)
    title = _question_lookup_title(draft.title)
    if title in occupied_titles or submitted_titles[title] > int(title == _question_lookup_title(original_title)):
        raise ValueError("The question title is already in use.")
    return draft


def review_open_question(key: review.QuestionKey, item: QuestionForReview, *,
                         prepare_rewrite: console_text.RewritePreparation, keep_title: bool = False
                         ) -> AcceptedQuestion | HeldRegistrationQuestion:
    # Import the reviewer only when the command files a full question.
    from scripts.console_text import check as console_text
    from scripts.notify import review

    outcome = console_text.check(item.question, "question", key=key, title=item.text,
                                 prepare_rewrite=prepare_rewrite, keep_title=keep_title)
    if isinstance(outcome, review.QuestionAccepted):
        return ReviewedQuestion(item.text, outcome.question)
    if isinstance(outcome, review.QuestionReviewUnavailable):
        return ReviewUnavailableQuestion(item.text, outcome.question, outcome.reason)
    return HeldRegistrationQuestion(outcome)


def question_review_details(outcome: review.QuestionAwaitingFacts | review.QuestionReviewFailed) -> console_text.ConsoleRefusal:
    from scripts.console_text import check as console_text

    hint = ("Put any path that Nate must type in the backticked command after `Run this command:`."
            if any(failure.rule == "omit-file-path" for failure in outcome.failures) else "")
    return console_text.format_console_refusal((outcome,), finding_hint=hint)


def reply_review_key(record: QuestionRecord, exchange: str) -> review.QuestionKey:
    """Use the saved review identity for a Question reply."""
    from scripts.notify import review

    item = open_item_key(record) or record.item["text"]
    return review.QuestionKey("reply", f"{record.owner}/{item}/{exchange}")


def review_console_reply(record: QuestionRecord, text: str, exchange: str, *,
                         key: review.QuestionKey | None = None) -> console_text.Settled:
    """Return the reply words to save. A failed draft saves in its simple form, never refused (List 2495)."""
    def prepare_rewrite(draft: review.ConsoleDraft) -> review.ConsoleDraft:
        prepared = _reply_text(new_item_answer.answer_text(draft.text, ""))
        if new_item_answer.numbers(prepared) != new_item_answer.numbers(text):
            raise ValueError("The rewrite changes the new item links.")
        return replace(draft, text=prepared)

    return console_text.settle(text, "reply", key=key or reply_review_key(record, exchange),
                               prepare_rewrite=prepare_rewrite)


def questions(production: Production, path: Path | None, *, identities: QuestionStaff | None = None) -> None:
    """Record what waits on the user and review each new question before the reply asks it."""
    state = judgment_state(path, "questions")
    outstanding = outstanding_path(production)
    if isinstance(state.outstanding, ReplaceOutstanding):
        with outstanding_lock(outstanding):
            replace_outstanding(production, outstanding, state.outstanding, identities=identities)
    if isinstance(state.reports, ReplaceReports):
        reports = reports_path(production.name, identities=identities)
        write_text_atomic(reports, json.dumps(list(state.reports.items)) + "\n")
    report("questions", "ok", "recorded")


def replace_outstanding(production: Production, outstanding: Path, replacement: ReplaceOutstanding, *,
                        identities: QuestionStaff | None = None) -> None:
    """Write the showrunner's new list; a question someone filed with `ask` leaves only through `answer`."""
    identities = identities if identities is not None else QuestionStaff.read()
    records = open_question_items(outstanding, production.doc, identities)
    for item in replacement.items:
        selected = resolve_question_title(item.text, records, "questions")
        if isinstance(selected, QuestionRecord) and "review_submission" in selected.item:
            raise RegistrationFailure("questions", "This command cannot change a sent Question. Use Review.")
    previous = {record.item["text"]: parse_outstanding_entries([record.item], outstanding)[0] for record in records
                if "review_submission" not in record.item}
    stored = {entry["text"]: entry for entry in open_entries(production, identities)}
    now = datetime.now(production.zone)
    since = now.strftime("%Y-%m-%dT%H:%M")
    entries: list[OutstandingItem] = []
    pending: list[tuple[review.QuestionKey, AcceptedQuestion]] = []
    held: list[tuple[str, console_text.ConsoleRefusal]] = []
    items_by_text: dict[str, OpenForUserItem] = {}
    for item in replacement.items:
        if item.text not in items_by_text:
            items_by_text[item.text] = item
    legacy = _legacy_questions_to_keep(production, outstanding, identities, ())
    occupied_titles = {_question_lookup_title(record.item["text"]) for record in records}
    occupied_titles.update(_question_lookup_title(entry["text"]) for entry in legacy)
    # Validate the selected entries before starting any review.
    for item in items_by_text.values():
        if item.text not in previous and isinstance(item, OpenQuestionWithoutText):
            raise RegistrationFailure("questions", f"{item.text}: a new question needs its full text in `question`")
    # Name stored title problems without blocking the replacement.
    refused: list[str] = []
    for text in items_by_text:
        checked = check_question_title(text)
        if isinstance(checked, RefusedQuestionTitle):
            if text in previous:
                report("questions", "reword", f"{text}: {checked.reason}")
            else:
                refused.append(f"{text}: {checked.reason}")
    if refused:
        raise RegistrationFailure("questions", "; ".join(refused))
    submitted_titles = Counter(_question_lookup_title(title) for title in items_by_text)
    for item in items_by_text.values():
        entry = OutstandingItem(since=previous[item.text].since.isoformat(timespec="minutes")
                                if item.text in previous else since, text=item.text)
        if item.after:
            entry["after"] = item.after
        old = previous[item.text].rank.urgency if item.text in previous else urgency.Urgency()
        store_ranking(entry, Ranking(urgency.keep_mark(item.rank.urgency, old, now.replace(tzinfo=None)),
                                     item.rank.follows))
        if item.text in previous:
            keep_question_fields(entry, previous[item.text])
            if item.text in stored:
                keep_layout_fields(entry, stored[item.text])
        elif isinstance(item, QuestionForReview):
            from scripts.notify import review

            entry["since"] = now.astimezone(timezone.utc).isoformat(timespec="minutes")
            key = review.QuestionKey(production.name, item.text)
            accepted = review_open_question(key, item,
                prepare_rewrite=lambda draft: _prepare_state_question_rewrite(
                    draft, item.text, occupied_titles=occupied_titles, submitted_titles=submitted_titles))
            if isinstance(accepted, ReviewedQuestion):
                entry["question"], entry["reviewed"] = item.question, accepted.reviewed
                pending.append((key, accepted))
            elif isinstance(accepted, ReviewUnavailableQuestion):
                entry["question"], entry["review_unavailable"] = item.question, accepted.reason
                pending.append((key, accepted))
            else:
                if isinstance(accepted.outcome, review.QuestionRewriteSuggested):
                    occupied_titles.add(_question_lookup_title(accepted.outcome.checked_rewrite.title))
                held.append((item.text, question_review_details(accepted.outcome)))
        entries.append(entry)
    if held:
        details = "; ".join(f"{title}: {refusal.findings}" for title, refusal in held)
        rewrites = "\n\n".join(refusal.rewrite_block for _, refusal in held if refusal.rewrite_block)
        raise RegistrationFailure("questions", "question held for review: " + details,
                                  rewrite_block=rewrites)
    for stored in open_entries(production, identities):
        asker = stored.get("asked_by", "")
        if asker and stored["text"] not in items_by_text:
            entries.append(stored)
            report("questions", "kept", f"{stored['text']}: asked by {asker}; it leaves only through `answer` or `withdraw`")
    added = [entry for entry in entries if entry["text"] not in previous]
    with record_store.keep_file_on_error(outstanding.with_suffix(".history.jsonl")):
        write_open_entries(production, entries, identities, last=tuple(entry for entry in added if "question" in entry),
                           before_list=lambda: record_question_history(outstanding, added, now))
    for key, item in pending:
        console_text.clear_refusal(key)
        accepted_text = item.reviewed if isinstance(item, ReviewedQuestion) else item.question
        print("reviewed question: " + accepted_text)


ASK_DESCRIPTION = "File a question for the user. Write its parts as ~/.claude/docs/question_template.md says."


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] in ("questions", "open", "next", "mark-important", "ask", "answer", "withdraw", "reply", "questions-table"):
        return staff.record_command(__file__, argv, _local_main)
    return _local_main(argv)


@admitted
def _local_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("prompt", "delivery"):
        delivery = commands.add_parser(action)
        _ = delivery.add_argument("--owner", required=True)
    for action in ("register", "time", "log", "log-compact", "questions", "open", "next", "mark-important",
                   "ask", "answer", "withdraw", "reply", "questions-table", "migrate-questions"):
        subcommand = commands.add_parser(action, description=ASK_DESCRIPTION if action == "ask" else None)
        _ = subcommand.add_argument("--production", type=str,
                                    required=action not in ("ask", "answer", "withdraw", "questions-table"))
        if action == "register":
            # Accepted and unused: a showrunner started before its name was looked up still passes it.
            _ = subcommand.add_argument("--session")
        elif action == "time":
            _ = subcommand.add_argument("stamp")
        elif action == "log":
            _ = subcommand.add_argument("event")
            _ = subcommand.add_argument("--state", type=Path)
            _ = subcommand.add_argument("--before-compaction", action="store_true")
        elif action == "questions":
            _ = subcommand.add_argument("--state", type=Path)
        elif action in ("answer", "mark-important", "withdraw", "reply"):
            target = subcommand.add_mutually_exclusive_group(required=True)
            _ = target.add_argument("--item", help="the title of the selected item")
            _ = target.add_argument("--key", help="the full key of the selected item")
            if action in ("answer", "withdraw"):
                _ = subcommand.add_argument("--source", help="the name or staff ID of the caller")
            if action == "reply":
                _ = subcommand.add_argument("--text", required=True, help="your reply to the user's follow-up")
                _ = subcommand.add_argument(new_item_answer.NEW_ITEM_OPTION, default="",
                                            help=new_item_answer.NEW_ITEM_HELP)
        elif action == "ask":
            _ = subcommand.add_argument("--revise-title", default="", help="keep the review record from this former title")
            _ = subcommand.add_argument("--text", default="",
                                        help="the one-line item the count and lists name, at most question_title_max_chars characters (config/production.conf); the default is --ask")
            _ = subcommand.add_argument("--ask", required=True,
                                        help="the question in one line, at most question_title_max_chars characters (config/production.conf); the parts below give the page its layout")
            _ = subcommand.add_argument("--context", default="", help="the point of the question")
            _ = subcommand.add_argument("--item", dest="items", action="append", default=[],
                                        help="one fact line; repeat for each fact")
            _ = subcommand.add_argument("--recommend", default="",
                                        help="one choice and the reason, in one sentence; required with --choice")
            _ = subcommand.add_argument("--choice", dest="choices", action="append", default=[],
                                        help="one answer in one line that says what happens; give two or more")
            _ = subcommand.add_argument("--unit", default="", help="the asking unit's staff id; without --production, select its parent")
            _ = subcommand.add_argument("--urgency", default="", help="user, blocks, soon (with --due), normal or later")
            _ = subcommand.add_argument("--due", default="")
    args = parser.parse_args(argv)
    action = cast(str, args.action)
    try:
        if action in ("prompt", "delivery"):
            production = read_production(cast(str, args.owner))
            schedule = update_schedule(production.doc.read_text(encoding="utf-8").splitlines())
            minutes = schedule.minutes if isinstance(schedule, ScheduledUpdates) else DEFAULT_MINUTES
            prompt = scheduled_prompt(minutes, production)
            print(f"showrunner-timer-{production.owner.name}\n{prompt}" if action == "delivery" else prompt)
            return 0
        identities = QuestionStaff.read() if action in ("ask", "reply", "answer", "withdraw", "questions-table", "mark-important") else None
        name = cast(str | None, args.production)
        if name is None:
            assert identities is not None
            if action in ("ask", "answer", "withdraw"):
                unit = cast(str, args.unit) if action == "ask" else ""
                caller = identities.record.by_current_session(staff.caller_identity())
                if not unit and caller is not None and base_kind(caller.kind) == "producer":
                    name = str(caller.id)
                elif unit:
                    name = unit_lookup.unit_parent(unit, session_staff.StoredReference(unit), record=identities.record).name
                elif action == "ask":
                    raise RegistrationFailure(action, "pass --unit <staff id> or --production <name>")
                else:
                    commands.choices[action].error("the following arguments are required: --production")
            else:
                name = identities.production_of(staff.caller_identity())
                if name is None:
                    raise RegistrationFailure(action, "this session is no production's showrunner; pass --production <name>")
        if action == "ask":
            assert identities is not None
            scope = question_scope(name, identities.record)
            try:
                level = urgency.read(cast(str, args.urgency), cast(str, args.due))
            except urgency.UrgencyError:
                raise RegistrationFailure("ask", "--urgency is user, blocks, soon with --due, normal or later") from None
            asked = cast(str, args.ask)
            parts = QuestionParts(ask=asked, context=cast(str, args.context), items=cast(list[str], args.items),
                                  recommend=cast(str, args.recommend), choices=cast(list[str], args.choices))
            outgoing = _QUESTION_FROM_STAFF
            if former_title := cast(str, args.revise_title):
                from scripts.notify import review

                outgoing = QuestionFromStaff(review.QuestionTitleChange(former_title))
            ask(scope, cast(str, args.text) or asked, parts, cast(str, args.unit), Ranking(level),
                identities=identities, outgoing=outgoing)
            if isinstance(scope, Production):
                for line in adopt_moved_state(scope, record=identities.record):
                    report("state-dir", "ok", line)
            return 0
        if action in ("reply", "answer", "withdraw", "mark-important"):
            assert identities is not None
            scope = question_scope(name, identities.record)
            key = cast(str | None, args.key)
            selector = cast(str, args.item) if key is None else ByQuestionKey(key)
            words = cast(str, args.text) if action == "reply" else ""
            if action == "reply" and not words.strip():
                raise RegistrationFailure(action, "the reply is empty")
            if action == "reply":
                words = new_item_answer.checked_text(words, cast(str, args.new_item))
            closer_name = None
            if action in ("answer", "withdraw"):
                if source := cast(str | None, args.source):
                    closer = identities.record.by_id(staff.StaffId(source))
                    if closer is None:
                        matches = [row for row in identities.record.rows if row.name == source]
                        if len(matches) != 1:
                            raise RegistrationFailure(action, "The source must name one staff member.")
                        closer = matches[0]
                else:
                    session = staff.caller_identity()
                    closer = identities.record.by_current_session(session) if session else None
                closer_name = closer.name if closer is not None else ""
            _ = act_on_question(scope, selector, action, identities, words=words, adopt=key is None, closer_name=closer_name)
            return 0
        if action == "questions-table":
            assert identities is not None
            scope = question_scope(name, identities.record)
            if isinstance(scope, Production):
                for line in adopt_moved_state(scope, record=identities.record):
                    report("state-dir", "ok", line)
            questions_table(scope, identities=identities)
            return 0
        production = read_production(name, identities.record if identities else None)
        if action == "register":
            register(production)
            return 0
        if action == "log-compact":
            print(f"Log backup {production_log.compact(production.log)}")
            return 0
        if action == "questions":
            questions(production, cast(Path | None, args.state), identities=identities)
            for line in adopt_moved_state(production):
                report("state-dir", "ok", line)
            return 0
        for line in adopt_moved_state(production, record=identities.record if identities is not None else None):
            report("state-dir", "ok", line)
        if action == "time":
            report("time", "ok", production_time(production, cast(str, args.stamp)))
        elif action == "log":
            append_log(production, cast(str, args.event), cast(Path | None, args.state),
                       cast(bool, args.before_compaction), check_length=True)
        elif action == "open":
            open_items(production)
        elif action == "next":
            next_item(production)
        elif action == "migrate-questions":
            migrate_questions(production)
        return 0
    except delivery_state.StaleQuestionExchange as error:
        report(action, "failed", str(error))
        return 1
    except (staff.StaffRefused, RegistrationFailure, InputError, Refusal, OSError, ValueError, json.JSONDecodeError) as error:
        step = error.step if isinstance(error, RegistrationFailure) else action
        detail = error.detail if isinstance(error, RegistrationFailure) else str(error)
        report(step, "failed", detail.replace("\n", "; "))
        if isinstance(error, RegistrationFailure) and error.rewrite_block:
            print(f"\n{error.rewrite_block}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
