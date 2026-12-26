"""Read the five review stores through one model of whose turn it is."""
from __future__ import annotations

from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum, StrEnum
from functools import cached_property, lru_cache
from importlib import import_module
from itertools import chain
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
from zoneinfo import ZoneInfo
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast, override

from scripts.production import list_destination, list_records, list_settings
from scripts.production import unit_lookup, showrunner_tree
from scripts.agents.remote import local_machine
if TYPE_CHECKING:
    from scripts.production.update_registration import QuestionStaff

from scripts.lib import conf, urgency
from scripts.lib.user_zone import user_zone
from scripts.nightly_review import candidates
from scripts.production import change_review, change_routing, delivery_state, investigation, item_changes, list_exchange, new_records, staff, update_registration
from scripts.production import issues as issue_store
from scripts.production import proposal_issue, proposals_folder, proposals_table, record_store
from scripts.production.record_store import state_root
from scripts.production.issues import Issue, PROPOSAL_TAG, source_paths
from scripts.production.proposal_issue import DeclinedDecision, InProgress, decision_answer, proposal_progress
from scripts.production.proposal_issue import REVIEW_MARK_FIELD, review_log, review_mark
from scripts.production.production_doc import production_field, Refusal
from scripts.review_links.question_path import NoLaterTime as NoLaterTime
from scripts.review_links import question_path, efficiency_reviews, new_item_dialog, review_events, review_later, review_submissions
from scripts.review_links import refusal_answer_index, reply_proofs, review_save_bug
from scripts.review_links.efficiency_reviews import EFFICIENCY_LINE, split_efficiency_line as split_efficiency_line
from scripts.review_links.review_keys import split_row_key
from scripts.review_links.review_events import ReviewLog as ReviewLog, ReviewMark
from scripts.review_links.validation_log import (
    LegacyValidationLog as LegacyValidationLog, ValidationLogStart as ValidationLogStart,
)
from scripts.production.development_roles import base_kind


def source_stamp(path: Path) -> record_store.FileStamp:
    try:
        return record_store.file_stamp(path)
    except OSError:
        return record_store.MISSING_STAMP


SourceFailureReporter = Callable[[str, str, Exception, Path], None]
"""Report a source label and its failure reason."""


class SourceFailureReport(Enum):
    NOTICE_ONLY = 'show and log a notice'
    SEND_ALERT = 'show and log a notice and send a save fault alert'


def source_label(path: Path, entry: str) -> str:
    record = entry.rsplit('/', 1)[-1]
    return f'{path} ({record})' if record else str(path)


def stage_label(path: Path, entry: str, stage: str) -> str:
    label = source_label(path, entry)
    return f'{stage}: {label}' if stage else label


def source_loaded(sources: list[Path] | None, path: Path, entry: str = '') -> None:
    if isinstance(sources, ReviewSourceStamps):
        sources.loaded(path, entry)


class ReviewSourceStamps(record_store.DerivedSources):
    """Record each source and its parent before a snapshot reads them."""
    def __init__(self, failure_reporter: SourceFailureReporter | None = None, *, recover_failures: bool = False) -> None:
        super().__init__()
        self.failure_reporter: SourceFailureReporter | None = failure_reporter
        self.recover_failures: bool = recover_failures
        self.before_read: dict[Path, record_store.FileStamp] = {}
        self.failed_reads: set[str] = set()
        self.notices: dict[tuple[Path, str], str] = {}
        self.folder_entries: dict[Path, tuple[Path, ...]] = {}

    @cached_property
    def pending_loads(self) -> set[str]:
        if not self.recover_failures:
            return set()
        try:
            return review_save_bug.failed_sources()
        except (OSError, ValueError):
            log_source_failure(state_root(), 'Could not read the save fault state.')
            return set()

    def loaded(self, path: Path, entry: str = '', *, stage: str = '') -> None:
        if not self.pending_loads:
            return
        label = stage_label(path, entry, stage)
        if label not in self.pending_loads:
            return
        self.pending_loads.discard(label)
        try:
            review_save_bug.source_loaded(label)
        except (OSError, ValueError, RuntimeError):
            log_source_failure(state_root(), 'Could not clear the load fault alert.')

    def record_files(self, folder: Path, *, recursive: bool = False,
                     names: set[str] | None = None) -> Iterator[Path]:
        """Read each native directory once per snapshot, including missing directories."""
        if folder not in self.folder_entries:
            self.folder_entries[folder] = ()
            with guard_source(folder, self):
                try:
                    self.folder_entries[folder] = tuple(folder.iterdir())
                except FileNotFoundError:
                    pass
                else:
                    self.loaded(folder)
        for path in self.folder_entries[folder]:
            if not recursive and (path.suffix != '.md' or names is not None and path.name not in names):
                continue
            with guard_source(path, self, stage='directory entry'):
                if recursive and not path.is_symlink() and path.is_dir():
                    yield from self.record_files(path, recursive=True, names=names)
                elif path.suffix == '.md' and (names is None or path.name in names) and path.is_file():
                    yield path

    def skipped(self, path: Path, entry: str, error: Exception, *,
                report: SourceFailureReport = SourceFailureReport.SEND_ALERT, stage: str = '',
                guard_path: Path | None = None) -> None:
        if path not in self.before_read:
            self.append(path)
        label = source_label(path, entry)
        self.notices[path, entry] = utf8_display(f'Could not load {label}.')
        detail = ' '.join(str(error).splitlines()) or type(error).__name__
        reason = utf8_display(f'Could not load {label}: {detail}')
        log_source_failure(state_root(), reason)
        if isinstance(error, record_store.GitHistoryUnreadable):
            reason = utf8_display(f'Could not read the Git history in {error.repository}: {error.detail}')
        if self.failure_reporter is None or report is SourceFailureReport.NOTICE_ONLY:
            return
        try:
            label = stage_label(guard_path or path, entry, stage)
            self.failed_reads.add(label)
            self.failure_reporter(label, reason, error, guard_path or path)
            if self.recover_failures:
                self.pending_loads.add(label)
        except (OSError, ValueError, RuntimeError) as failure:
            log_source_failure(state_root(), utf8_display(f'Could not report the Review source fault: {failure}'))

    def card_read_failed(self, key: str) -> bool:
        """Only Later reads entries for unrelated keys. File failures have an empty entry."""
        if not self.notices:
            return False
        later = record_store.view_store_path(review_later.path())
        return any(path != later or not entry or entry == key for path, entry in self.notices)

    def skipped_record(self, path: Path, entry: str, error: Exception) -> None:
        self.skipped(path, entry, error)

    @override
    def append(self, path: Path, /) -> None:
        super().append(path)
        if path not in self.before_read:
            self.before_read[path] = stamp = source_stamp(path)
            self.note_folder(path, stamp)

    @override
    def extend(self, paths: Iterable[Path], /) -> None:
        for path in paths:
            self.append(path)

    def include_read(self, read: ReviewSourceStamps) -> None:
        """Keep the source stamps that supplied a reused read."""
        self.include_stamps(read.before_read)
        for path, entries in read.entries.items():
            _ = self.entries.setdefault(path, entries)
        self.derived.extend(read.derived)
        self.notices.update(read.notices)
        self.failed_reads.update(read.failed_reads)

    def include_stamps(self, stamps: Mapping[Path, record_store.FileStamp]) -> None:
        """Carry verified inputs into the current read."""
        super().extend(stamps)
        for path, stamp in stamps.items():
            _ = self.before_read.setdefault(path, stamp)


class QuestionQueueSources(ReviewSourceStamps):
    """Track Question store discovery and file searches by owner."""

    def __init__(self, parent: ReviewSourceStamps) -> None:
        super().__init__(parent.failure_reporter, recover_failures=parent.recover_failures)
        self.stores: dict[staff.StaffId, set[Path]] = {}
        self.searches: dict[staff.StaffId, set[Path]] = {}
        self.settings: tuple[Path, ...] = (conf.path('production'), conf.path('machines'), conf.path('names'))
        self.extend(self.settings)

    def capture(self, index: dict[staff.StaffId, set[Path]], owners: Iterable[staff.StaffId], start: int) -> None:
        for owner in owners:
            index.setdefault(owner, set()).update(self[start:])

    def linked_inputs(self, owner: staff.StaffId, copies: Iterable[Path], destination: ReviewSourceStamps
                      ) -> frozenset[Path]:
        """Check one owner's stores once for all links with a single copy."""
        if owner not in self.stores:
            return frozenset()
        searched = self.searches.get(owner, set())
        by_name: dict[str, set[Path]] = {}
        roots = {*self.settings, *self.stores[owner]}
        for path in searched:
            stamp = self.before_read[path]
            if stamp == record_store.MISSING_STAMP or stat.S_ISDIR(stamp[0]):
                roots.add(path)
            else:
                by_name.setdefault(path.name, set()).add(path)
        stamps = {path: self.before_read[path] for path in roots}
        try:
            if not all(record_store.file_stamp(path) == stamp for path, stamp in stamps.items()):
                return frozenset()
            selected: set[Path] = set()
            for path in copies:
                if by_name.get(path.name) != {path} or record_store.file_stamp(path) != self.before_read[path]:
                    continue
                fields = record_store.read_header(path, keys=frozenset(('production_id',)), strict=True)
                if Issue(path, fields).value('production_id') == owner:
                    selected.add(path)
                    stamps[path] = self.before_read[path]
        except (OSError, ValueError):
            return frozenset()
        if selected:
            destination.include_stamps(stamps)
        return frozenset(selected)


@lru_cache(maxsize=4096)
def log_source_failure(_store: Path, reason: str) -> None:
    logging.getLogger(__name__).warning('Review source: %s', reason)


class LinkedReviewSourceStamps(ReviewSourceStamps):
    """Track the projection that Studio reads for its linked reviews."""
    def __init__(self, failure_reporter: SourceFailureReporter | None = None, *, recover_failures: bool = False) -> None:
        super().__init__(failure_reporter, recover_failures=recover_failures)
        self.failed_records: set[tuple[Path, str]] = set()
        self.change_lists: dict[tuple[Path, bool], change_review.ReviewListSnapshot] = {}
        self.requested_changes: set[str] = set()
        self.projected_changes: dict[str, ReviewItem] = {}

    @override
    def skipped_record(self, path: Path, entry: str, error: Exception) -> None:
        if (path, entry) not in self.failed_records:
            self.failed_records.add((path, entry))
            self.skipped(path, entry, error, report=SourceFailureReport.NOTICE_ONLY)


@contextmanager
def guard_source(path: Path, sources: list[Path] | None, *,
                 skip: tuple[type[Exception], ...] = (), entry: str = '',
                 change_list: bool = False, reports_load: bool = False, stage: str = '') -> Generator[None]:
    """Track the source and isolate read failures during Review scans."""
    if isinstance(sources, ReviewSourceStamps):
        sources.append(path)
    try:
        yield
    except record_store.ReviewSourceRevisionChanged:
        raise
    except Exception as error:
        source = error.path if isinstance(error, change_routing.ProductionPathUnreadable) else path
        if isinstance(sources, ReviewSourceStamps):
            sources.skipped(source, entry, error, stage=stage, guard_path=path)
        elif change_list and isinstance(error, (change_review.ChangeReviewError, OSError, UnicodeError)):
            if sources is not None:
                raise ValueError(str(error)) from error
            print(f'change review: {path}: {error}', file=sys.stderr)
        elif isinstance(error, skip) or sources is None and isinstance(error, (OSError, UnicodeError)):
            label = f'{source} ({entry})' if entry else str(source)
            logging.getLogger(__name__).warning('Review source %s: %s', label, error)
        else:
            raise
    else:
        if (reports_load or stage) and isinstance(sources, ReviewSourceStamps):
            sources.loaded(path, entry, stage=stage)


@contextmanager
def guard_record(path: Path, sources: list[Path] | None, *, entry: str = '',
                 skip: tuple[type[Exception], ...] = (), stage: str = '') -> Generator[bool]:
    """Read each Studio record once and keep the other records if it fails."""
    if not isinstance(sources, LinkedReviewSourceStamps):
        with guard_source(path, sources, entry=entry, skip=skip, stage=stage):
            yield True
        return
    if (path, entry) in sources.failed_records:
        yield False
        return
    sources.append(path)
    try:
        yield True
    except record_store.ReviewSourceRevisionChanged:
        raise
    except Exception as error:
        sources.skipped_record(path, entry, error)


def utf8_display(text: str) -> str:
    return text.encode('utf-8', errors='replace').decode('utf-8')


@contextmanager
def after_store_write(key: str) -> Generator[None]:
    """Keep a saved action when an operation after the store write fails."""
    try:
        yield
    except Exception as error:
        logging.getLogger(__name__).warning('Review saved %s: %s', key, error)


class ReviewType(StrEnum):
    QUESTION = 'question'
    CHANGE = 'change'
    INVESTIGATION = 'investigation'
    PROPOSAL = 'proposal'
    EFFICIENCY = 'efficiency'
    BUG = 'bug'
    RESPONSE = 'response'


class ReviewState(StrEnum):
    OPEN = 'Open'
    VALIDATING = 'Validating'
    WAITING = 'Waiting'
    DONE = 'Done'


REVIEW_TYPES = tuple(ReviewType)
QUESTION_TYPES = (ReviewType.QUESTION, ReviewType.RESPONSE)
INVESTIGATION_TYPES = (ReviewType.INVESTIGATION, ReviewType.BUG)
REVIEW_STATES = tuple(ReviewState)
PROPOSAL_STATE_FIELDS = frozenset(("status", "stage", "unit", "style_answer", "style_answer_words", "proposed_by", "production_id", "record_type",
                                   REVIEW_MARK_FIELD))
# Approve and Decline close the item; Send feedback closes it; Ask question returns it.
DECISION_ACTIONS = ('approve', 'decline', 'feedback', 'question')
QUEUE_BY_STATE = {
    ReviewState.OPEN: question_path.Queue.NEEDS_ME,
    ReviewState.WAITING: question_path.Queue.WAITING_FOR_ANSWER,
    ReviewState.VALIDATING: question_path.Queue.VALIDATING,
    ReviewState.DONE: question_path.Queue.DONE,
}


def selected_states(show: str) -> tuple[ReviewState, ...]:
    """Select the states before a store loads complete records."""
    if show == 'all':
        return REVIEW_STATES
    if show == 'active':
        return (ReviewState.OPEN, ReviewState.VALIDATING, ReviewState.WAITING)
    if open_view(show):
        return (ReviewState.OPEN, ReviewState.VALIDATING)
    return (ReviewState(show),)


def open_view(show: str) -> bool:
    return show in ('open', 'Open', 'For you', 'for-you', 'for you')


class NoReviewDate(Enum):
    ABSENT = 'no date'


type ReviewDate = datetime | NoReviewDate


@dataclass(frozen=True)
class ReviewTimes:
    filed: ReviewDate
    updated: ReviewDate
    later: datetime | NoLaterTime = NoLaterTime()

    @property
    def revision(self) -> str:
        """Identify the last update. The text is empty if the item has no date."""
        return self.updated.isoformat() if isinstance(self.updated, datetime) else ''


@dataclass(frozen=True)
class UndatedReviewLine:
    """A log line of a change that records no time for the line."""

    who: str
    words: str


@dataclass(frozen=True)
class OpenFeedback(delivery_state.OpenQuestion):
    """The showrunner must act before this change returns to the user."""


@dataclass(frozen=True)
class CompletedFeedback(delivery_state.AnsweredQuestion):
    """The showrunner's note returns this change to the user."""


def decode_change_delivery(value: object) -> delivery_state.DeliverySlots:
    slots = delivery_state.decode_value(value)
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    saved = fields.get("question")
    question = slots.question
    if isinstance(saved, dict) and cast(dict[str, object], saved).get("kind") == "feedback":
        if isinstance(question, delivery_state.OpenQuestion):
            return replace(slots, question=OpenFeedback(question.question_id, question.text, question.delivery))
        if isinstance(question, delivery_state.AnsweredQuestion):
            return replace(slots, question=CompletedFeedback(question.question_id, question.text, question.answer))
    return slots


def _read_change_delivery_fields(path: Path, sources: list[Path] | None) -> object:
    if sources is not None:
        sources.append(path)
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return cast(object, json.loads(content))
    except ValueError:
        if sources is not None:
            raise
        return None


def change_key(key: str) -> bool:
    """Include the original numbered rows and the keys of changes on the List."""
    return split_row_key(key) is not None or bool(
        (item_changes.native(key) or re.fullmatch(r"hana/(?:A[1-9]|D[1-4])", key)) and item_changes.moved())


def moved_change(key: str) -> bool:
    return change_key(key) and item_changes.moved()


def change_history_fields(path: Path, row: str, transport: object) -> object:
    """Use the delivery file for attempts and the item for the saved exchange."""
    if not path.name.startswith(change_review.PREFIX) or not item_changes.moved():
        return transport
    key = item_changes.row_key(path, row)
    holder = item_changes.holder(key)
    if holder is item_changes.NoChangeHolder.ABSENT:
        return transport
    item = holder.item
    details = cast(new_records.ChangeDetails, item.record_details[key])
    fields = dict(cast(dict[str, object], transport)) if isinstance(transport, dict) else {}
    validation = details.get("validation", {})
    for name in ("waiting_why", "handed_at", "completed_validation"):
        _ = fields.pop(name, None)
        if name in validation:
            fields[name] = validation.get(name)
    if pending := item_changes.pending_validation(details):
        fields["validation"] = {k: v for k, v in pending.items()
                                if k in ("attempt", "state", "feedback", "recipients")}
    else:
        _ = fields.pop("validation", None)
    saved = fields.get("question")
    if not isinstance(saved, dict):
        for pair in reversed(item.filed_exchanges):
            if (pair.source_key == key and pair.exchange_id.startswith("question:")
                    and pair.answer is list_exchange.QuestionWithoutAnswer.OPEN):
                saved = {"question_id": pair.exchange_id.removeprefix("question:"), "text": pair.question}
                break
    if isinstance(saved, dict):
        question = dict(cast(dict[str, object], saved))
        tag = str(question.get("question_id", ""))
        _ = question.pop("kind", None)
        if tag in details.get("feedback_ids", []):
            question["kind"] = "feedback"
        for pair in item.filed_exchanges:
            if pair.source_key != key or pair.exchange_id != "question:" + tag:
                continue
            # The move closed the feedback of each change with a verdict. It still waits here until a reply.
            # A Works verdict shows the change as done.
            if pair.answer is list_exchange.QuestionWithoutAnswer.CLOSED and "kind" not in question:
                _ = fields.pop("question", None)
                return fields or None
            question["text"] = pair.question
            if isinstance(pair.answer, list_exchange.ExchangeAnswer):
                question["answer"] = pair.answer.text
                _ = question.pop("delivery", None)
                if isinstance(pair.answer.time, datetime):
                    fields["answered_at"] = pair.answer.time.isoformat()
                if isinstance(pair.answerer, str):
                    fields["answered_by"] = pair.answerer
            break
        fields["question"] = question
    return fields or None


def change_slots(path: Path, row: str, delivery: Path, *, sources: list[Path] | None = None) -> delivery_state.DeliverySlots:
    if not path.name.startswith(change_review.PREFIX) or not item_changes.moved():
        return read_change_delivery(delivery, sources=sources)
    return decode_change_delivery(change_history_fields(path, row, _read_change_delivery_fields(delivery, sources)))


def read_change_delivery(path: Path, *, sources: list[Path] | None = None) -> delivery_state.DeliverySlots:
    """Read change exchanges with their request type."""
    return decode_change_delivery(_read_change_delivery_fields(path, sources))


def validation_recipients(fields: object) -> tuple[staff.StaffId, ...]:
    """Read the recipients saved with the validation ID."""
    saved = cast(dict[str, object], fields).get('validation') if isinstance(fields, dict) else None
    return delivery_state.decode_recipients(cast(dict[str, object], saved).get('recipients')) if isinstance(
        saved, dict) else ()


def delivery_time(fields: object, field: str) -> datetime | None:
    """Read a saved time from the delivery record."""
    saved = cast(dict[str, object], fields).get(field) if isinstance(fields, dict) else None
    try:
        return datetime.fromisoformat(saved) if isinstance(saved, str) else None
    except ValueError:
        return None


NO_SAVED_CHANGE_ANSWERER = staff.StaffId("")


@dataclass(frozen=True)
class ChangeSource:
    path: Path
    row: dict[str, str]
    assignment: change_routing.ChangeAssignment
    slots: delivery_state.DeliverySlots
    handed_at: datetime | None = None
    validators: tuple[staff.StaffId, ...] = ()
    answered_by: staff.StaffId = NO_SAVED_CHANGE_ANSWERER
    answered_at: question_path.AnswerTime = question_path.NO_ANSWER_TIME


@dataclass(frozen=True)
class QuestionSource:
    record: update_registration.QuestionRecord


@dataclass(frozen=True)
class InvestigationSource:
    record: investigation.Investigation
    path: Path


@dataclass(frozen=True)
class ProposalSource:
    record: Issue


@dataclass(frozen=True)
class UnownedQuestionSource:
    record: update_registration.QuestionRecord


@dataclass(frozen=True)
class ColdQuestionSource:
    """Identify a completed Question whose body is read only when needed."""

    path: Path
    revision: record_store.FileStamp
    unowned: bool
    origin: new_item_dialog.SubmissionOrigin


@dataclass(frozen=True)
class ProposalLedgerSource:
    path: Path


@dataclass(frozen=True)
class NoEfficiencyLedger:
    """The production has no efficiency ledger."""


@dataclass(frozen=True)
class EfficiencySource:
    path: Path
    line: str


type ReviewSource = (ChangeSource | QuestionSource | UnownedQuestionSource | InvestigationSource
                     | ProposalSource | ProposalLedgerSource | EfficiencySource | ColdQuestionSource)


class AnswerTimeFromLog(StrEnum):
    USE_LOG = 'use log'


class NoFiledReviewExchange(StrEnum):
    ABSENT = 'no exchange on the List'


@dataclass(frozen=True)
class FiledReviewExchange:
    destination: list_destination.ListDestination
    hides_card: bool
    answer_events: frozenset[int]
    exchange_ids: frozenset[str]
    open_staff_question: bool
    filed_slot_id: str = ""
    filed_investigation_answer: bool = False
    filed_followup_indices: frozenset[int] = frozenset()
    membership: list_exchange.ConversationMembership | None = None


@dataclass(frozen=True)
class FollowupLogCopy:
    """Link a displayed copy of a native follow-up reply to its saved pair."""

    followup_index: int
    log_index: int


class QuestionAnswerStatus(StrEnum):
    NATE_OWES_ANSWER = 'Nate owes an answer'
    NO_ANSWER_DUE = 'no answer due'


@dataclass(frozen=True)
class StaffAnswerDue:
    recipient: staff.StaffId


@dataclass(frozen=True)
class ReviewItem:
    key: str
    id: str
    type: ReviewType
    owner: staff.StaffId
    source_unit: staff.StaffId
    title: str
    state: ReviewState
    times: ReviewTimes
    log: tuple[ReviewLog, ...]
    actions: tuple[str, ...]
    source: ReviewSource
    urgency: urgency.Urgency = urgency.Urgency()
    after: str = ''
    queue: str = ''
    queue_key: str = ''
    queue_after: str = ''
    value: tuple[float, ...] = ()
    text: str = ''
    waiting_why: str = ''
    response: review_submissions.QuestionResponse | None = None
    answer_time: question_path.AnswerTime | AnswerTimeFromLog = AnswerTimeFromLog.USE_LOG
    body_answer_events: frozenset[int] = frozenset()
    exchange_handoff: FiledReviewExchange | NoFiledReviewExchange = NoFiledReviewExchange.ABSENT
    followup_log_copies: tuple[FollowupLogCopy, ...] = ()
    moved_report: list_destination.ListDestination | investigation.NoListDestination = investigation.NoListDestination.ABSENT
    question_answer_due: QuestionAnswerStatus | StaffAnswerDue = QuestionAnswerStatus.NO_ANSWER_DUE
    # These lines come before each line of `log`.
    undated_log: tuple[UndatedReviewLine, ...] = ()

    def retry_change_ask(self) -> bool:
        return self.type == ReviewType.CHANGE and self.state == ReviewState.OPEN and self.actions == ('question',)

    def for_you(self, now: datetime) -> bool:
        """Count Open records whose next action belongs to the user."""
        return not on_list(self) and self.queue_at(now) is question_path.Queue.NEEDS_ME

    def hidden_until(self, now: datetime) -> bool:
        return self.queue_at(now) is question_path.Queue.LATER

    def queue_at(self, now: datetime) -> question_path.Queue:
        handoff = self.exchange_handoff
        if isinstance(handoff, FiledReviewExchange) and handoff.membership is not None:
            if question_path.later_active(self.times.later, now):
                return question_path.Queue.LATER
            if handoff.membership is list_exchange.ConversationMembership.WAITING:
                return question_path.Queue.WAITING_FOR_ANSWER
            if handoff.membership is list_exchange.ConversationMembership.CLOSED:
                return question_path.Queue.DONE
            return question_path.Queue.NEEDS_ME
        return question_path.queue(QUEUE_BY_STATE[self.state], unread_answer=self.unread_answer,
                                   later=question_path.later_active(self.times.later, now))

    @property
    def filed_followup_log_indices(self) -> frozenset[int]:
        """Find display copies of follow-up replies saved on the List."""
        handoff = self.exchange_handoff
        if not isinstance(handoff, FiledReviewExchange):
            return frozenset()
        return frozenset(copy.log_index for copy in self.followup_log_copies
                         if copy.followup_index in handoff.filed_followup_indices)

    @property
    def unread_answer(self) -> bool:
        if self.state not in (ReviewState.OPEN, ReviewState.VALIDATING):
            return False
        time = self.answer_time
        log = self.log
        handoff = self.exchange_handoff
        if isinstance(handoff, FiledReviewExchange):
            filed_log_indices = handoff.answer_events | self.filed_followup_log_indices
            slot = self.source.slots.question if isinstance(self.source, ChangeSource) else delivery_state.NoQuestion()
            if isinstance(slot, delivery_state.AnsweredQuestion):
                if handoff.filed_slot_id == slot.question_id:
                    time = AnswerTimeFromLog.USE_LOG
            elif isinstance(self.source, InvestigationSource):
                if handoff.filed_investigation_answer:
                    time = AnswerTimeFromLog.USE_LOG
            elif isinstance(time, datetime) and any(self.log[index].time == time for index in filed_log_indices):
                time = AnswerTimeFromLog.USE_LOG
            log = tuple(event for index, event in enumerate(log) if index not in filed_log_indices)
        if time is AnswerTimeFromLog.USE_LOG:
            time = question_path.answer_time(question_path.NO_ANSWER_TIME, log)
        return question_path.has_unread_answer(time, log)

    @property
    def answer_read_event(self) -> str:
        if isinstance(self.source, ChangeSource):
            answer = self.source.slots.question
            if isinstance(answer, delivery_state.AnsweredQuestion):
                return 'Marked read: ' + answer.question_id
        return 'Marked read'


def source_path(item: ReviewItem) -> Path:
    """Return the path to watch if this record cannot be projected."""
    source = item.source
    if isinstance(source, (ProposalSource, QuestionSource, UnownedQuestionSource)):
        return source.record.path
    return source.path


def submission_origin(item: ReviewItem) -> new_item_dialog.SubmissionOrigin:
    """Read the submission origin without loading a cold question."""
    source = item.source
    if isinstance(source, ColdQuestionSource):
        return source.origin
    if isinstance(source, (QuestionSource, UnownedQuestionSource, ProposalSource, InvestigationSource)):
        return review_submissions.native_origin(source.record)
    return new_item_dialog.NoReviewSubmission()


def track_reply_proof(sources: ReviewSourceStamps, origin: new_item_dialog.SubmissionOrigin, number: str) -> None:
    """Track the exact proof path before reading it."""
    if isinstance(origin, new_item_dialog.ReviewSubmission):
        sources.append(record_store.view_store_path(reply_proofs.path_for(origin.proof_identity(number))))


@dataclass(frozen=True)
class AllReviewRecords:
    """Select each record in the requested stores."""

    def includes(self, _path: Path, _key: str = '') -> bool:
        return True


@dataclass(frozen=True)
class ReviewRecordPath:
    """Select one source path in the configured stores."""

    path: Path
    key: str

    def includes(self, path: Path, key: str = '') -> bool:
        return self.path == path and (not key or self.key == key)


@dataclass(frozen=True)
class ExactReviewRecord(ReviewRecordPath):
    """Select one record with its known owner and prerequisite."""

    owner: staff.StaffId
    prerequisite: Path | None = None


@dataclass(frozen=True)
class ReviewRecordPaths:
    """Select Review keys in known store paths."""

    paths: Mapping[Path, frozenset[str]]

    def includes(self, path: Path, key: str = '') -> bool:
        return path in self.paths and (not key or key in self.paths[path])


type ReviewSelection = AllReviewRecords | ReviewRecordPath | ReviewRecordPaths
ALL_RECORDS = AllReviewRecords()


@dataclass(frozen=True)
class ReviewShownId:
    """Select an ID as displayed on a card, including its owner when present."""

    owner: str
    identity: str

    @classmethod
    def parse(cls, reference: str) -> ReviewShownId:
        owner, _, identity = reference.casefold().rpartition('/')
        return cls(owner, identity)

    def matches_owner(self, owner: staff.StaffId, members: staff.StaffSnapshot) -> bool:
        return not self.owner or name(owner, members).casefold() == self.owner


def moment(value: str, zone: ZoneInfo | None = None) -> datetime:
    """Read stored times in the user's zone when the store has no zone."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=zone or user_zone())


def aware(value: datetime, zone: ZoneInfo) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=zone)


def aware_date(value: ReviewDate, zone: ZoneInfo) -> ReviewDate:
    return aware(value, zone) if isinstance(value, datetime) else value


def dated_review_log(text: str, zone: ZoneInfo) -> tuple[ReviewLog, ...]:
    return tuple(replace(event, time=aware(event.time, zone)) if event.time.tzinfo is None else event
                 for event in review_events.decode(text))


def normalize_times(item: ReviewItem, zone: ZoneInfo) -> ReviewItem:
    times, rank = item.times, item.urgency
    if (all(not isinstance(value, datetime) or value.tzinfo is not None
            for value in (times.filed, times.updated, times.later, rank.due, rank.marked))
            and all(event.time.tzinfo is not None for event in item.log)):
        return item
    return replace(item, times=ReviewTimes(aware_date(times.filed, zone), aware_date(times.updated, zone),
        aware(times.later, zone) if isinstance(times.later, datetime) else times.later),
        log=tuple(replace(event, time=aware(event.time, zone)) for event in item.log),
        urgency=replace(rank, due=None if rank.due is None else aware(rank.due, zone),
                        marked=None if rank.marked is None else aware(rank.marked, zone)))


def owner_for(identity: staff.StaffId, members: staff.StaffSnapshot) -> staff.StaffId:
    """Use the first showrunner or producer above the source unit."""
    member = members.by_id(identity)
    while member is not None:
        if member.kind in ('showrunner', 'producer'):
            return member.id
        member = members.parent_of(member)
    return identity


OWNER_UNAVAILABLE = 'Owner unavailable'


def name(identity: staff.StaffId, members: staff.StaffSnapshot) -> str:
    return members.page_name(identity)


def owner_name(identity: staff.StaffId, members: staff.StaffSnapshot) -> str:
    return members.page_name(identity, OWNER_UNAVAILABLE)


def failed_question(fields: Mapping[str, object], row: str, question: delivery_state.OpenQuestion,
                    verdict: Callable[[], delivery_state.DeliveryIntent | delivery_state.NoDelivery]) -> bool:
    """Match the failure to the open question, including older records without a question ID."""
    value = fields.get("question_dispatch")
    if not isinstance(value, dict):
        return False
    dispatch = cast(dict[str, object], value)
    if dispatch.get("state") not in ("failed", "finished"):
        return False
    if "question_id" in dispatch:
        return dispatch["question_id"] == question.question_id and "error" in dispatch
    failed = delivery_state.decode_delivery_failure(fields)
    if not isinstance(failed, delivery_state.FailedDelivery) or dispatch.get("attempt") != failed.attempt:
        return False
    current = question.delivery if isinstance(question.delivery, delivery_state.DeliveryIntent) else verdict()
    if isinstance(current, delivery_state.DeliveryIntent):
        return current.attempt == failed.attempt
    return re.fullmatch(r"C\d+", row) is not None


def change_state(row: dict[str, str], slots: delivery_state.DeliverySlots) -> ReviewState:
    if row.get('Verdict'):
        return ReviewState.DONE
    if slots.validation_requested:
        return ReviewState.VALIDATING
    return ReviewState.OPEN if slots.waits_for_user(False) else ReviewState.WAITING


def question_state(record: update_registration.QuestionRecord) -> ReviewState:
    if record.status == 'closed':
        return ReviewState.DONE
    return ReviewState.WAITING if 'followup' in record.item else ReviewState.OPEN


def investigation_state(item: investigation.Investigation) -> ReviewState:
    return {investigation.InvestigationState.OPEN: ReviewState.WAITING,
            investigation.InvestigationState.ANSWER_READY: ReviewState.OPEN,
            investigation.InvestigationState.READ: ReviewState.DONE}[item.state]


def change_delivery(root: Path, path: Path, row: str) -> delivery_state.DeliverySlots:
    try:
        return change_slots(path, row, change_routing.delivery_path(root, path, row))
    except OSError:
        return delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery())


def validation_log_label(words: str, validator: str) -> str:
    """Use plain labels for the active validation and its exchange."""
    match words.partition(':')[0].casefold():
        case 'validate':
            return f'Asked {validator or "the showrunner"} to validate'
        case 'question':
            return 'Asked a question about validation'
        case 'answer':
            return 'Answered the question'
        case _:
            return words


def change_item(path: Path, row: dict[str, str], assignment: change_routing.ChangeAssignment,
                members: staff.StaffSnapshot, queue: str, current: Path,
                slots: delivery_state.DeliverySlots, *, zone: ZoneInfo, retry_ask: bool = False,
                handed_at: datetime | None = None,
                validators: tuple[staff.StaffId, ...] = (),
                answered_at: question_path.AnswerTime = question_path.NO_ANSWER_TIME,
                answered_by: staff.StaffId = NO_SAVED_CHANGE_ANSWERER,
                sources: list[Path] | None = None) -> ReviewItem:
    """Project a change once for the page, counts and queue."""
    prefix = path.stem.removeprefix(change_review.PREFIX)
    routed = assignment.owner
    owner = next((member for member in members.rows if member.name == routed.tab), None)
    routed_id = owner.id if owner is not None else staff.StaffId(routed.tab)
    state = ReviewState.OPEN if retry_ask else change_state(row, slots)
    identity = (validators[0] if validators else staff.StaffId('')) if state == ReviewState.VALIDATING else routed_id
    source = staff.StaffId(row.get('Producer', '') or routed_id)
    entry = change_review.row_entries([row], sources=sources)[0]
    if handed_at is not None:
        handed_at = aware(handed_at, zone)
    if isinstance(answered_at, datetime):
        answered_at = aware(answered_at, zone)
    filed = entry.since.replace(tzinfo=zone) if entry.since is not None else NoReviewDate.ABSENT
    logs: list[ReviewLog] = []
    undated: list[UndatedReviewLine] = []

    def add_line(who: str, words: str, request_id: str = '') -> None:
        if isinstance(filed, datetime):
            logs.append(ReviewLog(filed, who, words, request_id))
        else:
            undated.append(UndatedReviewLine(who, words))

    add_line(name(source, members), 'Filed for your check')
    saved_log = dated_review_log(row.get('Review log', ''), zone)
    words = {' '.join(entry.words.split()).casefold() for entry in saved_log}
    validating = state == ReviewState.VALIDATING
    validator_name = name(identity, members) if validating else ''
    validation_at = next((index for index in range(len(saved_log)-1, -1, -1)
                          if saved_log[index].words.partition(':')[0] == 'validate'), None)
    if slots.validation_requested and validation_at is None:
        add_line('nate', validation_log_label('validate', validator_name))
    request = slots.question
    status_time = question_path.answer_time(answered_at, saved_log)
    question_at = -1
    answer_at = -1
    validation_exchanges: set[str] = set()
    body_answer_events: set[int] = set()
    if isinstance(request, (delivery_state.OpenQuestion, delivery_state.AnsweredQuestion)):
        feedback = isinstance(request, (OpenFeedback, CompletedFeedback))
        prompt = ('feedback: ' if feedback else 'Question: ') + request.text
        question_at = next((index for index, event in enumerate(saved_log)
                            if event.words.casefold().startswith('feedback: ' if feedback else 'question: ')
                            and event.feedback_request_id == request.question_id), -1)
        # Keep the legacy display when the log has no exchange ID.
        if feedback:
            legacy_prompt = any(not event.feedback_request_id and event.matches_feedback(request.question_id, request.text)
                                for event in saved_log)
        else:
            legacy_prompt = any(not event.feedback_request_id and event.words.casefold() == prompt.casefold()
                                for event in saved_log)
            validation_exchanges.add(prompt.casefold())
        if question_at < 0 and not legacy_prompt:
            add_line('nate', validation_log_label(prompt, validator_name)
                     if validating and not feedback else prompt, request.question_id)

        if isinstance(request, delivery_state.AnsweredQuestion):
            answer = 'Answer: ' + request.answer
            answer_at = next((index for index in range(len(saved_log) - 1, -1, -1)
                              if saved_log[index].words.startswith('Answer: ') and saved_log[index].feedback_request_id
                              in (request.question_id, question_path.answer_log_id(request.question_id))), -1)
            legacy_answer = any(not event.feedback_request_id and event.words.casefold() == answer.casefold()
                                for event in saved_log)
            if not feedback:
                validation_exchanges.add(answer.casefold())
            if answer_at < 0 and not legacy_answer:
                answer_stamp = answered_at if isinstance(answered_at, datetime) else filed
                answerer = name(answered_by or identity, members)
                answer_words = validation_log_label(answer, validator_name) if validating and not feedback else answer
                if isinstance(answer_stamp, datetime):
                    if not validating or not feedback:
                        body_answer_events.add(len(logs))
                    logs.append(ReviewLog(answer_stamp, answerer, answer_words,
                                          question_path.answer_log_id(request.question_id)))
                else:
                    # The card shows the words of an answer that is not part of a validation.
                    undated.append(UndatedReviewLine(answerer, answer_words if validating else 'Answered'))
    if validating and isinstance(status_time, datetime):
        boundary_times = [] if handed_at is None else [handed_at]
        if validation_at is not None:
            boundary_times.append(saved_log[validation_at].time)
        if question_at >= 0:
            boundary_times.append(saved_log[question_at].time)
        elif isinstance(request, delivery_state.AnsweredQuestion):
            boundary_times.extend(event.time for event in saved_log if not event.feedback_request_id
                                  and event.words.casefold().startswith('question: '))
        if isinstance(request, delivery_state.OpenQuestion) or any(
                status_time.timestamp() <= stamp.timestamp() for stamp in boundary_times):
            status_time = question_path.NO_ANSWER_TIME
    if verdict := row.get('Verdict', ''):
        saved_forms = ('feedback sent:', *((change_review.WITHDRAWAL_PREFIX,) if verdict == change_review.WITHDRAWN else ()))
        # The table strips the cell. The log keeps the white space of the form.
        verdict_words = ' '.join(verdict.split()).casefold()
        if words.isdisjoint((verdict_words, f'closed: {verdict_words}')) and not any(
                event.words.startswith(saved_forms) for event in saved_log):
            # The Verdict cell does not name its author. Only the log does.
            add_line('', verdict)
    for index, event in enumerate(saved_log):
        if (index == answer_at and isinstance(request, delivery_state.AnsweredQuestion)
                and event.words == 'Answer: ' + request.answer and (not validating or not isinstance(request, CompletedFeedback))):
            body_answer_events.add(len(logs))
        legacy_validation = not event.feedback_request_id and (
            index >= validation_at if validation_at is not None else event.words.casefold() in validation_exchanges)
        during_validation = index in (validation_at, question_at, answer_at) or legacy_validation
        logs.append(replace(event, words=validation_log_label(event.words, validator_name))
                    if validating and during_validation else event)
    shown = change_review.display_id(row, routed.tab)
    after = entry.after if '/' in entry.after else prefix+'/'+entry.after if entry.after else ''
    local = path.absolute() == current.absolute()
    return ReviewItem(item_changes.qualified(prefix, row['#']), shown, ReviewType.CHANGE, identity, source,
        row['Change'], state, ReviewTimes(filed, max((event.time for event in logs), default=NoReviewDate.ABSENT)), tuple(logs),
        () if item_changes.native(row['#']) and not item_changes.moved() else ('question',) if retry_ask
        else ('works', 'not works', 'validate', 'feedback', 'question') if state == ReviewState.OPEN
        else ('works', 'not works', 'feedback') if state == ReviewState.WAITING and isinstance(
            request, delivery_state.OpenQuestion) and not isinstance(request, OpenFeedback) and not change_on_list(row)
        else ('question',) if state == ReviewState.VALIDATING and identity else (),
        ChangeSource(path, row, assignment, slots, handed_at, validators, answered_by, answered_at),
        entry.urgency, after, queue,
        row['#'] if local else item_changes.qualified(prefix, row['#']), change_review.prerequisite_key(entry.after, path, current),
        entry.value, change_review.describe(row, record=members),
        review_events.waiting_why(slots.waiting_why), answer_time=status_time,
        body_answer_events=frozenset(body_answer_events), undated_log=tuple(undated))


def change_queue_name(doc: Path, members: staff.StaffSnapshot, current: Path, below: bool = False) -> str:
    owner = unit_lookup.doc_owner(doc, members)
    queue = change_review.queue(current)
    if owner.name != showrunner_tree.root_of(owner.name, record=members):
        queue += '-'+owner.name
    return urgency.scope_queue(queue, below)


def read_change_list(path: Path, sources: list[Path] | None, *, include_reviewed: bool = True,
                     collect_owners: bool = False, selected_row: str = '',
                     selected_rows: frozenset[str] = change_review.ALL_REVIEW_ROWS) -> change_review.ReviewListSnapshot:
    """Keep readable rows and report failures through the page's source collector."""
    def skipped(row: str, error: change_review.ChangeReviewError) -> None:
        if row == selected_row and selected_row:
            raise error
        if isinstance(sources, ReviewSourceStamps):
            sources.skipped_record(path, row, error)

    def read() -> change_review.ReviewListSnapshot:
        if selected_rows:
            snapshot = change_review.review_snapshot(path, include_reviewed=include_reviewed, collect_owners=collect_owners,
                                                     skipped_row=skipped, selected_rows=selected_rows)
        else:
            snapshot = change_review.review_snapshot(path, include_reviewed=include_reviewed, collect_owners=collect_owners,
                                                     skipped_row=skipped)
        if isinstance(sources, ReviewSourceStamps) and sources.pending_loads:
            for row in chain(snapshot.pending, snapshot.reviewed):
                sources.loaded(path, row['#'])
        return snapshot

    if selected_rows:
        return read()
    if not selected_row and not isinstance(sources, ReviewSourceStamps):
        return change_review.review_snapshot(path, include_reviewed=include_reviewed, collect_owners=collect_owners)
    if isinstance(sources, LinkedReviewSourceStamps) and not (selected_row or collect_owners):
        key = (path.absolute(), include_reviewed)
        if key not in sources.change_lists:
            sources.change_lists[key] = read()
        return sources.change_lists[key]
    return read()


@item_changes.session
def change_items(root: Path, members: staff.StaffSnapshot, *, zone: ZoneInfo, document: Path | None = None,
                 below: bool = False, sources: list[Path] | None = None,
                 states: tuple[ReviewState, ...] = REVIEW_STATES,
                 owner_options: dict[staff.StaffId, str] | None = None,
                 selection: ReviewSelection = ALL_RECORDS) -> list[ReviewItem]:
    paths: list[Path]
    folder = change_review.lists_directory() if document is None else change_review.lists_directory(sources=sources)
    scope_queue: tuple[str, Path] | None = None
    delivery_names: set[str] | None = None
    if document is not None:
        current = change_review.scope_list(document, record=members, sources=sources)
        queue = change_queue_name(document, members, current, below)
        delivery_names = {path.name for path in source_paths(root, '.review-link-delivery-*', sources=sources)}
        listed = change_review.scope_lists(current, document, below, record=members, sources=sources)
        others = source_paths(folder, change_review.PREFIX+'*.md', sources=sources)
        paths = list(dict.fromkeys([*(listing.path.absolute() for listing in listed),
                                    *(path.absolute() for path in others)]))
        scope_queue = queue, current
        if sources is not None:
            sources.append(document)
    elif isinstance(selection, ExactReviewRecord):
        paths = [selection.path]
    elif isinstance(selection, ReviewRecordPaths):
        paths = sorted(selection.paths)
    else:
        paths = sorted(source_paths(folder, change_review.PREFIX+'*.md', sources=sources))
    if document is not None or not isinstance(selection, (ExactReviewRecord, ReviewRecordPaths)):
        paths = list(dict.fromkeys([*paths, *item_changes.paths(folder)]))
    snapshots: dict[Path, change_review.ReviewListSnapshot] = {}
    for path in paths:
        with guard_source(path, sources, change_list=document is not None, reports_load=True):
            if sources is not None:
                sources.append(path)
            selected_row = selection.key if isinstance(selection, ExactReviewRecord) else ''
            if not item_changes.native(selected_row):
                selected_row = selected_row.rsplit('/', 1)[-1]
            selected_rows = (frozenset(key if item_changes.native(key) else key.rsplit('/', 1)[-1] for key in selection.paths[path])
                             if isinstance(selection, ReviewRecordPaths) else change_review.ALL_REVIEW_ROWS)
            snapshots[path] = read_change_list(path, sources, include_reviewed=ReviewState.DONE in states,
                                               collect_owners=owner_options is not None, selected_row=selected_row,
                                               selected_rows=selected_rows)
    documents = {member.name: doc for member in members.find(kind="showrunner")
                 if (doc := record_store.local_document(member)) is not None}
    routing = change_routing.StaffRouting(members, documents, sources=sources, lists=(
        (path.stem.removeprefix(change_review.PREFIX), snapshot.text) for path, snapshot in snapshots.items()))
    queues: dict[tuple[str, Path], tuple[str, Path]] = {}
    found: list[ReviewItem] = []
    for path, snapshot in snapshots.items():
        if owner_options is not None:
            known: set[tuple[str, str, bool]] = set()
            for row in (*snapshot.pending, *snapshot.reviewed, *snapshot.owner_rows):
                fields = (row.get('Producer', ''), row.get('Production', ''), bool(row.get('Verdict')))
                if fields in known:
                    continue
                known.add(fields)
                with guard_record(path, sources, entry=row['#'], stage='owner lookup') as readable:
                    if not readable:
                        continue
                    tab = routing.owner_and_production(path, row).owner.tab
                    owner = next((member for member in members.rows if member.name == tab), None)
                    identity = owner.id if owner is not None else staff.StaffId(tab)
                    owner_options[identity] = owner_name(identity, members)
        list_items: list[ReviewItem] = []
        with guard_source(path, sources, change_list=document is not None, stage='change routing'):
            for row in chain(snapshot.pending, snapshot.reviewed):
                key = item_changes.qualified(path.stem.removeprefix(change_review.PREFIX), row['#'])
                if not selection.includes(path, key):
                    continue
                delivery_path = change_routing.delivery_path(root, path, row['#'])
                with guard_record(delivery_path, sources, entry=row['#'], stage='change delivery') as readable:
                    if not readable:
                        continue
                    if row.get('Verdict') and ReviewState.DONE not in states:
                        continue
                    if not row.get('Verdict') and states == (ReviewState.DONE,):
                        continue
                    fields = (_read_change_delivery_fields(delivery_path, sources)
                              if delivery_names is None or delivery_path.name in delivery_names else None)
                    fields = change_history_fields(path, row['#'], fields)
                    slots = decode_change_delivery(fields)
                    state = change_state(row, slots)
                    retry_ask = False
                    question = slots.question
                    if (state == ReviewState.WAITING and isinstance(question, delivery_state.OpenQuestion)
                            and not isinstance(question, OpenFeedback) and not change_on_list(row)):
                        closeout = _read_change_delivery_fields(refusal_answer_index.closeout_path(delivery_path), sources)
                        if isinstance(closeout, dict) and failed_question(
                                cast(dict[str, object], closeout), row["#"], question, lambda: slots.verdict):
                            retry_ask = True
                            state = ReviewState.OPEN
                    if state not in states:
                        continue
                    with guard_record(path, sources, entry=row['#'], stage='change assignment') as assigned:
                        if not assigned:
                            continue
                        assignment = routing.owner_and_production(path, row)
                        if scope_queue is None:
                            tab = assignment.owner.tab
                            doc = routing.production(tab)
                            queue_source = (tab, path if doc is None else doc)
                            if queue_source not in queues:
                                current = change_review.scope_list(doc, record=members, sources=sources) if doc is not None else path
                                queue = change_queue_name(doc, members, current) if doc is not None else change_review.queue(path)
                                queues[queue_source] = queue, current
                            queue, current = queues[queue_source]
                        else:
                            queue, current = scope_queue
                        recipients = validation_recipients(fields) if state == ReviewState.VALIDATING else ()
                        handed_at = delivery_time(fields, 'handed_at')
                        answered_at = delivery_time(fields, 'answered_at') or question_path.NO_ANSWER_TIME
                        answer_owner = cast(dict[str, object], fields).get("answered_by") if isinstance(fields, dict) else None
                        answered_by = staff.StaffId(answer_owner) if isinstance(answer_owner, str) else NO_SAVED_CHANGE_ANSWERER
                        list_items.append(change_item(path, row, assignment, members, queue, current, slots,
                                                      zone=zone, retry_ask=retry_ask, handed_at=handed_at, validators=recipients,
                                                      answered_at=answered_at, answered_by=answered_by,
                                                      sources=sources if document is not None else None))
            found.extend(list_items)
    return found


def pending_question_answer(record: update_registration.QuestionRecord, pending: update_registration.PendingFollowup,
                            members: staff.StaffSnapshot) -> StaffAnswerDue | QuestionAnswerStatus:
    """Use the saved recipient or resolve the relay for an older follow-up."""
    if 'recipient' in pending:
        return StaffAnswerDue(pending['recipient'])
    if 'review_submission' in record.item:
        return StaffAnswerDue(record.owner)
    try:
        scope = update_registration.question_scope(record.owner, members)
    except (Refusal, update_registration.RegistrationFailure):
        return QuestionAnswerStatus.NO_ANSWER_DUE

    relay = update_registration.question_relay(record, scope, update_registration.QuestionStaff.for_record(members))
    return StaffAnswerDue(relay.recipient_or_owner(record.owner))


def question_item(record: update_registration.QuestionRecord, members: staff.StaffSnapshot, *,
                  unowned: bool = False, zone: ZoneInfo | None = None) -> ReviewItem:
    owner, fields, path = record.owner, record.item, record.path
    parsed = record.parsed_snapshot()
    zone = zone or user_zone()
    filed = aware(parsed.since, zone)
    entry = update_registration.ranked_question_entry(owner, fields, parsed)
    asker = staff.StaffId(fields.get('asked_by', ''))
    state = question_state(record)
    local_later = update_registration.outstanding_later(parsed.timing)
    later = aware(local_later, zone) if isinstance(local_later, datetime) else local_later
    saved_log = dated_review_log(fields.get('review_log', ''), zone)
    exchanges = fields.get('followups', [])
    asker_name = name(asker, members)
    raw_positions = fields.get('reply_log_positions', {})
    positions = {index: position for index in range(len(exchanges))
                 if 0 <= (position := raw_positions.get(str(index), -1)) < len(saved_log)
                 and saved_log[position].words.startswith('Answer: ')}
    positioned = set(positions.values())
    named_answers = {event.feedback_request_id.removeprefix('answer:'): index
                     for index, event in enumerate(saved_log)
                     if event.feedback_request_id and event.words.startswith('Answer: ') and index not in positioned}
    for index, exchange in enumerate(exchanges):
        identifier = exchange.get('question_id', '')
        if index not in positions and identifier in named_answers:
            positions[index] = named_answers[identifier]
    legacy_response = ('review_submission' in fields and 'followup' not in fields and bool(exchanges)
                       and len(exchanges) - 1 not in positions and not exchanges[-1].get('question_id'))
    linked_answers = set(positions.values())
    legacy_events = {index: event for index, event in enumerate(saved_log)
                     if index not in linked_answers and (legacy_response or not event.feedback_request_id)}
    # Keep the legacy display when an event has no link to an exchange.
    response = review_submissions.question_response(record, tuple(legacy_events.values()))
    logs = [ReviewLog(filed, asker_name, 'Asked') if response is None else ReviewLog(filed, 'you', 'Asked from New item')]
    legacy_words = {event.words.casefold() for event in legacy_events.values()}
    prompt_prefixes = ('question: ', 'followup: ')
    named_prompts = {event.feedback_request_id for event in saved_log
                     if event.words.casefold().startswith(prompt_prefixes) and event.feedback_request_id}
    body_answer_events: set[int] = set()
    body_log_positions: set[int] = set()
    followup_log_copies: list[FollowupLogCopy] = []
    for index, exchange in enumerate(exchanges):
        if (response is None or index != 0) and exchange.get('question_id', '') not in named_prompts and not any(
                (prefix + exchange['followup']).casefold() in legacy_words for prefix in prompt_prefixes):
            logs.append(ReviewLog(filed, 'nate', exchange['followup']))
        in_body = response is None or index == len(exchanges) - 1
        answer = 'Answer: ' + exchange['reply']
        if index in positions:
            position = positions[index]
            event = saved_log[position]
            if in_body and event.words == answer:
                body_log_positions.add(position)
                if response is not None:
                    response = replace(response, answered_at=event.time)
        elif answer.casefold() not in legacy_words:
            if in_body:
                body_answer_events.add(len(logs))
            stamp = exchange.get('replied_at')
            followup_log_copies.append(FollowupLogCopy(index, len(logs)))
            logs.append(ReviewLog(moment(stamp, zone) if stamp is not None else filed, asker_name, exchange['reply']))
    if response is not None and len(exchanges) - 1 not in positions:
        body_log_positions.update(index for index, event in legacy_events.items()
                                  if event.time == response.answered_at and event.who == owner
                                  and event.words == 'Answer: ' + response.answer)
    pending = fields.get('followup')
    if isinstance(parsed.timing, update_registration.AwaitingReply) and pending is not None:
        prompt = pending['text']
        encoded_prompts = {prefix + prompt.casefold() for prefix in prompt_prefixes}
        if not any(event.words.casefold() in encoded_prompts for event in saved_log):
            logs.append(ReviewLog(aware(parsed.timing.sent, zone), 'nate', prompt))
    body_answer_events.update(len(logs) + position for position in body_log_positions)
    logs.extend(saved_log)
    saved_answer_time = fields.get('answered_at')
    status_time = question_path.answer_time(
        moment(saved_answer_time, zone) if saved_answer_time is not None else question_path.NO_ANSWER_TIME, saved_log)
    source = UnownedQuestionSource(record) if unowned else QuestionSource(record)
    key = question_record_key(record)
    review_id = fields.get('review_id', path.stem)
    identity = name(owner, members)+'/'+review_id if review_id else ''
    opened = update_registration.OpenItem(name(owner, members), parsed, name(asker, members) if asker else '')
    kind = ReviewType.QUESTION if response is None else ReviewType.RESPONSE
    actions = ('answer', 'feedback', 'question') if response is None else ('read', 'question')
    answer_due: QuestionAnswerStatus | StaffAnswerDue = QuestionAnswerStatus.NO_ANSWER_DUE
    if not unowned and kind is ReviewType.QUESTION:
        if state is ReviewState.WAITING and pending is not None:
            answer_due = pending_question_answer(record, pending, members)
        elif state is ReviewState.OPEN and 'review_submission' not in fields:
            answer_due = QuestionAnswerStatus.NATE_OWES_ANSWER
    return ReviewItem(key, identity, kind, owner, asker, fields['text'], state,
        ReviewTimes(filed, max(event.time for event in logs), later), tuple(logs),
        actions if state != ReviewState.DONE and not unowned else (), source, entry.urgency, '',
        update_registration.question_queue_name(owner), entry.key, entry.after, entry.value, opened.line(),
        review_events.waiting_why(fields.get('waiting_why', '')), response, status_time, frozenset(body_answer_events),
        followup_log_copies=tuple(followup_log_copies), question_answer_due=answer_due)


def store_paths(folders: tuple[Path, ...], sources: list[Path] | None, *,
                names: set[str] | None = None) -> Iterator[Path]:
    """Watch each store and archive before reading its paths."""
    seen: set[Path] = set()
    for folder in folders:
        with guard_source(folder, sources, stage='store paths'):
            paths = (snapshot_store_paths(folder, sources, names=names) if isinstance(sources, ReviewSourceStamps)
                     else record_store.stored_paths((folder,), sources=sources, strict=sources is not None))
            for path in paths:
                if path not in seen and (names is None or path.name in names):
                    seen.add(path)
                    yield path


def snapshot_store_paths(folder: Path, sources: ReviewSourceStamps, *,
                         names: set[str] | None = None) -> Iterator[Path]:
    yield from sources.record_files(folder, names=names)
    for archive in record_store.archive_folders((folder,)):
        yield from sources.record_files(archive, recursive=True, names=names)


def question_items(members: staff.StaffSnapshot, documents: tuple[Path, ...], *, zone: ZoneInfo,
                   owners: tuple[staff.StaffRow, ...] = (), sources: list[Path] | None = None,
                   include_unowned: bool = True,
                   states: tuple[ReviewState, ...] = REVIEW_STATES,
                   kinds: tuple[ReviewType, ...] = QUESTION_TYPES,
                   owner_options: dict[staff.StaffId, str] | None = None,
                   selection: ReviewSelection = ALL_RECORDS, retain_moved_questions: bool = False,
                   count_shared_legacy: bool = False,
                   history_scope: record_store.HistoryScope = record_store.HistoryScope.ALL,
                   selected_questions: Mapping[staff.StaffId, set[str]] | None = None,
                   lookup: ReviewShownId | AllReviewRecords = ALL_RECORDS,
                   document_lines: Mapping[Path, list[str]] | None = None) -> list[ReviewItem]:
    selected = owners or tuple(member for member in members.rows if member.kind == 'producer' or
        member.kind == 'showrunner' and (include_unowned or
            isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc)) and member.doc.path in documents))
    if isinstance(selection, ExactReviewRecord):
        selected = tuple(member for member in selected if member.id == selection.owner)
        if not owners and not selected:
            member = members.by_id(selection.owner)
            if member is not None and member.kind in ('test_producer', 'test_showrunner'):
                selected = (member,)
    found: list[ReviewItem] = []
    identities_found: set[staff.StaffId] = set()
    statuses = tuple(status for status in ('open', 'closed')
                     if (retain_moved_questions or ReviewState.DONE in states if status == 'closed'
                         else states != (ReviewState.DONE,)))

    def append(record: update_registration.QuestionRecord, *, unowned: bool = False) -> None:
        if selected_questions is not None and record.owner not in selected_questions:
            return
        if question_state(record) not in states and not (
                retain_moved_questions and any(list_move_event(event)
                                               for event in review_events.decode(record.item.get('review_log', '')))):
            return
        if (not selection.includes(record.path, question_record_key(record))
                and not selection.includes(record.path, f'question/{record.owner}/{record.path.name}')):
            return
        item = question_item(record, members, unowned=unowned, zone=zone)
        if item.type in kinds:
            found.append(item)

    scopes: dict[Path, list[staff.StaffId]] = {}
    archive_owners: dict[Path, set[staff.StaffId]] = {}
    unowned_ids: set[staff.StaffId] = set()
    other_owners: dict[staff.StaffId, Path | None] = {}
    other_scopes: dict[Path, list[staff.StaffId]] | None = None
    other_archives: set[Path] = set()

    def add_owner(index: dict[Path, list[staff.StaffId]], identity: staff.StaffId, document: Path | None) -> None:
        start = len(sources) if isinstance(sources, QuestionQueueSources) else 0
        location = document if document is not None else state_root()
        current: tuple[Path, ...] = ()
        if document is not None:
            with guard_source(document, sources, skip=(FileNotFoundError,), stage='question folder'):
                lines = document_lines.get(document) if document_lines is not None else None
                folder = update_registration.question_folder(document, members, lines=lines)
                if isinstance(folder, update_registration.QuestionFolder):
                    current = (folder.path,)
        with guard_source(location, sources, skip=(FileNotFoundError,), reports_load=True):
            for folder in record_store.known_folders(record_store.RecordKind.QUESTION, identity, current,
                                                     document=document, strict=sources is not None, sources=sources,
                                                     history_scope=history_scope):
                index.setdefault(folder, []).append(identity)
        if isinstance(sources, QuestionQueueSources):
            sources.capture(sources.stores, (identity,), start)

    def index_owner(identity: staff.StaffId, document: Path | None) -> None:
        if isinstance(lookup, ReviewShownId):
            wanted = lookup.matches_owner(identity, members)
        else:
            wanted = selected_questions is None or identity in selected_questions
        if wanted:
            add_owner(scopes, identity, document)
        elif history_scope is record_store.HistoryScope.ALL:
            other_owners[identity] = document

    def shared_store(path: Path, owner: staff.StaffId) -> bool:
        """Index other owners only when a legacy Question needs proof of ownership."""
        if any(identity != owner for identity in scopes.get(path.parent, ())):
            return True
        if any(archive_owners.get(parent, set()) - {owner} for parent in path.parents):
            return True
        nonlocal other_scopes
        if other_scopes is None:
            other_scopes = {}
            for identity, document in other_owners.items():
                add_owner(other_scopes, identity, document)
            other_archives.update(record_store.archive_folders(other_scopes))
        return path.parent in other_scopes or not other_archives.isdisjoint(path.parents)

    def index_paths(whole_queues: set[staff.StaffId]) -> dict[Path, list[staff.StaffId]]:
        paths: dict[Path, list[staff.StaffId]] = {}
        for folder, identities in scopes.items():
            start = len(sources) if isinstance(sources, QuestionQueueSources) else 0
            names = None if selected_questions is None or not whole_queues.isdisjoint(identities) else {
                name for owner in identities for name in selected_questions[owner]}
            for identity in identities:
                for path in update_registration.list_question_paths(identity, sources):
                    if names is None or path.name in names:
                        paths.setdefault(path, []).append(identity)
            for path in store_paths((folder,), sources, names=names):
                paths.setdefault(path, []).extend(identities)
            if isinstance(sources, QuestionQueueSources):
                sources.capture(sources.searches, identities, start)
        return paths

    if isinstance(selection, ExactReviewRecord):
        if include_unowned and not selected:
            unowned_ids.add(selection.owner)
        paths = {selection.path: [selection.owner]}
    else:
        for owner in selected:
            doc = record_store.local_document(owner)
            if (base_kind(owner.kind) == 'showrunner' and doc is None and isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
                    and not include_unowned):
                print(f'questions: {owner.name}: ownership evidence is unavailable', file=sys.stderr)
                continue
            index_owner(owner.id, doc)
        if include_unowned:
            with guard_source(record_store.list_root() / "review-folders", sources, stage='question stores'):
                registered = record_store.store_owners(record_store.RecordKind.QUESTION, members,
                                                       strict=sources is not None, sources=sources)
                for identity, member in registered.items():
                    if member is None or base_kind(member.kind) not in ('showrunner', 'producer'):
                        unowned_ids.add(identity)
                        index_owner(identity, None)
        paths = index_paths(set())
        if history_scope is record_store.HistoryScope.ALL and (
                selected_questions is not None or not isinstance(lookup, AllReviewRecords)):
            for folder, identities in scopes.items():
                for archive in record_store.archive_folders((folder,)):
                    archive_owners.setdefault(archive, set()).update(identities)
        if selected_questions is not None:
            matches = {owner: set[str]() for owner in selected_questions}
            duplicates: set[staff.StaffId] = set()
            for path, identities_in_path in paths.items():
                for owner in dict.fromkeys(identities_in_path):
                    if path.name in selected_questions.get(owner, ()):
                        if path.name in matches[owner]:
                            duplicates.add(owner)
                        matches[owner].add(path.name)
            # Use the whole owner queue when a second copy can change the order.
            if duplicates:
                paths = {path: ids for path, ids in index_paths(duplicates).items() if any(
                    owner in duplicates or path.name in selected_questions[owner] for owner in ids)}
    for path, identities_in_path in paths.items():
        with guard_record(path, sources, skip=(FileNotFoundError,), stage='question record') as readable:
            if not readable:
                continue
            allowed = tuple(dict.fromkeys(identities_in_path))
            # Another ref can link this store to a second owner.
            legacy_owner = allowed[0] if len(allowed) == 1 and history_scope is record_store.HistoryScope.ALL else ''
            # _list_issue reads the owner from the validated registration. It never needs the folder as proof.
            if (legacy_owner and not update_registration.list_question_path(path)
                    and (selected_questions is not None or not isinstance(lookup, AllReviewRecords))):
                fields = record_store.read_index_header(path, sources, keys=frozenset(('record_type', 'production_id')))
                header = Issue(path, fields)
                if (header.value('record_type') == 'question' and not header.value('production_id')
                        and shared_store(path, legacy_owner)):
                    legacy_owner = ''
            shared = count_shared_legacy and len(allowed) > 1
            for record in update_registration.selected_question_records(
                    [path], statuses, identities_found, sources, legacy_owner, strict=sources is not None,
                    allowed_owners=(*allowed, staff.StaffId('')) if shared else allowed,
                    shown_id=lookup.identity if isinstance(lookup, ReviewShownId) else '',
                    index_only=isinstance(sources, ReviewSourceStamps)):
                if not record.owner and history_scope is record_store.HistoryScope.CHECKOUT:
                    continue
                if shared and not record.owner:
                    for owner in allowed:
                        append(replace(record, owner=owner))
                else:
                    append(record, unowned=record.owner in unowned_ids)
    if owner_options is not None:
        for identity in identities_found:
            member = members.by_id(identity)
            owner_options[identity] = owner_name(identity, members) if member is not None else OWNER_UNAVAILABLE
    return found


def question_moved(item: ReviewItem) -> bool:
    source = item.source
    return isinstance(source, (QuestionSource, UnownedQuestionSource)) and any(
        list_move_event(event) for event in review_events.decode(source.record.item.get('review_log', '')))


def _cold_question(item: ReviewItem, stamps: Mapping[Path, record_store.FileStamp]) -> ReviewItem:
    source = item.source
    if (item.state is ReviewState.DONE and isinstance(source, (QuestionSource, UnownedQuestionSource))
            and not question_moved(item) and (revision := stamps.get(source.record.path)) is not None
            and revision != record_store.MISSING_STAMP):
        details = source.record.item.get("review_submission")
        origin = new_item_dialog.read_submission(details) if details else new_item_dialog.NoReviewSubmission()
        return replace(item, title='', text='', log=(), response=None, followup_log_copies=(),
                       body_answer_events=frozenset(),
                       source=ColdQuestionSource(source.record.path, revision,
                                                 isinstance(source, UnownedQuestionSource), origin))
    return item


def read_cold_question(item: ReviewItem, members: staff.StaffSnapshot, zone: ZoneInfo) -> ReviewItem:
    """Read the body from the same source revision as the queue row."""
    source = item.source
    if not isinstance(source, ColdQuestionSource):
        return item
    if record_store.file_stamp(source.path) != source.revision:
        raise record_store.ReviewSourceRevisionChanged(str(source.path))
    record = update_registration.read_question_record(source.path, item.owner, index_only=True)
    if record_store.file_stamp(source.path) != source.revision or question_record_key(record) != item.key:
        raise record_store.ReviewSourceRevisionChanged(str(source.path))
    return replace(question_item(record, members, unowned=source.unowned, zone=zone), times=item.times)


class QuestionQueueRead(Enum):
    FROM_DISK = 'Read the Question stores from disk.'


@dataclass(frozen=True)
class QuestionQueueProjection:
    """Keep the complete Question queue and its read inputs."""

    members: staff.StaffSnapshot
    zone: ZoneInfo
    records: tuple[ReviewItem, ...]
    sources: QuestionQueueSources
    view: record_store.ListView = field(default_factory=record_store.list_view)

    def applies(self, members: staff.StaffSnapshot, zone: ZoneInfo) -> bool:
        return self.view == record_store.list_view() and self.members == members and self.zone == zone and not self.sources.notices

    def current(self, members: staff.StaffSnapshot, zone: ZoneInfo) -> bool:
        if not self.applies(members, zone):
            return False
        try:
            return all(record_store.file_stamp(path) == stamp for path, stamp in self.sources.before_read.items())
        except OSError:
            return False


@dataclass(frozen=True)
class CompletedQuestionLinks:
    """Keep the selected keys and the records needed to order duplicate copies."""

    keys: frozenset[str] = frozenset()
    candidates: tuple[ReviewItem, ...] = ()


class QuestionQueueCache:
    """Share a complete Question read across snapshot builds and linked reads."""

    def __init__(self) -> None:
        self._projection: QuestionQueueProjection | QuestionQueueRead = QuestionQueueRead.FROM_DISK

    def read(self, members: staff.StaffSnapshot, documents: tuple[Path, ...], zone: ZoneInfo,
             sources: ReviewSourceStamps) -> list[ReviewItem]:
        saved = self._projection
        if isinstance(saved, QuestionQueueProjection) and saved.current(members, zone):
            sources.include_read(saved.sources)
            return [self.refresh_legacy_route(item, members) for item in saved.records]
        inputs = QuestionQueueSources(sources)
        records = question_items(members, documents, zone=zone, sources=inputs)
        sources.include_read(inputs)
        # Capture uses these lists only while reading the Question stores.
        inputs.folder_entries.clear()
        inputs.clear()
        compact = tuple(_cold_question(item, inputs.before_read) for item in records)
        self._projection = QuestionQueueProjection(members, zone, compact, inputs)
        return list(compact)

    @staticmethod
    def refresh_legacy_route(item: ReviewItem, members: staff.StaffSnapshot) -> ReviewItem:
        source = item.source
        if (isinstance(source, QuestionSource) and item.type is ReviewType.QUESTION
                and item.state is ReviewState.WAITING and (pending := source.record.item.get('followup')) is not None
                and 'recipient' not in pending and 'review_submission' not in source.record.item):
            return replace(item, question_answer_due=pending_question_answer(source.record, pending, members))
        return item

    def completed_links(self, members: staff.StaffSnapshot, zone: ZoneInfo, keys: frozenset[str],
                        sources: ReviewSourceStamps) -> CompletedQuestionLinks:
        """Supply closed Question links when the complete read proves there is no open copy."""
        saved = self._projection
        if not isinstance(saved, QuestionQueueProjection) or not saved.applies(members, zone):
            return CompletedQuestionLinks()
        copies: dict[str, list[ReviewItem]] = {}
        for item in saved.records:
            if item.key in keys:
                copies.setdefault(item.key, []).append(item)
        closed = {key: candidates for key, candidates in copies.items()
                  if all(item.state is ReviewState.DONE for item in candidates)}
        by_owner: dict[staff.StaffId, dict[Path, str]] = {}
        for key, candidates in closed.items():
            item = candidates[0]
            member = members.by_id(item.owner)
            if len(candidates) == 1 and member is not None and member.kind in ('producer', 'showrunner'):
                by_owner.setdefault(item.owner, {})[source_path(item)] = key
        completed = {links[path] for owner, links in by_owner.items()
                     for path in saved.sources.linked_inputs(owner, links, sources)}
        duplicates: set[staff.StaffId] = set()
        if closed.keys() - completed and saved.current(members, zone):
            sources.include_read(saved.sources)
            completed.update(closed)
            duplicates.update(closed[key][0].owner for key in completed if len(closed[key]) > 1)
        try:
            candidates = tuple(read_cold_question(item, members, zone) if item.key in completed else item
                               for item in saved.records if item.key in completed or item.owner in duplicates)
        except (OSError, ValueError):
            return CompletedQuestionLinks()
        return CompletedQuestionLinks(frozenset(completed), candidates)


class AllInvestigationHistory(Enum):
    RETAIN = 'Read all Investigation records allowed by the requested states.'


@dataclass(frozen=True)
class LinkedInvestigationHistory:
    """Keep completed Investigations with a List link or a saved List move."""

    keys: frozenset[str]


def investigation_items(members: staff.StaffSnapshot, *, owners: tuple[staff.StaffId, ...] = (),
                        sources: list[Path] | None = None,
                        states: tuple[ReviewState, ...] = REVIEW_STATES,
                        kinds: tuple[ReviewType, ...] = INVESTIGATION_TYPES,
                        owner_options: dict[staff.StaffId, str] | None = None,
                        selection: ReviewSelection = ALL_RECORDS, zone: ZoneInfo | None = None,
                        history: LinkedInvestigationHistory | AllInvestigationHistory = AllInvestigationHistory.RETAIN,
                        linked_ids: Mapping[staff.StaffId, set[str]] | None = None
                        ) -> list[ReviewItem]:
    zone = zone or user_zone()
    root = record_store.list_root()
    selected = owners
    listed: dict[staff.StaffId, list[Path]] = {}
    with guard_source(root, sources, stage='investigation root'):
        if isinstance(selection, ExactReviewRecord):
            selected = (staff.StaffId(selection.key.split('/')[1]),)
        elif linked_ids is not None:
            selected = owners or tuple(linked_ids)
            wanted = frozenset(number for numbers in linked_ids.values() for number in numbers if number.startswith("L"))
            listed = investigation.report_paths_for_items(wanted, sources=sources)
        else:
            listed = investigation.list_paths_by_owner(sources=sources)
            if not selected:
                previous = record_store.store_owners(record_store.RecordKind.INVESTIGATION,
                                                     strict=sources is not None, sources=sources)
                selected = tuple(sorted(set(previous).union(listed)))
    found: list[ReviewItem] = []
    for identity in selected:
        folder = record_store.view_store_path(investigation.folder(identity))
        with guard_source(folder, sources, stage='investigation folder'):
            if isinstance(selection, ExactReviewRecord):
                paths = (selection.path,)
            else:
                folders = record_store.known_folders(record_store.RecordKind.INVESTIGATION, identity,
                                                    strict=sources is not None, sources=sources)
                paths = (*store_paths(folders, sources), *listed.get(identity, ()))
            for path in paths:
                if sources is not None and not isinstance(sources, ReviewSourceStamps):
                    sources.append(path)
                with guard_record(path, sources, skip=(FileNotFoundError, list_destination.InvestigationError),
                                  stage='investigation record') as readable:
                    if not readable or not path.is_file():
                        continue
                    if new_records.list_path(path):
                        if linked_ids is not None and path.stem not in linked_ids[identity]:
                            continue
                        record = investigation.read_review_record(path)
                        if isinstance(sources, ReviewSourceStamps):
                            track_reply_proof(sources, record.submission, record.id)
                    elif (isinstance(sources, ReviewSourceStamps) or isinstance(history, LinkedInvestigationHistory)
                            or linked_ids is not None):
                        with path.open(encoding='utf-8', newline='\n') as stream:
                            try:
                                header = issue_store.numbered_header_fields(issue_store.read_numbered_header(stream))
                                number, state = header['id'].text, header['state'].text
                                fields = {key: value.text for key, value in header.items()}
                                kind = investigation.InvestigationKind(fields.get('kind', 'investigation'))
                                recorded_owner = record_store.record_owner(record_store.RecordKind.INVESTIGATION,
                                    Issue(path, {'owner': [fields['owner']]} if 'owner' in fields else {}), identity)
                                if recorded_owner != identity:
                                    raise ValueError('record identity differs from its path')
                                presence = investigation.InvestigationReviewPresence(
                                    fields.get('review_presence', investigation.InvestigationReviewPresence.LISTED))
                                if (investigation_review_type(kind) not in kinds or (
                                        presence is investigation.InvestigationReviewPresence.REMOVED
                                        and not (isinstance(selection, ExactReviewRecord)
                                                 and fields.get('list_destination')))):
                                    continue
                                if linked_ids is not None and number not in linked_ids[identity]:
                                    continue
                                if state == investigation.InvestigationState.READ:
                                    if ReviewState.DONE not in states:
                                        continue
                                    if (isinstance(history, LinkedInvestigationHistory)
                                            and f'investigation/{identity}/{number}' not in history.keys
                                            and 'list_destination' not in header and 'list_move' not in header):
                                        continue
                                if (isinstance(sources, ReviewSourceStamps)
                                        and (encoded := header.get('review_submission')) is not None):
                                    proof = new_item_dialog.saved_submission_proof_identity(encoded.text, number)
                                    if proof is not None:
                                        sources.append(record_store.view_store_path(reply_proofs.path_for(proof)))
                                content = record_store.RecordText(fields, issue_store.read_numbered_body(stream))
                            except (ValueError, KeyError) as error:
                                raise list_destination.InvestigationError(f'{path}: {error}') from error
                        record = investigation.read_review_record(path, content=content)
                    else:
                        if ReviewState.DONE not in states:
                            fields = issue_store.frontmatter(path, sources=sources, keys=frozenset({'state'}))
                            if fields.get('state') == [investigation.InvestigationState.READ]:
                                continue
                        record = investigation.read_review_record(path)
                    if (record.owner != identity or investigation_type(record) not in kinds
                            or record.review_presence is investigation.InvestigationReviewPresence.REMOVED
                            and not (isinstance(selection, ExactReviewRecord)
                                     and isinstance(record.list_destination, list_destination.ListDestination))):
                        continue
                    if owner_options is not None:
                        for owner in (record.source_owner, owner_for(identity, members)):
                            owner_options[owner] = owner_name(owner, members)
                    if investigation_state(record) in states:
                        found.append(investigation_item(record, members, path, zone=zone))
    return found


def investigation_type(record: investigation.Investigation) -> ReviewType:
    return investigation_review_type(record.kind)


def investigation_review_type(kind: investigation.InvestigationKind) -> ReviewType:
    return ReviewType.BUG if kind is investigation.InvestigationKind.BUG else ReviewType.INVESTIGATION


def on_list(item: ReviewItem) -> bool:
    """Check if a verified List row replaces this Review card."""
    return isinstance(item.moved_report, list_destination.ListDestination) or (
        isinstance(item.exchange_handoff, FiledReviewExchange) and item.exchange_handoff.hides_card)


def list_move_event(event: ReviewLog) -> bool:
    words = cast(object, event.words)
    return (event.who == 'nate' and isinstance(words, str)
            and re.fullmatch(r'moved to List item [1-9][0-9]*', words) is not None)


def change_on_list(row: dict[str, str]) -> bool:
    return any(list_move_event(event) for event in review_events.decode(row.get('Review log', '')))


def pending_list_move(item: ReviewItem) -> investigation.ListFilingMode | investigation.NoListMove:
    source = item.source
    if isinstance(source, InvestigationSource) and isinstance(pending := source.record.list_move, investigation.PendingListMove):
        return pending.mode
    return investigation.NoListMove.ABSENT


def can_move_wait(item: ReviewItem) -> bool:
    return (item.state in (ReviewState.WAITING, ReviewState.VALIDATING)
            and not on_list(item) and pending_list_move(item) is investigation.NoListMove.ABSENT)


def list_reply(item: ReviewItem) -> str:
    """Read the latest reply that the List still needs from Review."""
    source = item.source
    handoff = item.exchange_handoff
    if isinstance(source, ChangeSource):
        question = source.slots.question
        if not isinstance(question, delivery_state.AnsweredQuestion):
            return ''
        return '' if isinstance(handoff, FiledReviewExchange) and handoff.filed_slot_id == question.question_id else question.answer
    if isinstance(handoff, FiledReviewExchange) and handoff.filed_investigation_answer:
        return ''
    filed_copies = item.filed_followup_log_indices
    for index in reversed(range(len(item.log))):
        words = item.log[index].words
        if index in filed_copies or (isinstance(handoff, FiledReviewExchange) and index in handoff.answer_events):
            return ''
        if words.startswith('Answer: '):
            return words.removeprefix('Answer: ')
        if index in item.body_answer_events:
            return words
    return ''


def validation_request_words(feedback: str) -> str:
    return 'validate' + (': ' + feedback if feedback else '')


def validation_log_start(row: dict[str, str], pending_request: str = '') -> ValidationLogStart:
    """Start at the next log entry after the validation request."""
    events = review_events.decode(row.get('Review log', ''))
    if pending_request and not any(
            (event.who, event.words, event.feedback_request_id) == ('nate', pending_request, '')
            for event in events[-1:]):
        return ValidationLogStart(len(events)+1)
    return ValidationLogStart(len(events))


def validation_problem(item: ReviewItem, list_number: int, start: ValidationLogStart | LegacyValidationLog) -> str:
    """Read the problem for the validation that moved to this List item."""
    source = item.source
    if not isinstance(source, ChangeSource):
        return ''
    log = review_events.decode(source.row.get('Review log', ''))
    if isinstance(start, ValidationLogStart):
        events = iter(log[start.first_result_index:])
    else:
        marker = f'moved to List item {list_number}'
        events = iter(log)
        for event in events:
            if event.who == 'nate' and event.words == marker:
                break
        else:
            return ''

    problem = ''
    for event in events:
        if event.words.partition(':')[0] == 'validate':
            break
        if event.words.startswith(change_review.VALIDATION_FAULT_PREFIX):
            problem = event.words.removeprefix(change_review.VALIDATION_FAULT_PREFIX)
    return problem


def investigation_item(record: investigation.Investigation, members: staff.StaffSnapshot, path: Path, *,
                       zone: ZoneInfo | None = None) -> ReviewItem:
    zone = zone or user_zone()
    filed = moment(record.filed, zone)
    answered_at = moment(record.answered, zone) if record.answered else question_path.NO_ANSWER_TIME
    logs = [ReviewLog(filed, name(record.owner, members), 'Filed')]
    if isinstance(answered_at, datetime) and not any(entry.words.startswith('Answer: ') for entry in record.log):
        logs.append(ReviewLog(answered_at, name(record.owner, members), 'Answer ready'))
    if record.read and not any(entry.words.startswith(('Marked read','feedback sent:')) for entry in record.log):
        logs.append(ReviewLog(moment(record.read, zone), 'nate', 'Marked read'))
    logs.extend(replace(event, time=aware(event.time, zone)) if event.time.tzinfo is None else event for event in record.log)
    state = investigation_state(record)
    owner = owner_for(record.owner, members)
    key = investigation_record_key(record)
    identity_text = name(record.owner, members)+'/'+record.id
    return ReviewItem(key, identity_text, investigation_type(record), owner, record.source_owner, record.title, state,
        ReviewTimes(filed, logs[-1].time), tuple(logs),
        ('read', 'feedback', 'question') if state != ReviewState.DONE else (), InvestigationSource(record, path),
        queue='investigation-'+owner, queue_key=key,
        text=record.display_title+'\n'+record.question+'\n\nAnswer\n'+record.answer,
        waiting_why=review_events.waiting_why(record.waiting_why),
        answer_time=question_path.answer_time(answered_at, tuple(logs)))


def proposal_state(issue: Issue) -> ReviewState:
    """Finish the user's review when a proposal is approved, declined, closed or answered on the page."""
    mark = review_mark(issue)
    if (issue.value('status') != 'open' or isinstance(proposal_progress(issue), InProgress)
            or isinstance(decision_answer(issue), DeclinedDecision) or mark == ReviewMark.DONE):
        return ReviewState.DONE
    return ReviewState.WAITING if mark == ReviewMark.WAITING else ReviewState.OPEN


def proposal_item(key: str, issue: Issue, owner: staff.StaffId, who: staff.StaffId, title: str, filed: datetime,
                  members: staff.StaffSnapshot, entry: urgency.Entry[proposals_table.Row] | None = None,
                  queue: str = '') -> ReviewItem:
    """Project one proposal issue with its page log and its actions."""
    state = proposal_state(issue)
    logs = (ReviewLog(filed,name(who,members),'Proposed'), *review_log(issue))
    identity = name(owner,members)+'/'+(issue.value('proposal_id') or issue.path.stem)
    actions = DECISION_ACTIONS if state != ReviewState.DONE else ()
    if entry is None:
        return ReviewItem(key,identity,ReviewType.PROPOSAL,owner,who,title,state,ReviewTimes(filed,logs[-1].time),logs,
                          actions,ProposalSource(issue),waiting_why=review_events.waiting_why(issue.value('waiting_why')))
    return ReviewItem(key,identity,ReviewType.PROPOSAL,owner,who,title,state,ReviewTimes(filed,logs[-1].time),logs,
                      actions,ProposalSource(issue),entry.urgency,'proposal/'+entry.after if entry.after else '',queue,
                      entry.key,entry.after,entry.value,proposals_table.proposal_text(entry),
                      review_events.waiting_why(issue.value('waiting_why')))



def proposal_path(path: Path) -> Path:
    """Use the same folder path for a filed Proposal and a scanned Proposal."""
    return path.parent.resolve() / path.name


def proposal_prerequisite(path: Path, dependency: str, eligible: Callable[[Path], bool],
                          matching_paths: Iterable[Path]) -> str:
    """Prefer the sibling. Otherwise use the last eligible path in sorted order."""
    if not dependency or Path(dependency).name != dependency or dependency == path.stem:
        return ''
    sibling = path.with_name(dependency+'.md')
    if eligible(sibling):
        return str(sibling)
    return max((str(candidate) for candidate in matching_paths
                if candidate != sibling and eligible(candidate)), default='')


def issue_item(issue: Issue, owner: staff.StaffId, members: staff.StaffSnapshot, *,
               zone: ZoneInfo, sources: list[Path] | None = None, prerequisite: Callable[[Path, str], str] | None = None) -> ReviewItem:
    """Project a proposal for the Review index and its body."""
    issue = Issue(proposal_path(issue.path), issue.fields)
    row = proposals_table.issue_row(issue, members, sources=sources)
    title = issue.value("title") if issue.value("record_key") or new_records.list_path(issue.path) else issue.path.stem
    key = proposal_key(issue)
    proposer = proposal_issue.proposal_proposer(issue, members)
    if not isinstance(row.progress, proposal_issue.AwaitingApproval):
        filed = moment(issue.value('date_created') or '1970-01-01', zone)
        return proposal_item(key, issue, owner, proposer or owner,
                             title, filed, members)
    after = prerequisite(issue.path, row.entry.after) if prerequisite is not None and row.entry.after else ''
    entry = replace(row.entry, after=after, item=row.entry.item._replace(proposal=title))
    filed = aware(entry.since, zone) if entry.since is not None else datetime(1970, 1, 1, tzinfo=zone)
    return proposal_item(key, issue, owner, proposer, title, filed,
                         members, entry, 'proposal-'+owner)


def question_record_key(record: update_registration.QuestionRecord) -> str:
    return update_registration.staff_question_source_key(record)


investigation_record_key = investigation.investigation_record_key


def proposal_key(issue: Issue) -> str:
    if key := issue.value("record_key"):
        return key
    if new_records.list_path(issue.path):
        return f"proposal/{proposal_issue.proposal_owner(issue)}/{issue.path.stem}"
    return f"proposal/{record_store.live_list_folder(issue.path)}"


def proposal_record_key(path: Path) -> str:
    if new_records.list_path(path):
        return proposal_key(proposal_issue.read_proposal(path))
    return f"proposal/{record_store.live_list_folder(path)}"


def submission_review_key(saved: review_submissions.SavedSubmission) -> str:
    """Name the saved record in the Review index."""
    record = saved.record
    if isinstance(record, update_registration.QuestionRecord):
        return question_record_key(record)
    if isinstance(record, Issue):
        # The saved path has no symbolic link in its folder, as the scanned record.
        return proposal_key(Issue(saved.path, record.fields))
    return investigation_record_key(record)


def submission_item(saved: review_submissions.SavedSubmission, members: staff.StaffSnapshot) -> ReviewItem:
    """Project the native record returned by Send."""
    record = saved.record
    if isinstance(record, update_registration.QuestionRecord):
        return question_item(record, members)
    if isinstance(record, Issue):
        return issue_item(record, saved.owner, members, zone=user_zone(), sources=[])
    return investigation_item(record, members, saved.path)


def is_open_proposal(issue: Issue) -> bool:
    return (issue.value('record_type') != 'question' and issue.value('status') == 'open'
            and PROPOSAL_TAG in issue.fields.get('tags', []))


def sent_proposal_origin(issue: Issue, sources: list[Path] | None = None) -> new_item_dialog.SubmissionOrigin:
    if issue.value('record_type') == 'proposal' and PROPOSAL_TAG in issue.fields.get('tags', []):
        if isinstance(sources, ReviewSourceStamps):
            track_reply_proof(sources, new_item_dialog.decode_submission(issue.value('review_submission')),
                              proposal_issue.submission_identity(issue))
        return proposal_issue.review_submission(issue)
    return new_item_dialog.NoReviewSubmission()


def proposal_belongs_to(issue: Issue, owner: staff.StaffId, proposers: set[staff.StaffId],
                        members: staff.StaffSnapshot, *, sent: bool) -> bool:
    proposer = proposal_issue.proposal_proposer(issue, members)
    legacy_owner = '' if sent else (owner if proposer in proposers else proposer)
    return proposal_issue.proposal_owner(issue, legacy_owner) == owner


def read_proposal_prerequisite(path: Path, dependency: str, owner: staff.StaffId,
                               proposers: set[staff.StaffId], retained: Path | None,
                               sources: list[Path] | None, members: staff.StaffSnapshot) -> str:
    """Check the sibling and the path retained by the snapshot."""
    def eligible(candidate: Path) -> bool:
        matches = False
        with guard_record(candidate, sources, skip=(OSError, UnicodeError, ValueError)) as readable:
            if not readable or not candidate.is_file():
                return False
            other = Issue(candidate, record_store.read_header(candidate, sources=sources, strict=True))
            source_loaded(sources, candidate)
            sent = isinstance(sent_proposal_origin(other, sources), new_item_dialog.ReviewSubmission)
            matches = (sent or is_open_proposal(other)) and proposal_belongs_to(other, owner, proposers, members, sent=sent)
        return matches

    matching = (retained,) if retained is not None and retained.stem == dependency else ()
    return proposal_prerequisite(path, dependency, eligible, matching)


def backlog_review_rows(path: Path, sources: list[Path] | None, *, exact: bool) -> Iterator[proposals_table.Row]:
    """Read linked files when the caller requires complete source reads."""
    if not exact and sources is not None and not isinstance(sources, ReviewSourceStamps):
        yield from (row for row in proposals_table.ledger_rows(path, sources=sources)
                    if row.state == proposals_table.REVIEW_STATE)
        return
    if sources is not None:
        sources.append(path)
    revision = record_store.file_stamp(path)
    if revision != record_store.MISSING_STAMP:
        yield from proposals_table.proposed_improvements(path, revision)


def improvement_item(path: Path, row: proposals_table.Row, owner: staff.StaffId,
                     members: staff.StaffSnapshot, zone: ZoneInfo, sources: list[Path] | None = None) -> ReviewItem:
    since = proposals_table.day(row.date, sources=sources)
    entry = urgency.Entry(f"{proposals_table.BACKLOG_KEY}{path}: {row.proposal}", row,
                          since=since, value=(proposals_table.UNSCORED,))
    filed = aware(since, zone) if since is not None else datetime(1970, 1, 1, tzinfo=zone)
    return ReviewItem('proposal/'+entry.key,row.proposal,ReviewType.PROPOSAL,owner,owner,row.proposal,
                      ReviewState.OPEN,ReviewTimes(filed,filed),(ReviewLog(filed,name(owner,members),'Proposed'),),(),
                      ProposalLedgerSource(path),entry.urgency,queue='proposal-'+owner,
                      queue_key=entry.key,value=entry.value,text=proposals_table.proposal_text(entry))


def proposal_items(members: staff.StaffSnapshot, documents: tuple[Path, ...], *,
                   sources: list[Path] | None = None, own: list[Issue] | None = None,
                   states: tuple[ReviewState, ...] = REVIEW_STATES,
                   owner_options: dict[staff.StaffId, str] | None = None,
                   include_registered: bool = False,
                   selection: ReviewSelection = ALL_RECORDS, zone: ZoneInfo | None = None,
                   shown_id: ReviewShownId | AllReviewRecords = ALL_RECORDS,
                   history_scope: record_store.HistoryScope = record_store.HistoryScope.ALL) -> list[ReviewItem]:
    zone = zone or user_zone()
    found: dict[str, ReviewItem] = {}
    scopes: dict[Path | staff.StaffId, staff.StaffId] = {}
    exact = isinstance(selection, ExactReviewRecord)
    retained_prerequisite = selection.prerequisite if exact else None
    for doc in documents:
        with guard_source(doc, sources, stage='proposal document'):
            member = members.by_doc(local_machine(), doc.resolve())
            if member is not None and (local_doc := record_store.local_document(member)) is not None:
                scopes[local_doc] = member.id
    if include_registered:
        with guard_source(record_store.list_root() / "review-folders", sources, stage='proposal folders'):
            if exact:
                registered: dict[staff.StaffId, staff.StaffRow | None] = {row.id: row for row in members.rows}
                _ = registered.setdefault(selection.owner, None)
            else:
                registered = record_store.store_owners(record_store.RecordKind.PROPOSAL, members,
                                                       strict=sources is not None, sources=sources)
            for owner, row in registered.items():
                if owner not in scopes.values() and (row is None or row.kind in ('showrunner', 'producer')):
                    scopes[owner] = owner
        for row in members.find(kind='producer'):
            _ = scopes.setdefault(row.id, row.id)
    if isinstance(shown_id, ReviewShownId):
        scopes = {scope: owner for scope, owner in scopes.items() if shown_id.matches_owner(owner, members)}

    on_list: list[Issue] = []
    if own is None:
        identity = selection.path.stem if exact and new_records.list_path(selection.path) else ""
        for saved, _ in proposal_issue.list_proposals(selection.owner if exact else None, identity):
            owner = proposal_issue.proposal_owner(saved)
            if include_registered and (not isinstance(shown_id, ReviewShownId) or shown_id.matches_owner(owner, members)):
                if owner not in scopes.values():
                    scopes[owner] = owner
            if owner in scopes.values() and selection.includes(saved.path):
                on_list.append(saved)
    paths_by_scope: dict[Path, list[Path | staff.StaffId]] = {}
    on_disk = own is None and not proposal_issue.moved()
    linked = isinstance(selection, ReviewRecordPaths)
    if on_disk and linked:
        # A List link holds the path, so this read searches no folder and no history. A prerequisite is in the same folder.
        paths_by_scope = {path: list(scopes) for path in selection.paths
                          if path.suffix == '.md' and record_store.in_record_scope(path)}
    elif on_disk:
        folders: dict[Path, list[Path | staff.StaffId]] = {}
        for scope, owner in scopes.items():
            if exact:
                if selection.key == proposal_record_key(selection.path):
                    paths_by_scope.setdefault(selection.path, []).append(scope)
                continue
            member = members.by_id(owner)
            doc = scope if isinstance(scope, Path) else record_store.local_document(member)
            current: tuple[Path, ...] = ()
            if member is not None and base_kind(member.kind) == 'producer' and isinstance(member.doc, staff.LiveDoc):
                producer_doc = member.doc.path
                with guard_source(producer_doc, sources, skip=(OSError,), stage='producer document'):
                    if producer_doc.is_file():
                        if (configured := record_store.issues_folder(producer_doc)) is not None:
                            current = (configured,)
            with guard_source(doc if doc is not None else state_root(), sources, reports_load=True):
                for folder in record_store.known_folders(record_store.RecordKind.PROPOSAL, owner, current, document=doc,
                                                         strict=sources is not None, sources=sources,
                                                         history_scope=history_scope):
                    folders.setdefault(folder, []).append(scope)
        for folder, owners in folders.items():
            for path in store_paths((folder,), sources):
                if selection.includes(path):
                    paths_by_scope.setdefault(path, []).extend(owners)

    proposers = {owner:{owner, *(member.id for member in members.find(kind='unit', parent=owner))}
                 for owner in set(scopes.values())}
    references: dict[Path | staff.StaffId, dict[str, set[Path]]] = {scope:{} for scope in scopes}
    selected_issues: dict[Path | staff.StaffId, list[Issue]] = {scope:[] for scope in scopes}

    linked_issues: list[Issue] = []

    def add_issue(issue: Issue, candidates: Iterable[Path | staff.StaffId]) -> None:
        if (linked and selection.includes(issue.path)
                and issue.value('record_type') != 'question'):
            linked_issues.append(issue)
        sent = isinstance(sent_proposal_origin(issue, sources), new_item_dialog.ReviewSubmission)
        if not sent and not is_open_proposal(issue):
            return
        for scope in dict.fromkeys(candidates):
            owner = scopes[scope]
            if not proposal_belongs_to(issue, owner, proposers[owner], members, sent=sent):
                continue
            references[scope].setdefault(issue.path.stem, set()).add(issue.path)
            if proposal_state(issue) in states and (not isinstance(shown_id, ReviewShownId)
                    or (issue.value('proposal_id') or issue.path.stem).casefold() == shown_id.identity):
                selected_issues[scope].append(issue)

    if own is None:
        for saved in on_list:
            add_issue(saved, (scope for scope, owner in scopes.items() if owner == proposal_issue.proposal_owner(saved)))
        for path, candidates in sorted(paths_by_scope.items()):
            with guard_record(path, sources, skip=(FileNotFoundError, ValueError), stage='issue header') as readable:
                if not readable or not path.is_file():
                    continue
                if exact or ReviewState.DONE not in states:
                    fields = issue_store.frontmatter(path, sources=sources)
                elif isinstance(sources, ReviewSourceStamps):
                    fields = record_store.read_index_header(path, sources)
                else:
                    fields = record_store.read_header(path, sources=sources, strict=sources is not None)
                if linked and not {PROPOSAL_TAG, 'issue'}.intersection(fields.get('tags', ())):
                    continue  # The path in a link can name a file that is no Proposal.
                issue = Issue(path, fields)
                add_issue(issue, candidates)
    else:
        for issue in own:
            add_issue(issue, scopes)
    for scope, owner in scopes.items():
        for issue in selected_issues[scope]:
            if not selection.includes(issue.path):
                continue
            with guard_record(issue.path, sources) as readable:
                if not readable:
                    continue
                def prerequisite(path: Path, dependency: str) -> str:
                    if exact or linked and on_disk:
                        return read_proposal_prerequisite(path, dependency, owner, proposers[owner],
                                                          retained_prerequisite, sources, members)
                    matching = references[scope].get(dependency, set())
                    return proposal_prerequisite(path, dependency, matching.__contains__, matching)
                item = issue_item(issue, owner, members, zone=zone, sources=sources, prerequisite=prerequisite)
                source_loaded(sources, issue.path)
                if item.state in states:
                    found[item.key] = item
        if not isinstance(scope, Path) or exact and (owner != selection.owner or selection.key == proposal_record_key(selection.path)):
            continue
        ledgers: list[Path] = []
        with guard_source(scope, sources, stage='proposal scope'):
            ledgers = proposals_table.improvement_ledgers(scope)
        for path in ledgers:
            if not selection.includes(path):
                continue
            with guard_source(path, sources, reports_load=True):
                for row in backlog_review_rows(path, sources, exact=exact):
                    with guard_record(path, sources, entry=row.proposal) as readable:
                        if not readable:
                            continue
                        item = improvement_item(path, row, owner, members, zone, sources)
                        source_loaded(sources, path, row.proposal)
                        if ReviewState.OPEN in states and selection.includes(path, item.key) and item.key not in found:
                            found[item.key] = item
    for issue in linked_issues:
        # A List link needs the status after the author leaves the staff and after the proposal closes.
        if proposal_record_key(issue.path) in found:
            continue
        with guard_record(issue.path, sources) as readable:
            if readable and proposal_state(issue) in states:
                item = issue_item(issue, proposal_issue.proposal_owner(issue, members=members), members, zone=zone, sources=sources)
                source_loaded(sources, issue.path)
                found[item.key] = item
    if owner_options is not None:
        for item in found.values():
            owner_options[item.owner] = owner_name(item.owner, members)
    return list(found.values())


EFFICIENCY_LEDGER_FIELD = 'Efficiency ledger'
def efficiency_ledger(doc: Path) -> Path | NoEfficiencyLedger:
    """Read the ledger path or name its absence."""
    try:
        with doc.open(encoding='utf-8') as source:
            return Path(production_field((line.rstrip('\n') for line in source), EFFICIENCY_LEDGER_FIELD)).expanduser()
    except (Refusal, OSError, UnicodeError):
        return NoEfficiencyLedger()


def efficiency_state(result: str, review: efficiency_reviews.EfficiencyReview) -> ReviewState:
    """The ledger ending sets the state; a page mark changes only a proposed line."""
    if not result.startswith(('proposed', 'deferred')):
        return ReviewState.DONE
    if result.startswith('deferred') or review.mark == ReviewMark.WAITING:
        return ReviewState.WAITING
    return ReviewState.DONE if review.mark == ReviewMark.DONE else ReviewState.OPEN


def production_efficiency_ledgers(members: staff.StaffSnapshot, documents: tuple[Path, ...],
                                  sources: list[Path] | None) -> Generator[tuple[Path, staff.StaffId]]:
    """Use the first production that names each ledger in the snapshot."""
    seen: set[Path] = set()
    for doc in documents:
        path: Path | NoEfficiencyLedger = NoEfficiencyLedger()
        with guard_source(doc, sources, skip=(FileNotFoundError,), stage='efficiency document'):
            path = efficiency_ledger(doc)
        if isinstance(path, NoEfficiencyLedger) or path in seen:
            continue
        seen.add(path)
        owner = next((member.id for member in members.rows if isinstance(member.doc,(staff.LiveDoc,staff.WrappedDoc))
                      and member.doc.path == doc),staff.StaffId(''))
        yield path, owner


class PreparedEfficiencyLedger(NamedTuple):
    revision: record_store.FileStamp
    rows: tuple[efficiency_reviews.EfficiencyLedgerRow, ...] | Exception


_prepared_efficiency_ledgers: ContextVar[dict[Path, PreparedEfficiencyLedger]] = ContextVar('prepared_efficiency_ledgers')


@contextmanager
def supplied_efficiency_ledgers(ledgers: dict[Path, PreparedEfficiencyLedger]) -> Generator[None]:
    token = _prepared_efficiency_ledgers.set(ledgers)
    try:
        yield
    finally:
        _prepared_efficiency_ledgers.reset(token)


def prepared_efficiency_rows(path: Path, revision: record_store.FileStamp) -> tuple[efficiency_reviews.EfficiencyLedgerRow, ...]:
    supplied = _prepared_efficiency_ledgers.get(None)
    if supplied is None:
        return efficiency_reviews.efficiency_ledger_index(path, revision)
    prepared = supplied.get(path)
    if prepared is None or prepared.revision != revision:
        raise record_store.ReviewSourceRevisionChanged(str(path))
    if isinstance(prepared.rows, Exception):
        raise prepared.rows
    return prepared.rows


class EfficiencyCandidateRead(Enum):
    FROM_LIST = 'Read the candidates from the List.'


class EfficiencyLedgerRead(Enum):
    DISCOVER = 'Discover the ledgers named in the production documents.'


def efficiency_items(members: staff.StaffSnapshot, documents: tuple[Path, ...], *, zone: ZoneInfo,
                     sources: list[Path] | None = None,
                     states: tuple[ReviewState, ...] = REVIEW_STATES,
                     owner_options: dict[staff.StaffId, str] | None = None,
                     shown_id: ReviewShownId | AllReviewRecords = ALL_RECORDS,
                     selection: ReviewSelection = ALL_RECORDS,
                     saved_candidates: tuple[candidates.ListCandidate, ...] | EfficiencyCandidateRead
                     = EfficiencyCandidateRead.FROM_LIST,
                     prepared_ledgers: tuple[tuple[Path, staff.StaffId], ...] | EfficiencyLedgerRead
                     = EfficiencyLedgerRead.DISCOVER) -> list[ReviewItem]:
    found: list[ReviewItem] = []
    moved = candidates.moved()
    if moved:
        ledgers = ()
    elif isinstance(selection, ExactReviewRecord):
        ledgers = () if new_records.list_path(selection.path) else ((selection.path, selection.owner),)
    elif isinstance(prepared_ledgers, EfficiencyLedgerRead):
        ledgers = tuple(production_efficiency_ledgers(members, documents, sources))
    else:
        ledgers = prepared_ledgers
    only_items = (frozenset({selection.path.stem})
                  if isinstance(selection, ReviewRecordPath) and new_records.list_path(selection.path)
                  else list_records.AllItems.INCLUDED)
    on_list: set[str] = set()
    list_rows = (candidates.list_candidates(only_items) if isinstance(saved_candidates, EfficiencyCandidateRead)
                 else saved_candidates)
    for saved in list_rows:
        on_list.add(saved.key)
        old_path = Path(saved.key.removeprefix("efficiency/").rpartition("/")[0])
        if not selection.includes(saved.path, saved.key) and not (old_path.is_absolute() and selection.includes(old_path, saved.key)):
            continue
        if isinstance(shown_id, ReviewShownId) and (saved.path.stem.casefold() != shown_id.identity
                or not shown_id.matches_owner(saved.owner, members)):
            continue
        if documents and isinstance(selection, AllReviewRecords):
            member = members.by_id(saved.owner)
            doc = record_store.local_document(member)
            if doc is not None and doc not in documents:
                continue
        item = list_efficiency_item(saved, members, zone)
        if sources is not None:
            sources.append(saved.path)
        if item.state in states:
            if owner_options is not None:
                owner_options[saved.owner] = owner_name(saved.owner, members)
            found.append(item)
    if moved and not isinstance(selection, AllReviewRecords):
        # An old link can name a finished line that has no item.
        requested = (selection.paths if isinstance(selection, ReviewRecordPaths)
                     else {selection.path: frozenset({selection.key})})
        paths = {path for path, keys in requested.items() if not new_records.list_path(path) and keys - on_list}
        if paths:
            ledgers = tuple((path, owner) for path, owner in production_efficiency_ledgers(members, documents, sources)
                            if path in paths)
    for path, owner in ledgers:
        if not selection.includes(path):
            continue
        if isinstance(shown_id, ReviewShownId) and not shown_id.matches_owner(owner, members):
            continue
        if sources is not None:
            sources.append(path)
        with guard_source(path, sources, skip=(FileNotFoundError,), reports_load=True):
            invalid: set[str] = set()
            def skip_review(source: Path, identity: str, error: Exception) -> None:
                invalid.add(identity)
                if isinstance(sources, ReviewSourceStamps):
                    sources.skipped_record(source, identity, error)
                elif sources is not None and (isinstance(selection, AllReviewRecords)
                        or isinstance(selection, ReviewRecordPath)
                        and identity == 'E'+str(int(selection.key.rsplit('/', 1)[-1])+1)):
                    raise error
                else:
                    logging.getLogger(__name__).warning('Review source %s (%s): %s', source, identity, error)
            review_path = efficiency_reviews.path(path)
            with path.open('rb', buffering=0) as ledger, guard_source(review_path, sources, reports_load=True):
                revision = record_store.stat_stamp(os.fstat(ledger.fileno()))
                rows = prepared_efficiency_rows(path, revision)
                reviews = efficiency_reviews.read(path, sources, skipped=skip_review)
                for identity in reviews:
                    source_loaded(sources, review_path, identity)
                for row in rows:
                    index = row.line_number
                    identity = f'E{index+1}'
                    if isinstance(shown_id, ReviewShownId) and identity.casefold() != shown_id.identity:
                        continue
                    with guard_record(path, sources, entry=identity) as readable:
                        key = f'efficiency/{path}/{index}'
                        if not readable or not selection.includes(path, key) or key in on_list or identity in invalid:
                            continue
                        review = reviews.get(identity, efficiency_reviews.EfficiencyReview())
                        if efficiency_state(row.outcome, review) not in states:
                            continue
                        _ = ledger.seek(row.offset)
                        line = ledger.read(row.size).decode('utf-8').splitlines()[0]
                        item = efficiency_item(path, index, line, review, owner, members, zone)
                        source_loaded(sources, path, identity)
                        if owner_options is not None:
                            owner_options[owner] = owner_name(owner, members)
                        found.append(item)
                if (record_store.stat_stamp(os.fstat(ledger.fileno())) != revision
                        or record_store.file_stamp(path) != revision):
                    raise record_store.ReviewSourceRevisionChanged(str(path))
    return found


def efficiency_item(path: Path, index: int, line: str, review: efficiency_reviews.EfficiencyReview,
                    owner: staff.StaffId, members: staff.StaffSnapshot, zone: ZoneInfo) -> ReviewItem:
    head, _, result = split_efficiency_line(line)
    return efficiency_card(path, line, f'efficiency/{path}/{index}', f'E{index+1}', efficiency_reviews.efficiency_words(head), result,
                           candidates.open_candidate(head+' — proposed'), review, owner, members, zone)


def list_efficiency_item(saved: candidates.ListCandidate, members: staff.StaffSnapshot, zone: ZoneInfo) -> ReviewItem:
    return efficiency_card(saved.path, saved.candidate.line, saved.key, saved.path.stem, saved.title, saved.candidate.state,
                           saved.candidate, saved.review, saved.owner, members, zone)


def efficiency_card(path: Path, line: str, key: str, identity: str, title: str, result: str,
                    candidate: candidates.Candidate | None, review: efficiency_reviews.EfficiencyReview,
                    owner: staff.StaffId, members: staff.StaffSnapshot, zone: ZoneInfo) -> ReviewItem:
    state = efficiency_state(result, review)
    filed = moment(line[2:12], zone)
    entry = (candidates.candidate_entry(candidate) if candidate is not None
             else urgency.Entry(split_efficiency_line(line)[0], line))
    who = staff.StaffId(candidate.by if candidate is not None else '')
    logs = (ReviewLog(filed, name(owner, members), result),
            *(replace(event, time=aware(event.time, zone)) if event.time.tzinfo is None else event
              for event in review.log))
    return ReviewItem(key, f"{name(owner, members)}/{identity}", ReviewType.EFFICIENCY, owner, who,
                      title, state, ReviewTimes(filed, logs[-1].time), logs,
                      DECISION_ACTIONS if state != ReviewState.DONE else (),
                      EfficiencySource(path, line), entry.urgency, queue=candidates.QUEUE, queue_key=entry.key,
                      value=entry.value, text=line, waiting_why=review_events.waiting_why(review.waiting_why))


class ReviewRecordChanged(ValueError):
    """The current record does not accept the action on the displayed card."""


class ReviewRecordMissing(ReviewRecordChanged):
    """The source no longer contains the displayed record."""


class ApplyListHandoffs(Protocol):
    def __call__(self, items: list[ReviewItem], zone: ZoneInfo, *,
                 sources: list[Path] | None = None, members: staff.StaffSnapshot) -> list[ReviewItem]: ...


class ApplyPageHandoffs(Protocol):
    def __call__(self, items: list[ReviewItem], zone: ZoneInfo, *, sources: list[Path] | None = None,
                 members: staff.StaffSnapshot, opened: Sequence[list_records.ScannedListRow] = ()) -> list[ReviewItem]: ...


def apply_list_handoffs(items: list[ReviewItem], zone: ZoneInfo, *,
                         sources: list[Path] | None = None, members: staff.StaffSnapshot) -> list[ReviewItem]:
    apply = cast(ApplyListHandoffs, import_module("scripts.review_links.answer_sources").apply_review_handoffs)
    return apply(items, zone, sources=sources, members=members)


def apply_page_handoffs(items: list[ReviewItem], zone: ZoneInfo, *, sources: list[Path] | None = None,
                        members: staff.StaffSnapshot,
                        opened: Sequence[list_records.ScannedListRow] = ()) -> list[ReviewItem]:
    """Apply the saved handoffs for a page request, which must not wait for a new handoff index."""
    apply = cast(ApplyPageHandoffs, import_module("scripts.review_links.answer_sources").apply_page_handoffs)
    return apply(items, zone, sources=sources, members=members, opened=opened)


@item_changes.session
def read_reply_target(root: Path, key: str, members: staff.StaffSnapshot) -> ReviewItem:
    """Resolve a reply key without reading unrelated record bodies or queue state."""
    zone = user_zone()
    kind, _, value = key.partition('/')
    if key.startswith("submission/question/"):
        try:
            if key.count("/") == 2:
                request = new_item_dialog.read_request_id(key.rsplit("/", 1)[1])
                question = new_item_dialog.SubmissionKind.QUESTION
                recipient = new_item_dialog.request_recipient(question, request)
                address = review_submissions.SubmissionAddress(question, recipient, request)
                with review_submissions.submission_for_delivery(address) as native:
                    if isinstance(native, review_submissions.LocatedSubmission):
                        return submission_item(native.saved(), members)
            else:
                scoped = new_item_dialog.read_submission_key(key)
                with review_submissions.scoped_submission(scoped, members=members) as located:
                    return submission_item(located.saved(), members)
        except record_store.SubmissionError as error:
            raise ReviewRecordMissing(str(error)) from error
        raise ReviewRecordMissing("The sent question does not exist.")
    shown_id = re.fullmatch(r'([A-Za-z0-9][A-Za-z0-9_.-]*)/([QIL][1-9][0-9]*)', key)
    if shown_id is not None:
        shown_owner, number = shown_id.groups()
        owner_id = next((row.id for row in members.rows if row.name == shown_owner), staff.StaffId(shown_owner))
        if number.startswith('L'):
            for efficiency in candidates.list_candidates(frozenset({number})):
                if efficiency.owner == owner_id:
                    return list_efficiency_item(efficiency, members, zone)
            for saved, _ in proposal_issue.list_proposals(owner_id, number):
                return issue_item(saved, owner_id, members, zone=zone)
            paths_for_number = investigation.investigation_paths(owner_id, number)
            if paths_for_number:
                path = paths_for_number[0]
                return investigation_item(investigation.read_review_record(path), members, path, zone=zone)
            for path in update_registration.list_question_paths(owner_id):
                if path.stem == number and update_registration.question_number_at(path) == number:
                    question = update_registration.read_question_record(path, owner_id)
                    return question_item(question, members, zone=zone)
            raise ReviewRecordMissing('The Review item does not exist.')
        kind = 'question' if number.startswith('Q') else 'investigation'
        value = f'{owner_id}/{number}'
    selected: list[ReviewItem] = []
    if item_changes.native(key) or moved_change(key):
        selected = records_by_key(root, key, members)
    elif kind in ('question', 'investigation'):
        identity, _, name = value.partition('/')
        owner = staff.StaffId(identity)
        if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', identity) and name == Path(name).name:
            store = record_store.RecordKind(kind)
            if store is record_store.RecordKind.QUESTION and update_registration.is_refusal_question_file(name):
                # TEMPORARY: removed in List 2973 phase 4
                record = update_registration.read_filed_staff_question(owner, name, members,
                                                                      use_default_on_folder_error=True)
                if isinstance(record, update_registration.QuestionRecord) and question_record_key(record) == key:
                    return question_item(record, members, zone=zone)
            member = members.by_id(owner)
            doc = record_store.local_document(member)
            current: tuple[Path, ...] = ()
            if store == record_store.RecordKind.QUESTION and doc is not None:
                folder = update_registration.question_folder(doc, update_registration.QuestionStaff.for_record(members))
                if isinstance(folder, update_registration.QuestionFolder):
                    current = (folder.path,)
            paths = list(store_paths(record_store.known_folders(store, owner, current, document=doc), None))
            if store == record_store.RecordKind.QUESTION:
                paths.extend(update_registration.list_question_paths(owner))
            elif name.startswith('L'):
                paths.extend(investigation.investigation_paths(owner, name))
            for path in paths:
                if store == record_store.RecordKind.QUESTION:
                    if shown_id is not None:
                        try:
                            if update_registration.question_number_at(path) != name:
                                continue
                        except update_registration.UnreadableQuestionNumber:
                            continue
                    elif path.name != name:
                        continue
                    record_key = f'question/{owner}/{path.name}'
                    selected.extend(question_items(members, (), zone=zone, sources=[],
                                                  selection=ExactReviewRecord(path, record_key, owner)))
                elif (store == record_store.RecordKind.INVESTIGATION
                      and re.fullmatch(re.escape(name) + r'(?:-[0-9]+)?', path.stem)):
                    selected.extend(investigation_items(members, zone=zone, sources=[],
                                                       selection=ExactReviewRecord(path, f'investigation/{value}', owner)))
    elif kind in ('proposal', 'efficiency'):
        documents = tuple(dict.fromkeys(doc for member in members.rows if isinstance(member.doc, staff.LiveDoc)
                                       for doc in (record_store.local_document(member),) if doc is not None))
        if re.fullmatch(r"[^/]+/L[1-9][0-9]*", value):
            selected = records_by_key(root, key, members)
        path = Path(value if kind == 'proposal' else value.rpartition('/')[0])
        if path.is_absolute() and (kind == 'proposal' or value.rpartition('/')[2].isdecimal()):
            selection = ReviewRecordPath(path, key)
            if kind == 'proposal':
                selected = proposal_items(members, documents, zone=zone, sources=[], include_registered=True,
                                          selection=selection)
            else:
                selected = efficiency_items(members, documents, zone=zone, sources=[], selection=selection)
    elif re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*/C[1-9][0-9]*', key):
        path = change_review.list_file(kind)
        if path.is_file():
            selected = change_items(root, members, zone=zone, sources=[],
                                    selection=ExactReviewRecord(path, key, staff.StaffId('')))
    for item in selected:
        if key in (item.key, item.id) or shown_id is not None and item.key == f'investigation/{value}':
            return item
    raise ReviewRecordMissing('The Review item does not exist.')


def read_current(root: Path, item: ReviewItem, members: staff.StaffSnapshot, *,
                 include_filed: bool = False, sources: list[Path] | None = None) -> ReviewItem:
    """Reread the exact record. Use the snapshot owner for an Efficiency ledger."""
    source = item.source
    prerequisite = Path(item.queue_after) if isinstance(source, ProposalSource) and item.queue_after else None
    selection = ExactReviewRecord(source_path(item), item.key, item.owner, prerequisite)
    zone = user_zone()
    if isinstance(source, ProposalSource) and 'review_submission' in source.record.fields:
        record = read_sent_proposal(selection, source.record, members)
        return record if include_filed else apply_list_handoffs([record], zone, sources=sources, members=members)[0]
    kinds = QUESTION_TYPES if item.type in QUESTION_TYPES else (item.type,)
    try:
        records = project(root, members, kinds, REVIEW_STATES, None, [] if sources is None else sources, selection, zone)
    except FileNotFoundError:
        records = []
    for record in records:
        if record.key == item.key:
            return record if include_filed else apply_list_handoffs([record], zone, sources=sources, members=members)[0]
    raise ReviewRecordMissing('This item is no longer on the list.')


def read_sent_proposal(selection: ExactReviewRecord, previous: Issue, members: staff.StaffSnapshot) -> ReviewItem:
    """Read a sent proposal and its named prerequisite directly."""
    path = selection.path
    sources: list[Path] = []
    issue = proposal_issue.read_proposal(path, sources=sources)
    origin = sent_proposal_origin(issue)
    prior = sent_proposal_origin(previous)
    if (not isinstance(origin, new_item_dialog.ReviewSubmission)
            or not isinstance(prior, new_item_dialog.ReviewSubmission)
            or origin.request_id != prior.request_id
            or issue.value('proposal_id') != previous.value('proposal_id')):
        raise ReviewRecordMissing('This item is no longer on the list.')
    owner = proposal_issue.proposal_owner(issue, '')
    if not owner:
        raise ReviewRecordMissing('This item no longer has a recipient.')
    def prerequisite(path: Path, dependency: str) -> str:
        proposers = {owner, *(member.id for member in members.find(kind='unit', parent=owner))}
        return read_proposal_prerequisite(path, dependency, owner, proposers, selection.prerequisite, sources, members)

    zone = user_zone()
    item, = with_later([issue_item(issue, owner, members, zone=zone, sources=sources, prerequisite=prerequisite)], sources, zone=zone)
    return normalize_times(item, zone)


def order_date(item: ReviewItem) -> datetime:
    """Order an item with no date as the oldest. Do not show this value."""
    filed = item.times.filed
    return filed if isinstance(filed, datetime) else datetime(1970, 1, 1, tzinfo=user_zone())


def entry(item: ReviewItem) -> urgency.Entry[ReviewItem]:
    """Use the existing queue keys for pins, moves and prerequisites."""
    return urgency.Entry(item.queue_key,item,item.urgency,order_date(item),item.value,item.queue_after)


def ordered(items: list[ReviewItem], sources: list[Path] | None, zone: ZoneInfo) -> list[ReviewItem]:
    """Apply queue pins and moves before combining the records."""
    states: dict[str, urgency.QueueState] = {}
    strict_queues = sources is not None and not isinstance(sources, LinkedReviewSourceStamps)
    for queue in dict.fromkeys(name for item in items for name in (item.queue, 'next-'+item.owner)):
        states[queue] = urgency.QueueState()
        with guard_source(urgency.queue_state_path(queue), sources, reports_load=True):
            states[queue] = urgency.read_queue_state(queue, strict=strict_queues)
    entries: list[urgency.Entry[ReviewItem]] = []
    queues: dict[str, list[urgency.Entry[ReviewItem]]] = {}
    for item in items:
        with guard_record(source_path(item), sources, entry=item.key, stage='order') as readable:
            if not readable:
                continue
            normalized = normalize_times(item, zone)
            ranked_entry = entry(normalized)
            # Check rank and time conversions for this record before comparing it with others.
            _ = urgency.order((ranked_entry,))
            entries.append(ranked_entry)
            queues.setdefault(item.queue, []).append(ranked_entry)
    ended: dict[str, datetime] = {}
    moved_by_queue: dict[str, dict[str, datetime]] = {}
    for queue, group in queues.items():
        moved = {key: aware(when, zone) for key, when in states[queue].ended.items()}
        moved_by_queue[queue] = moved
        ended.update({each.item.key: moved[each.key] for each in group if each.key in moved})
    question_keys = {each.key: each.item.key for each in entries if each.item.type == ReviewType.QUESTION}
    ranked = [each.item for each in urgency.order([
        replace(each, key=each.item.key, value=(), after=(
            question_keys.get(each.after, '') if each.item.type == ReviewType.QUESTION else each.item.after))
        for each in entries], ended=ended)]
    for queue, group in queues.items():
        # Preserve the global positions while applying each queue's current item.
        positions = [at for at,item in enumerate(ranked) if item.queue == queue]
        within = [each.item for each in urgency.order(group, states[queue].current, ended=moved_by_queue[queue])]
        for at,item in zip(positions,within):
            ranked[at] = item
    for owner in dict.fromkeys(item.owner for item in ranked):
        current = states['next-'+owner].current
        selected = next((item for item in ranked if item.owner == owner and item.queue_key == current
                         and item.key not in ended),None)
        if selected is not None:
            first = next(at for at,item in enumerate(ranked) if item.owner == owner)
            ranked.remove(selected)
            ranked.insert(first,selected)
    return ranked


def read(root: Path, *, members: staff.StaffSnapshot | None = None,
         kinds: tuple[ReviewType, ...] = REVIEW_TYPES, show: str = 'all',
         owner_options: dict[staff.StaffId, str] | None = None,
         sources: list[Path] | None = None, zone: ZoneInfo | None = None,
         include_filed: bool = False, retain_moved_questions: bool = False,
         reply_target: str = '',
         history_scope: record_store.HistoryScope = record_store.HistoryScope.ALL) -> list[ReviewItem]:
    """Read each record from its existing store without another stored copy."""
    members = staff.snapshot() if members is None else members
    if reply_target:
        try:
            return [read_reply_target(root, reply_target, members)]
        except ReviewRecordMissing:
            return []
    zone = zone or user_zone()
    items = project(root, members, kinds, selected_states(show), owner_options, sources, ALL_RECORDS, zone,
                    retain_moved_questions=retain_moved_questions, history_scope=history_scope)
    if not include_filed:
        items = apply_list_handoffs(items, zone, sources=sources, members=members)
    if open_view(show):
        now = datetime.now(zone)
        return [item for item in items if item.for_you(now)]
    return items


def local_review_documents(members: staff.StaffSnapshot) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(doc for member in members.rows if isinstance(member.doc, staff.LiveDoc)
                               if (doc := record_store.local_document(member)) is not None))


@item_changes.session
def records_by_key(root: Path, key: str, members: staff.StaffSnapshot, *,
                   states: tuple[ReviewState, ...] = REVIEW_STATES,
                   kinds: tuple[ReviewType, ...] = REVIEW_TYPES,
                   sources: ReviewSourceStamps | None = None,
                   question_files: Collection[str] = ()) -> list[ReviewItem]:
    """Read the copies that can match a saved Review key."""
    zone = user_zone()
    kind, _, value = key.partition('/')
    owner, _, filename = value.partition('/')
    items: list[ReviewItem] = []
    if kind == 'question' and filename and Path(filename).name == filename:
        questions = tuple(each for each in kinds if each in QUESTION_TYPES)
        if not questions:
            return []
        items = question_items(members, (), zone=zone, states=states, kinds=questions,
                               sources=sources, selected_questions={staff.StaffId(owner): {filename, *question_files}})
        return [item for item in ordered(with_later(items, sources, zone=zone), sources, zone) if item.key == key]
    elif kind == 'investigation' and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', owner) and filename:
        reports = tuple(each for each in kinds if each in INVESTIGATION_TYPES)
        if reports:
            identity = staff.StaffId(owner)
            items = investigation_items(members, owners=(identity,), states=states, kinds=reports, zone=zone,
                                        sources=sources, linked_ids={identity: {filename}})
    elif ReviewType.CHANGE in kinds and (item_changes.native(key) or moved_change(key)):
        path = item_changes.path_for(change_review.lists_directory(), key)
        if path is not None:
            items = change_items(root, members, zone=zone, states=states, sources=sources,
                                 selection=ReviewRecordPaths({path: frozenset({key})}))
    elif (change := split_row_key(key)) is not None and ReviewType.CHANGE in kinds and '\\' not in change[0]:
        path = change_review.list_file(change[0])
        if path.is_file():
            selection = ReviewRecordPaths({path: frozenset({key})})
            items = change_items(root, members, zone=zone, states=states, sources=sources, selection=selection)
    elif kind == "efficiency" and ReviewType.EFFICIENCY in kinds and owner and re.fullmatch(r"L[1-9][0-9]*", filename):
        for saved in candidates.list_candidates(frozenset({filename})):
            if saved.key == key:
                item = list_efficiency_item(saved, members, zone)
                if item.state in states:
                    items.append(item)
    elif kind == "proposal" and ReviewType.PROPOSAL in kinds and owner and re.fullmatch(r"L[1-9][0-9]*", filename):
        items = [issue_item(saved, staff.StaffId(owner), members, zone=zone)
                 for saved, _ in proposal_issue.list_proposals(staff.StaffId(owner), filename)
                 if proposal_state(saved) in states]
    elif kind in ('proposal', 'efficiency') and (review_type := ReviewType(kind)) in kinds:
        path, _, index = value.rpartition('/')
        if kind == 'proposal':
            path = (value.removeprefix(proposals_table.BACKLOG_KEY).split(': ', 1)[0]
                    if value.startswith(proposals_table.BACKLOG_KEY) else value)
        elif not index.isdecimal():
            return []
        if (source_path := Path(path)).is_absolute():
            return project(root, members, (review_type,), states, None, sources,
                           ReviewRecordPaths({source_path: frozenset({key})}), zone)
    return ordered(with_later([item for item in items if item.key == key], sources, zone=zone), sources, zone)


def completed_records_by_shown_id(root: Path, reference: str, members: staff.StaffSnapshot,
                                  kinds: tuple[ReviewType, ...]) -> list[ReviewItem]:
    """Read completed records with the requested displayed ID."""
    shown_id = ReviewShownId.parse(reference)
    if not shown_id.identity:
        return []
    zone = user_zone()
    states = (ReviewState.DONE,)
    items: list[ReviewItem] = []
    questions = tuple(kind for kind in kinds if kind in QUESTION_TYPES)
    if questions and shown_id.owner:
        items.extend(question_items(members, (), zone=zone, states=states, kinds=questions, lookup=shown_id))
    reports = tuple(kind for kind in kinds if kind in INVESTIGATION_TYPES)
    if reports and re.fullmatch(r'i[0-9]+', shown_id.identity):
        owners = tuple(sorted(owner for owner in record_store.store_owners(record_store.RecordKind.INVESTIGATION)
                              if shown_id.matches_owner(owner, members)))
        if owners:
            items.extend(investigation_items(members, owners=owners, states=states, kinds=reports, zone=zone,
                                             linked_ids={owner: {shown_id.identity.upper()} for owner in owners}))
    if ReviewType.CHANGE in kinds and re.fullmatch(r'c[0-9]+', shown_id.identity):
        row = shown_id.identity.upper()
        paths = source_paths(change_review.lists_directory(), change_review.PREFIX+'*.md')
        selection = ReviewRecordPaths({path: frozenset({path.stem.removeprefix(change_review.PREFIX)+'/'+row})
                                       for path in paths})
        items.extend(change_items(root, members, zone=zone, states=states, selection=selection))
    if ReviewType.PROPOSAL in kinds or ReviewType.EFFICIENCY in kinds:
        documents = local_review_documents(members)
        if ReviewType.PROPOSAL in kinds:
            items.extend(proposal_items(members, documents, zone=zone, states=states, include_registered=True,
                                        shown_id=shown_id))
        if ReviewType.EFFICIENCY in kinds and re.fullmatch(r'[el][0-9]+', shown_id.identity):
            items.extend(efficiency_items(members, documents, zone=zone, states=states, shown_id=shown_id))
    return items


def project(root: Path, members: staff.StaffSnapshot, kinds: tuple[ReviewType, ...], states: tuple[ReviewState, ...],
            owner_options: dict[staff.StaffId, str] | None, sources: list[Path] | None,
            selection: ReviewSelection, zone: ZoneInfo, *, retain_moved_questions: bool = False,
            history_scope: record_store.HistoryScope = record_store.HistoryScope.ALL) -> list[ReviewItem]:
    """Select the requested records and apply the shared projection."""
    documents = local_review_documents(members)
    items: list[ReviewItem] = []
    question_kinds = tuple(kind for kind in kinds if kind in QUESTION_TYPES)
    if question_kinds:
        items.extend(question_items(members,documents,zone=zone,states=states,kinds=question_kinds,owner_options=owner_options,
                                   sources=sources,selection=selection,retain_moved_questions=retain_moved_questions,
                                   history_scope=history_scope))
    if ReviewType.CHANGE in kinds:
        items.extend(change_items(root,members,zone=zone,states=states,owner_options=owner_options,sources=sources,selection=selection))
    reports = tuple(kind for kind in kinds if kind in INVESTIGATION_TYPES)
    if reports:
        items.extend(investigation_items(members,zone=zone,states=states,kinds=reports,owner_options=owner_options,sources=sources,selection=selection))
    if ReviewType.PROPOSAL in kinds:
        items.extend(proposal_items(members, documents, zone=zone, states=states, owner_options=owner_options,
                                    sources=sources, include_registered=True, selection=selection, history_scope=history_scope))
    if ReviewType.EFFICIENCY in kinds:
        items.extend(efficiency_items(members,documents,zone=zone,states=states,owner_options=owner_options,sources=sources,selection=selection))
    return ordered(with_later(items, sources, zone=zone), sources, zone)


def read_open(root: Path) -> list[ReviewItem]:
    """Share only open records during one console news request."""
    return read(root, show='open')


def with_later(items: list[ReviewItem], sources: list[Path] | None = None, *,
               zone: ZoneInfo | None = None) -> list[ReviewItem]:
    if not items:
        return []
    selected = {item.key for item in items}
    invalid: set[str] = set()

    def skip_time(path: Path, key: str, error: Exception) -> None:
        if isinstance(sources, ReviewSourceStamps):
            sources.skipped_record(path, key, error)
            invalid.add(key)
        elif key in selected:
            raise error

    times: dict[str, datetime] = {}
    later = record_store.view_store_path(review_later.path())
    with guard_source(later, sources, reports_load=True):
        times = review_later.times(sources, zone=zone, skipped=skip_time if sources is not None else None)
        for key in times:
            source_loaded(sources, later, key)
    return [replace(item, times=replace(item.times, later=times.get(item.key, item.times.later)))
            if item.state != ReviewState.VALIDATING and item.key in times else item
            for item in items if item.key not in invalid or item.state == ReviewState.VALIDATING]


def read_kind(kind: ReviewType, scope: Path | staff.StaffRow, members: staff.StaffSnapshot, *,
              below: bool = False, sources: list[Path] | None = None,
              own: list[Issue] | None = None, show: str = 'all', zone: ZoneInfo | None = None) -> list[ReviewItem]:
    zone = zone or user_zone()
    items = _read_kind(kind, scope, members, below=below, sources=sources, own=own,
                       states=selected_states(show), zone=zone)
    return apply_list_handoffs(with_later([normalize_times(item, zone) for item in items], sources, zone=zone),
                                 zone, sources=sources, members=members)


def _read_kind(kind: ReviewType, scope: Path | staff.StaffRow, members: staff.StaffSnapshot, *,
              below: bool = False, sources: list[Path] | None = None,
              own: list[Issue] | None = None,
              states: tuple[ReviewState, ...] = REVIEW_STATES, zone: ZoneInfo) -> list[ReviewItem]:
    """Read the selected store into ReviewItem records for all consumers."""
    if isinstance(scope,staff.StaffRow):
        if kind in (ReviewType.CHANGE, ReviewType.PROPOSAL, ReviewType.EFFICIENCY):
            return []
        documents: tuple[Path,...] = ()
        owner = scope
    else:
        documents = tuple(proposals_folder.scope_docs(scope,below,record=members))
        owner = scope
    if kind in QUESTION_TYPES:
        owners = (scope,) if isinstance(scope,staff.StaffRow) else tuple(member for member in members.rows
            if member.kind == 'showrunner' and isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc))
            and member.doc.path in documents)
        return question_items(members,documents,zone=zone,owners=owners,sources=sources,include_unowned=False,states=states,
                              kinds=QUESTION_TYPES if kind == ReviewType.QUESTION else (kind,))
    if kind in INVESTIGATION_TYPES:
        owners_ids = tuple(member.id for doc in documents for member in
            (unit_lookup.doc_owner(doc,members),*unit_lookup.doc_units(doc,members))) if documents else (cast(staff.StaffRow,owner).id,)
        return investigation_items(members,zone=zone,owners=owners_ids,sources=sources,states=states,
                                   kinds=INVESTIGATION_TYPES if kind == ReviewType.INVESTIGATION else (kind,))
    if kind == ReviewType.PROPOSAL:
        return proposal_items(members,documents,zone=zone,sources=sources,own=own,states=states)
    if kind == ReviewType.EFFICIENCY:
        return efficiency_items(members,documents,zone=zone,sources=sources,states=states)
    assert isinstance(scope,Path)
    root = change_routing.review_root() if sources is None else change_routing.review_root(sources=sources)
    items = change_items(root,members,zone=zone,document=scope,below=below,sources=sources,states=states)
    tabs = change_review.review_scope(scope,below,members)
    return [item for item in items if isinstance(item.source,ChangeSource) and
            (change_scope_tab(item, members) in tabs or isinstance(item.source.assignment.owner,change_routing.UnroutedChange))]


def change_scope_tab(item: ReviewItem, members: staff.StaffSnapshot) -> str:
    assert isinstance(item.source, ChangeSource)
    validator = members.by_id(item.owner) if item.state == ReviewState.VALIDATING and item.owner else None
    return validator.name if validator is not None else item.source.assignment.owner.tab


def change_counts(doc: Path, record: staff.StaffSnapshot, *, source: str = '',
                  sources: list[Path] | None = None) -> tuple[int,int]:
    try:
        zone = user_zone()
        now = datetime.now(zone)
        items = read_kind(ReviewType.CHANGE,doc,record,sources=sources,show='open',zone=zone)
        # A fresh Ask is optional. The Change queue counts only items that need a decision.
        items = [item for item in items if not item.retry_change_ask()]
        return (sum(item.for_you(now) and not isinstance(item.source.assignment.owner,change_routing.UnroutedChange)
                    and (not source or item.source_unit == source) for item in items if isinstance(item.source,ChangeSource)),
                0 if source else sum(item.for_you(now) and isinstance(item.source.assignment.owner,change_routing.UnroutedChange)
                    for item in items if isinstance(item.source,ChangeSource)))
    except staff.StaffUnreadable:
        if sources is not None:
            raise
        return 0,0
    except OSError:
        if sources is not None:
            raise
        return 0,0
    except change_review.ChangeReviewError:
        return 0,0


def proposals(doc: Path, *, source: str = '', sources: list[Path] | None = None, own: list[Issue] | None = None,
              record: staff.StaffSnapshot | None = None) -> int:
    record = staff.snapshot() if record is None else record
    zone = user_zone()
    items = read_kind(ReviewType.PROPOSAL, doc, record, sources=sources, own=own, show=ReviewState.OPEN, zone=zone)
    return count_items(items, datetime.now(zone), source)


def open_efficiency(line: str, *, source: str = '') -> bool:
    """Retain the legacy line predicate at its public boundary."""
    match = EFFICIENCY_LINE.match(line)
    return match is not None and match['status'].startswith('proposed') and (
        not source or match['head'].rstrip().endswith(f'[by: {source}]'))


def efficiency(doc: Path, *, source: str = '', sources: list[Path] | None = None,
               record: staff.StaffSnapshot | None = None) -> int:
    record = staff.snapshot() if record is None else record
    try:
        zone = user_zone()
        items = read_kind(ReviewType.EFFICIENCY, doc, record, sources=sources, show=ReviewState.OPEN, zone=zone)
        return count_items(items, datetime.now(zone), source)
    except (OSError,UnicodeError):
        if sources is not None:
            raise
        return 0


def investigations(doc: Path, record: staff.StaffSnapshot, *, source: str = '', sources: list[Path] | None = None) -> int:
    zone = user_zone()
    try:
        items = read_kind(ReviewType.INVESTIGATION,doc,record,sources=sources,show='open',zone=zone)
    except staff.StaffUnreadable:
        return 0
    return count_items(items,datetime.now(zone),source)


@dataclass(frozen=True)
class QuestionWork:
    for_nate: int = 0
    for_session: int = 0
    deadline: str = ''


def question_work(owner: staff.StaffRow, identities: QuestionStaff, sources: list[Path] | None,
                  source: str = '') -> QuestionWork:
    """Count open questions for Nate and for the session footer."""
    if sources is not None and not os.environ.get('USER_ZONE'):
        sources.append(conf.path('user_zone'))
    zone = user_zone()
    items = read_kind(ReviewType.QUESTION, owner, identities.record, sources=sources, show='active', zone=zone)
    return count_question_work(items, datetime.now(zone), owner.id, source)


def count_question_work(items: Iterable[ReviewItem], now: datetime, owner: staff.StaffId,
                        source: str = '') -> QuestionWork:
    for_nate = for_session = 0
    deadlines: list[question_path.Later] = []
    session_staff = source or owner
    for item in items:
        due = item.question_answer_due
        if isinstance(due, StaffAnswerDue) and due.recipient == session_staff:
            for_session += item.queue_at(now) is question_path.Queue.WAITING_FOR_ANSWER
        elif due is QuestionAnswerStatus.NATE_OWES_ANSWER and (not source or item.source_unit == source):
            if item.for_you(now):
                for_nate += 1
                for_session += 1
        else:
            continue
        deadlines.append(item.times.later)
    return QuestionWork(for_nate, for_session, question_path.next_later_deadline(deadlines, now))


def question_counts_by_owner(owners: tuple[staff.StaffRow, ...], members: staff.StaffSnapshot
                             ) -> dict[staff.StaffId, int]:
    """Read the question files and verify their List handoffs once."""
    if not owners:
        return {}
    zone = user_zone()
    items = question_items(members, (), zone=zone, owners=owners, include_unowned=False,
                           states=selected_states('active'), count_shared_legacy=True)
    items = apply_list_handoffs(with_later([normalize_times(item, zone) for item in items], zone=zone),
                                zone, members=members)
    by_owner: dict[staff.StaffId, list[ReviewItem]] = {}
    for item in items:
        if isinstance(item.source, QuestionSource):
            by_owner.setdefault(item.source.record.owner, []).append(item)
    now = datetime.now(zone)
    return {owner: count_question_work(items, now, owner).for_nate for owner, items in by_owner.items()}


def question_counts(owner: staff.StaffRow, _production_zone: ZoneInfo, identities: QuestionStaff, sources: list[Path] | None,
                    source: str = '') -> tuple[int,str]:
    """Count questions that wait for Nate in the Review time zone."""
    work = question_work(owner, identities, sources, source)
    return work.for_nate, work.deadline


def ready_investigations(owner: staff.StaffId, *, sources: list[Path] | None = None) -> int:
    zone = user_zone()
    members = staff.snapshot()
    items = investigation_items(members, owners=(owner,), sources=sources, states=(ReviewState.OPEN,), zone=zone)
    return count_items(apply_list_handoffs(with_later(items, sources, zone=zone), zone, sources=sources, members=members),
                       datetime.now(zone))


def next_item_text(item: ReviewItem) -> str:
    """Keep the agent's reply argument on its own line, apart from the title nate reads."""
    if isinstance(item.source, EfficiencySource) and new_records.list_path(item.source.path):
        return f"{item.source.path.stem} {item.text}"
    if item.type == ReviewType.CHANGE:
        return change_review.with_reply_row(item.text, item.id)
    if isinstance(item.source, InvestigationSource):
        record = item.source.record
        return f"{item.text}\n  investigation.py read --owner {record.owner} --id {record.id}"
    return item.text


def next_queue(kind: str, scope: Path | staff.StaffRow, below: bool, members: staff.StaffSnapshot) -> tuple[str,list[urgency.Entry[str]]]:
    zone = user_zone()
    if kind == ReviewType.INVESTIGATION and list_settings.is_moved(list_settings.Family.INVESTIGATIONS):
        owners = ({scope.id} if isinstance(scope, staff.StaffRow) else
                  {row.id for doc in proposals_folder.scope_docs(scope, below, record=members)
                   for row in (unit_lookup.doc_owner(doc, members), *unit_lookup.doc_units(doc, members))})
        items = with_later([investigation_item(answer.record, members, answer.path, zone=zone)
                            for answer in investigation.moved_answers(owners) if answer.replies], zone=zone)
    else:
        items = read_kind(ReviewType(kind), scope, members, below=below, show='open', zone=zone)
    now = datetime.now(zone)
    selected = [item for item in items if item.for_you(now) and not
                (isinstance(item.source,ChangeSource) and isinstance(item.source.assignment.owner,change_routing.UnroutedChange))]
    if isinstance(scope, staff.StaffRow) and kind in ('change', 'proposal', 'efficiency'):
        queue = urgency.scope_queue(kind+'-'+scope.id,below)
    elif kind == 'change':
        assert isinstance(scope,Path)
        queue = change_queue_name(scope,members,change_review.scope_list(scope,record=members),below)
    elif kind in ('question', 'response'):
        owner = scope if isinstance(scope,staff.StaffRow) else unit_lookup.doc_owner(scope,members)
        queue = update_registration.question_queue_name(owner.id,below)
    elif kind == 'proposal':
        assert isinstance(scope,Path)
        queue = urgency.scope_queue(proposals_table.queue(scope,record=members),below)
    elif kind == 'efficiency':
        queue = urgency.scope_queue(candidates.QUEUE,below)
    else:
        owner = scope if isinstance(scope,staff.StaffRow) else unit_lookup.doc_owner(scope,members)
        queue = urgency.scope_queue('investigation-'+owner.id,below)
    return queue,[urgency.Entry(item.queue_key,next_item_text(item),item.urgency,order_date(item).replace(tzinfo=None),
        item.value,item.queue_after) for item in selected]


def count_items(items: list[ReviewItem], now: datetime, source: str = '') -> int:
    """Count records whose next action belongs to the user."""
    return sum(item.for_you(now) and (not source or item.source_unit == source) for item in items)
