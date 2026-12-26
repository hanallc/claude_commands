"""Keep The List as numbered records under the List producer's fixed staff ID."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import zlib
from bisect import bisect_right
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, fields as data_fields, replace
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from enum import Enum, StrEnum, auto
from functools import cache, cached_property, lru_cache, partial
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic
from typing import IO, TYPE_CHECKING, Literal, Never, NewType, NotRequired, Protocol, TypedDict, cast, overload, override
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

if __name__ == "__main__":
    # The CLI and decision recorder must use the same List classes.
    sys.modules["scripts.production.the_list"] = sys.modules[__name__]

from scripts.list_stop import admission
from scripts.list_stop.admission import admitted
from scripts.production import (
    followers, list_design, list_questions, list_settings, list_workflows, plan_state, step_events,
)
from scripts.production import list_destination, not_before
from scripts.production.followers import FOLLOW_SOURCE as FOLLOW_SOURCE
from scripts.production import list_records, new_records
from scripts.production.list_records import (
    ActionChanged as ActionChanged,
    AFTER_CONDITION as AFTER_CONDITION, AllItems, Ask, AskDetails, AskGiven, AskKind, AskOpen, AskOpened, AskStatus, AskWithdrawn, AskWithdrawnState,
    AwaitingArrival, AwaitingConfirmation, AwaitingInstruction, ChangeVerdict, CheckCondition, ChoiceAnswered, ChoiceDetails,
    Eta, EtaDescription, EtaMoveRequest, EtaRange, EtaStatus, EvidenceCopyRemoved, FeedbackRecipient,
    FieldChange, GoClosedInTab, GoClosedNo, GoDone, GoGiven, GoNotDelivered, GoRefused, GoRequestDetails,
    GoResult, GoReturned, GoRunning, GoState, GoStateChanged, ImageAnswerChange, IncompleteListScan, ItemChange,
    ItemDelivered, ItemDependency, ItemFieldChanges, ItemMark, ItemOwner, ItemState as ItemState, ItemType,
    KeylessQuestionItem, LegacyEtaWord,
    LegacyFeedbackRecipient, LegacyFieldChange, LegacyWaitState, LinkedChangeDelivered, ListError, ListEvent,
    ListItem, ListReport, ListRequester, ListSummary, LogContent, LogFields, MARKABLE_STATES, MarkedRead,
    MarkedReadKeepingUpdates, NO_ITEM_MARKS, NativeQuestionItem, NextCheck,
    NoGoDetails, NoItemType, NoListReport, NoQuestionItem, NoRepairRevision, NoReportScope, NoRetiredEta,
    NoSchedule, NoTimestamp, NoUnreadUpdate, NoticeState, OwnerUpdateChange, PAGE_SOURCE, PAGE_SOURCES,
    PageActivity, PageFeedback, PageNoticeOrigin, PageParkingChange, PageRequest, ParkUntilDelivered, Parking,
    PriorityWordsRequest, PriorityWordsSave, QuestionAnswered, QuestionAskOrParkChange, QuestionClosed,
    QuestionItemKind, QuestionRequestReceipt, Reopened, RepairRevision, ReportKind, ReportVerdict,
    RequestedBy, RetainedFollowingRuns, RetiredEta, ReturnedAnswer, ReturnedAnswerId, ReviewLinksChanged,
    RunDelivery, RunException, RunNotice, RunResult, ScannedListRow, Schedule, ScheduledNotice, ScheduledRun,
    ScheduledSeries, SeriesRun, SessionRequester, SkippedRun, Tag, TagsChanged, Timestamp, UnassignedOwner,
    UnparkNoChangeReason, UnparkNoChangeReceipt, Unparked, UnparkedForDelivery, UnreadAnswerId, UnreadUpdate,
    UseRuleEnd, AllowanceRead, CHANGE_VERDICT_MULTILINE_NOTE, CHANGE_VERDICT_NOTE, CHANGE_VERDICT_SOURCE,
    EMPTY_TAG_LIST_TEXT, GO_NEXT_STEP, IMAGE_ANSWER_SOURCE, LEGACY_STATES, NEXT_STEP_SECTION,
    START_NOTICES, TAG_CHANGE_NOTE, TOP_PRIORITY_SOURCE, WORKING_CHANGE, ask_or_park_change, decode_item,
    read_dependencies, eta_value_kind, field_text, is_question_type, is_tell_move, item_sections, json_fields,
    kept_zone, validate_one_line, encode_log_fields, validate_log_line, own_page_entry, read_question_id, read_eta, read_item,
    read_item_type, read_keyless_question, read_marks, read_native_question, read_report,
    read_run_delivery, decode_schedule, read_tags, read_through, recorded_item_type, read_related_items,
    request_parking, read_requester, required_time, read_review_keys, schedule_fields, schedule_time_text,
    scheduled_run_fields, scheduled_time, staff_field_update, item_store, read_stored_state, time_text,
    unread_changes, validate_item, validate_closing_words, validate_item_text, validate_log_source,
    validate_review_keys, validate_schedule, validate_schedule_time, validate_time, with_marks, eta_text,
    folder as folder, is_page_source, item_type, later_value, list_folder_identity, native_question_kind,
    next_check_text, next_check_value, next_step_go_id, ordered_marks, parking_value, request_id,
    schedule_revision, series_run_limit, staff_id, time_value, title_type, unread_answer_ids,
    unread_reply_times, work_type,
)
from scripts.review_links import console_paths, item_links
from scripts.agents import remote, worker_lifecycle
from scripts.console_text import check as console_text
from scripts.lib import after_locks, conf, operation_deadline, process_group, stamped_rows
from scripts.lib.atomic_file import (
    AtomicDurabilityUnconfirmed, prepared_replacement, sync_folder, write_bytes_atomic, write_locked_atomic,
    write_rebuildable_locked_atomic, write_text_atomic,
)
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.user_zone import shown_time, user_zone, zone_label
from scripts.message import send_budget, send_result, session_send
from scripts.production import issues, list_exchange, new_item_answer
from scripts.production import goal, investigation, queue_order, record_store, repeat_rule, session_pane, staff
from scripts.production import update_registration
from scripts.review_links import list_draft, new_item_dialog, picture_links, question_path, question_record
from scripts.review_links import question_answers, reply_tokens, review_keys as change_keys
from scripts.review_links.validation_log import ValidationLogStart
from scripts.production.development_roles import base_kind



if TYPE_CHECKING:
    from scripts.notify import review
    from scripts.production import change_routing
    from scripts.review_links import review_submissions


class ParkingDeadlinePassed(ListError):
    """The request has a parking deadline that has passed."""


class ScheduleSelectionChanged(ActionChanged):
    """The saved schedule or selected run changed before the write."""


class ConflictingExchangeReplies(ListError):
    """The source has no exchange without a reply conflict."""


class SavedReadFailed(OSError):
    """The save is on disk, but the item could not be read again."""


class UnavailableListProducer(ListError):
    """The producer cannot take a new List assignment."""


class RetiredListProducer(UnavailableListProducer):
    """A retired producer cannot take an open List item."""


_NO_CURRENT_PRODUCER_ROW = "The producer has no current producer staff row."


class ListChip(StrEnum):
    """Item 941: one Show chip for each state, and Parked for the hidden items."""

    ALL = "all"
    NEW = "new"
    WORKING = "working"
    LATE = "late"
    NEEDS_ME = "needs-me"
    # Item 1037: a question item is in one of three chips until it closes.
    # Question: the question waits for nate's answer.
    QUESTION = "question"
    # Answering: nate asked, and the producer has not answered.
    ANSWERING = "answering"
    # Answered: the answer is back for nate to read.
    ANSWERED = "answered"
    BLOCKED = "blocked"
    PAUSED = "paused"
    DELIVERED = "delivered"
    CLOSED = "closed"
    PARKED = "parked"
    # List 2519: a Scheduled item waits for its start time. It is rare, so its chip comes last.
    SCHEDULED = "scheduled"

    @property
    def label(self) -> str:
        return self.value.replace("-", " ").capitalize()


class OrdinaryStateChip(StrEnum):
    FROM_ITEM_STATE = ""


type ReplyChip = ListChip | OrdinaryStateChip


WAIT_MARKS = list_design.WAIT_MARKS
class ListDecision(StrEnum):
    """Name what a List write tells the source record of an efficiency or proposal item."""

    DECLINED = "declined"
    APPROVED = "approved"


# decision_items imports the List, so the List finds it by its module name.
DECISION_ITEMS = "scripts.review_links.decision_items"
DECISION_REPORTS = (ReportKind.EFFICIENCY, ReportKind.PROPOSAL)


class ReportRetry(Enum):
    KEEP = "keep the filed report"
    UPDATE = "update the report before the action saves"


@dataclass(frozen=True)
class ReviewByShownId:
    """Select a review through its shown ID, which can be ambiguous."""

    value: str


@dataclass(frozen=True)
class ReviewByKey:
    """Select a review through an exact key."""

    value: str


class ReadCurrentUpdate(StrEnum):
    CURRENT = "current update"


class NoPageRequest(StrEnum):
    ABSENT = ""


class ReadCurrentRecipient(Enum):
    CURRENT = "current recipient"


@dataclass(frozen=True)
class PriorityWordsSubmission:
    notice: PageFeedback
    new_request: bool


class UnpreparedPriorityWords(Enum):
    KEEP_UNKNOWN = "keep the unprepared request unknown"


@dataclass(frozen=True)
class RefuseUnpreparedPriorityWords:
    words: str


@dataclass(frozen=True)
class PageItemNotice:
    """Save an item action and its notice in the same write."""

    request: str
    words: str
    action: Literal["remove", "park", "unpark", ReportVerdict.NOT_FIXED]
    form_words: str = ""
    parked_until: Parking = NoTimestamp.UNSET
    recipient: FeedbackRecipient = LegacyFeedbackRecipient.KEEPER
    origin: PageNoticeOrigin = PageNoticeOrigin.LIST_PAGE


@dataclass(frozen=True)
class ScheduledAssigneeCopy:
    """Send the original New item words to the selected Scheduled assignee."""

    draft: new_item_dialog.ScheduledDraftId
    recipient: staff.StaffId
    words: str


class NoScheduledAssigneeCopy(Enum):
    ABSENT = "no separate Scheduled assignee"


GO_UNDO_WINDOW = timedelta(seconds=10)


_IMAGE_ANSWER_NEXT_STEP = "act on nate's answer to picture "
feedback_claims: dict[tuple[Path, str], threading.Event] = {}
feedback_claims_lock = threading.Lock()


class NoDueRun(StrEnum):
    YET = "no run due"


@dataclass(frozen=True)
class DueRuns:
    starts: tuple[ScheduledRun, ...]
    remaining: Schedule
    missed: tuple[ScheduledRun, ...] = ()


class DeliveryUncertainty(StrEnum):
    NONE = "no uncertain notice"


@dataclass(frozen=True)
class UncertainNotice:
    kind: RunNotice


class ScheduledCheckState(StrEnum):
    READY = "check now"
    IDLE = "no check due"


@dataclass(frozen=True)
class ScheduledCheckAt:
    time: datetime


class ScheduleScope(StrEnum):
    UNSPECIFIED = ""
    THIS = "this"
    FOLLOWING = "following"
    ALL = "all"


class RemoveRepeat(StrEnum):
    KEEP_ONE_RUN = "keep one scheduled run"


class UseCurrentSchedule(StrEnum):
    AT_WRITE = "use the schedule at the time of the write"


@dataclass(frozen=True)
class ScheduleExpectation:
    revision: str
    run_number: int | repeat_rule.NoNextRun


class ScheduleChanges(TypedDict, total=False):
    start: datetime
    words: str
    start_feedback: str
    repeat: repeat_rule.RepeatRule | RemoveRepeat


class RepeatInSelectedRunZone(StrEnum):
    KEEP = "use the selected run's time zone for a new repeat rule"


class ScheduleOperation(StrEnum):
    EDIT = "schedule"
    REMOVE = "unschedule"
    START_NOW = "start-now"


def question_item_exchanges(item: ListItem) -> tuple[list_exchange.FiledExchange, ...]:
    """Find exchanges for the saved native question."""
    origin = item.native_question
    return (tuple(saved for saved in item.filed_exchanges if saved.source_key == origin.source_key)
            if isinstance(origin, NativeQuestionItem) else ())


def displayed_exchanges(item: ListItem) -> tuple[list_exchange.FiledExchange, ...]:
    if item.conversation is None or not isinstance(origin := item.native_question, NativeQuestionItem):
        return item.filed_exchanges
    replies = item.conversation.replies()
    saved = {list_exchange.exchange_message_id(exchange): exchange for exchange in item.filed_exchanges}
    prefix = origin.source_key + "/"
    for message in item.conversation.messages:
        if message.action is not list_exchange.ConversationAction.ASK or not message.id.startswith(prefix):
            continue
        exchange = saved.get(message.id)
        if exchange is None:
            to_nate = message.recipient is None
            exchange = list_exchange.FiledExchange(
                list_exchange.Source.STAFF_QUESTION if origin.kind is QuestionItemKind.TO_NATE
                else list_exchange.Source.SCOPED_REPLY,
                origin.source_key, message.id.removeprefix(prefix),
                list_exchange.Direction.QUESTION_TO_NATE if to_nate else list_exchange.Direction.ANSWER_TO_NATE,
                message.words, message.time, cast(staff.StaffId | list_exchange.Nate, message.sender),
                message.recipient or list_exchange.Nate.USER, list_exchange.QuestionWithoutAnswer.OPEN)
        reply = replies.get(message.id)
        if reply is not None and (reply.request or not isinstance(exchange.answer, list_exchange.ExchangeAnswer)):
            exchange = replace(exchange, answerer=reply.sender, answer=list_exchange.ExchangeAnswer(
                reply.words, reply.time, list_exchange.AnswerRead.READ))
        saved[message.id] = exchange
    return tuple(saved.values())


_QUESTION_PICTURE = re.compile(r"L[0-9]+/(Q[1-9][0-9]*)\n(.+)", re.DOTALL)


def question_picture_label(identity: str, question_id: str) -> str:
    """Name the question of a picture notice, so that the item shows the picture with the question."""
    return f"{identity}/{question_id}"


def latest_question_id(item: ListItem, words: str) -> str:
    """Find the question that the last ask with these words saved."""
    return next((entry.what.question_id for entry in reversed(item.log)
                 if isinstance(entry.what, QuestionRequestReceipt) and entry.what.request.words == words.strip()), "")


def question_picture(notice: PageFeedback) -> re.Match[str] | None:
    """Read the question ID and the picture line of a picture notice."""
    return _QUESTION_PICTURE.fullmatch(notice.words) if notice.action == "action-words" else None


def question_pictures(item: ListItem) -> dict[str, tuple[str, ...]]:
    """Give the lines of the pictures that arrived after the words of each question or conversation message."""
    lines: dict[str, dict[str, str]] = {}
    for entry in item.log:
        if isinstance(notice := entry.what, PageFeedback) and (picture := question_picture(notice)) is not None:
            lines.setdefault(picture[1], {})[notice.request] = picture[2]
    pictures = {question_id: tuple(found.values()) for question_id, found in lines.items()}
    if pictures and item.conversation is not None:
        pictures |= {message.id: pictures[message.local_question] for message in item.conversation.messages
                     if message.local_question in pictures}
    return pictures


def shown_questions(item: ListItem, questions: Iterable[question_record.Question]) -> tuple[question_record.Question, ...]:
    """Give the questions with their later pictures for display."""
    pictures = question_pictures(item)
    return tuple(replace(question, words=question_record.shown_words(question.words, pictures.get(question.question_id, ())))
                 for question in questions)


def _legacy_list_questions(item: ListItem) -> tuple[question_record.Question, ...]:
    conversation = item.conversation
    if conversation is None:
        return item.questions
    replies = conversation.replies()
    added = {message.local_question for message in conversation.messages if message.request}
    answered = {message.local_question for message in conversation.messages
                if message.local_question and (reply := replies.get(message.id)) is not None and reply.request}
    return tuple(replace(question, answer=None) if question.question_id in answered else question
                 for question in item.questions if question.question_id not in added)


def message_conversation(
    item: ListItem, keeper: staff.StaffId, *,
    source: tuple[list_exchange.FiledExchange, ...] | None = None,
) -> list_exchange.Conversation | None:
    if item.conversation is not None:
        return item.conversation
    if isinstance(item.keyless_question_kind, QuestionItemKind):
        return None
    native = question_item_exchanges(item) if source is None else source
    if item.question_kind is not NoQuestionItem.ORDINARY and not native:
        return None
    history = list_exchange.project_exchanges(native)
    if history is None:
        return None
    messages = list(history)
    ended = {entry.what.question.question_id for entry in item.log if isinstance(entry.what, QuestionClosed)}
    for question in item.questions:
        if question.answer is not None:
            # Keep the answer in the List record. It has no sender for a message.
            if item.state is ItemState.CLOSED or question.question_id in ended:
                continue
            return None
        identity = question.question_id
        messages.append(list_exchange.Message(identity, list_exchange.Nate.USER, question.words,
                        datetime.fromisoformat(question.asked_at), local_question=identity,
                        recipient=question.recipient_id(keeper)))
    if native and item.questions:
        if any(isinstance(message.time, list_exchange.TimeNotRecorded) for message in messages):
            return None
        messages.sort(key=lambda message: cast(datetime, message.time))
        for before, after in zip(messages, messages[1:]):
            if before.time == after.time and after.reply_to != before.id:
                return None
    if native and messages[0].id != list_exchange.exchange_message_id(_native_prompt(native)):
        return None
    origin = (list_exchange.ConversationOrigin.TO_NATE
              if isinstance(item.native_question, NativeQuestionItem) and item.native_question.kind is QuestionItemKind.TO_NATE
              else list_exchange.ConversationOrigin.FROM_NATE)
    conversation = list_exchange.Conversation(origin, messages[0].id if messages else "",
                                               list_exchange.ConversationTurn.NATE, tuple(messages))
    turn = conversation.next_turn(end=item.state is ItemState.CLOSED)
    return replace(conversation, turn=turn)


@dataclass(frozen=True)
class SavedMessage:
    item: ListItem
    message: list_exchange.Message
    repeated: bool = False


def _append_message(item: ListItem, conversation: list_exchange.Conversation,
                    message: list_exchange.Message, moment: datetime) -> ListItem:
    return list_records.project_conversation_questions(replace(item, updated=moment, conversation=conversation.append(message)))


@contextmanager
def _question_owner_lock(identity: str, owner: staff.StaffId, *, wait: bool = True) -> Generator[None]:
    path = update_registration.outstanding_path_for_owner(owner)
    with ExitStack() as locks:
        try:
            _ = locks.enter_context(update_registration.outstanding_lock(path) if wait else
                                    update_registration.outstanding_lock(path, wait=False))
        except record_store.QuestionOwnerLockBusy as error:
            raise record_store.QuestionOwnerLockBusy(f"{identity}: {error}") from error
        yield


def _question_lock(identity: str, registration: str, *, wait: bool = True) -> AbstractContextManager[None]:
    if not registration:
        return nullcontext()
    owner = update_registration.read_question_metadata(identity, registration).owner
    return _question_owner_lock(identity, owner, wait=wait)


def _item_question_lock(store: record_store.NumberedRecords, identity: str, *,
                        finish_answers: bool = True) -> AbstractContextManager[None]:
    """Finish saved answers before the owner lock and the List lock."""
    fields, body = store.read(identity)
    if finish_answers and "agent_questions" in fields:
        _finish_item_answers(store.owner, read_item(store, identity, fields, body))
    return _question_lock(identity, fields.get("question_registration", ""))


def item_question_lock(keeper: staff.StaffId, identity: str) -> AbstractContextManager[None]:
    """Wait for the question owner before a page action takes the List lock."""
    return _item_question_lock(item_store(keeper), identity, finish_answers=False)


def save_question_history(keeper: staff.StaffId, before: ListItem, history: str,
                          messages: tuple[list_exchange.Message, ...], origin: list_exchange.ConversationOrigin,
                          cancelled: frozenset[str]) -> None:
    """Save a verified import without a new update, notice or read mark."""
    store = item_store(keeper)
    with _question_lock(before.id, before.question_registration), store.locked():
        fields, body = store.read(before.id)
        current = list_records.read_item(store, before.id, fields, body)
        if current != before:
            raise ListError(f"{before.id} changed during the history move.")
        changed = replace(before, question_history=history)
        if messages:
            conversation = list_exchange.Conversation(origin, "", list_exchange.ConversationTurn.NATE, (), cancelled)
            for message in messages:
                changed = _append_message(changed, conversation, message, now())
                assert changed.conversation is not None
                conversation = changed.conversation
            turn = conversation.next_turn(end=before.state is ItemState.CLOSED)
            changed = replace(changed, conversation=replace(conversation, turn=turn), updated=before.updated)
        if changed == before:
            return
        fields["question_history"] = history
        if changed.conversation is not None:
            fields["conversation"] = list_exchange.encode_conversation(changed.conversation)
        checked = list_records.read_item(store, before.id, fields, body)
        if checked != changed or list_records.unread_answer_ids(checked) != list_records.unread_answer_ids(before):
            raise ListError(f"{before.id} did not preserve its history or read marks.")
        _write_projected_list_item(store, before.id, fields, body)


def _close_changes(store: record_store.NumberedRecords, before: ListItem, after: ListItem, closer: str) -> ListItem:
    """Give Works to each open change when this write closes the item. A write of a question asks for the answer first.

    The caller holds the List lock and saves the result. The cleanup waits for locks that come before the List lock,
    so it runs after the last lock ends. It reads the change again, so a write that failed changes no check.
    """
    if before.state is ItemState.CLOSED or after.state is not ItemState.CLOSED or not after.reviews:
        return after
    from scripts.production import change_review, item_changes
    closer = list_records.shown_source(closer or after.closed_by)
    if item_changes.moved():
        after = change_review.with_close_verdicts(after, closer)
        after_locks.run_after_locks(partial(change_review.finish_close_verdicts, store.owner, before, after))
        return after

    def record_in_the_tables() -> None:
        try:
            closed = list_records.load(store.owner, after.id).state is ItemState.CLOSED
        except (OSError, ValueError) as error:
            print(f"{after.id}: cannot read the item to save Works for its changes: {error}", file=sys.stderr)
            return
        if closed:
            change_review.record_close_verdicts(store.owner, after.id, after.reviews, closer)

    after_locks.run_after_locks(record_in_the_tables)
    return after


def _answer_author(record: update_registration.QuestionRecord) -> str:
    from scripts.review_links import review_events

    recorder = list_records.shown_source(record.item.get("closed_by", ""))
    if record.closing_action == "answer" and recorder and recorder != list_exchange.Nate.USER:
        return review_events.RECORDED_ANSWER_PREFIX + staff.snapshot().page_name(recorder)
    return list_exchange.Nate.USER.value


def _close_answered_changes(store: record_store.NumberedRecords, before: ListItem, after: ListItem,
                            author: str = list_exchange.Nate.USER.value) -> ListItem:
    """Give Works only when an answer of nate closes the question. A withdrawn question leaves its changes open."""
    origin = after.native_question
    native = tuple(exchange for exchange in displayed_exchanges(after)
                   if isinstance(origin, NativeQuestionItem) and exchange.source_key == origin.source_key)
    prompt = _native_prompt(native) if native else None
    if (prompt is None or prompt.answerer != list_exchange.Nate.USER
            or not isinstance(prompt.answer, list_exchange.ExchangeAnswer)):
        return after
    return _close_changes(store, before, after, author)


def waiting_work_questions(conversation: list_exchange.Conversation, closed: Timestamp) -> frozenset[str]:
    """Only questions that nate asked after the last close can still wait."""
    return frozenset(message.local_question for message in conversation.waiting()
                     if message.local_question and message.sender is list_exchange.Nate.USER
                     and message.request.startswith("work/")
                     and (not isinstance(closed, datetime) or isinstance(message.time, datetime) and message.time > closed))


def active_questions(item: ListItem) -> tuple[question_record.Question, ...]:
    """Keep answers and questions that still wait. Studio rows already have this selection."""
    if item.display_only:
        return item.questions
    if item.state is not ItemState.CLOSED:
        if item.conversation is None:
            return item.questions
        return list_exchange.uncancelled_questions(item.questions, item.conversation)
    waiting = waiting_work_questions(item.conversation, item.closed) if item.conversation else frozenset[str]()
    return tuple(q for q in item.questions if q.answer is not None or q.question_id in waiting)


def _reply_questions(item: ListItem) -> tuple[question_record.Question, ...]:
    """Include archived questions for late answers. A replacement has no archive entry."""
    if item.state is not ItemState.CLOSED:
        return item.questions
    known = {q.question_id for q in item.questions}
    return (*item.questions, *(entry.what.question for entry in item.log
                               if isinstance(entry.what, QuestionClosed) and entry.what.question.question_id not in known))


def _is_ended_nate_question(item: ListItem, ask: list_exchange.Message) -> bool:
    return ask.sender is list_exchange.Nate.USER and any(
        q.question_id == ask.local_question for q in _reply_questions(item))


def _answer_event_time(item: ListItem, asked: datetime, moment: datetime) -> datetime:
    moment = max(moment, _with_zone(asked))
    return max(moment, item.closed) if isinstance(item.closed, datetime) else moment


def open_question_ids(item: ListItem) -> frozenset[str]:
    return frozenset(question.question_id for question in active_questions(item) if question.answer is None)


@contextmanager
def _question_locks(source: Path, ids: frozenset[str], *, wait: bool = True) -> Generator[None]:
    """Take locks in order. Never wait for a question while holding the List lock."""
    with after_locks.lock_scope(), ExitStack() as locks:
        for identity in sorted(ids):
            lock = locks.enter_context(exclusive(question_record.lock_path(source, identity), wait=wait))
            if lock is LockResult.BUSY:
                raise BlockingIOError("The question is in use. Try again.")
        yield


def save_message(
    keeper: staff.StaffId, identity: str, *, sender: staff.StaffId | list_exchange.Nate,
    action: list_exchange.ConversationAction, words: str, reply_to: str = "", request: str,
    recipient: staff.StaffId | None = None, notify: bool = False,
    check: Callable[[ListItem], object] | None = None,
    source: tuple[list_exchange.FiledExchange, ...] | None = None,
    unavailable_producer: staff.StaffId | None = None,
    outbound_words: str = "", log_source: str = "", answered_at: datetime | None = None,
    locked_store: _LockedListStore | None = None, source_slot: str = "", review_unavailable: str = "",
    supersedes: frozenset[str] | None = None, reserved_questions: tuple[str, ...] = (),
    answer_author: str = list_exchange.Nate.USER.value,
) -> SavedMessage | None:
    """Save the conversation before a caller claims delivery."""
    targets = supersedes or frozenset()
    source_store = item_store(keeper) if locked_store is None else locked_store.records()
    source_path = source_store.path(identity)
    if locked_store is not None and source_path == locked_store.guarded_source:
        targets -= locked_store.guarded_questions
    with (_question_locks(source_path, targets, wait=locked_store is None),
          _item_question_lock(source_store, identity, finish_answers=locked_store is None),
          (_LockedListStore.hold(keeper) if locked_store is None else nullcontext(locked_store)) as locked):
        store = locked.records()
        item = list_records.load_from_store(store, identity, list_records.kept_zone())
        conversation = message_conversation(item, keeper, source=source)
        if conversation is None:
            print(f"List conversation {keeper}/{identity}: no verified legacy message binding.", file=sys.stderr)
            return None
        prior = next((message for message in conversation.messages if message.request == request), None)
        if prior is not None:
            if ((prior.sender, prior.action, prior.words) != (sender, action, words)
                    or reply_to and prior.reply_to != reply_to):
                raise ListError("This request already has a different action or words.")
            return SavedMessage(item, prior, True)
        if check is not None:
            _ = check(item)
        if not request or not words.strip():
            raise ListError("Enter words and a request ID.")
        opened = action is list_exchange.ConversationAction.ASK
        keep_closed = False
        moment = now()
        replies = conversation.replies()
        if opened:
            if supersedes:
                open_ids = {ask.id for ask in conversation.messages if ask.recipient is not None
                            and ask.id not in replies and ask.id not in conversation.cancelled}
                if not supersedes <= open_ids:
                    raise ActionChanged("The previous question changed.")
                conversation = replace(conversation, cancelled=conversation.cancelled | supersedes)
            if recipient is None:
                raise ListError("A question needs a recipient.")
            if reply_to and not any(message.id == reply_to for message in conversation.messages):
                raise ListError("The question has no saved message to follow.")
            if not reply_to and conversation.messages:
                reply_to = conversation.messages[-1].id
        else:
            target = next((ask for ask in conversation.messages if ask.id == reply_to), None)
            if (target is None or target.action is not list_exchange.ConversationAction.ASK or reply_to in replies
                    or reply_to in conversation.cancelled and not (
                        action is list_exchange.ConversationAction.REPLY and _is_ended_nate_question(item, target))):
                raise ActionChanged("The selected question has no open reply.")
            if (action is list_exchange.ConversationAction.REPLY and target.local_question
                    and target.sender is list_exchange.Nate.USER):
                work = item.state is ItemState.CLOSED and target.local_question in waiting_work_questions(conversation, item.closed)
                late = reply_to in conversation.cancelled or (
                    item.state is ItemState.CLOSED and not work and _is_ended_nate_question(item, target))
                keep_closed = item.state is ItemState.CLOSED and (work or late)
                if late:
                    members = staff.snapshot()
                    member = members.by_id(staff.StaffId(sender))
                    answerer = (_QuestionAnswerer(member, _active_list_keeper(members)) if member is not None
                                else NoQuestionAnswerer.ABSENT)
                    _ = ListQuestionStore(keeper, answerer=answerer).require_answerer(item, target.local_question)
                if keep_closed:
                    asked = target.time if isinstance(target.time, datetime) else moment
                    moment = _answer_event_time(item, asked, moment)
            conversation = replace(conversation, cancelled=conversation.cancelled - {reply_to})
        question_ids = [question.question_id for question in item.questions]
        question_ids.extend(ask.local_question for ask in conversation.messages if ask.local_question)
        question_ids.extend(reserved_questions)
        question_ids.extend(entry.what.question.question_id for entry in item.log
                            if isinstance(entry.what, QuestionClosed))
        local_id = f"Q{1 + max((int(key[1:]) for key in question_ids), default=0)}" if opened else ""
        key = local_id or f"message/{request}"
        current = item
        if opened and supersedes:
            current = replace(item, questions=tuple(q for q in item.questions if q.question_id not in supersedes))
        if opened and sender is list_exchange.Nate.USER and item.state is ItemState.CLOSED:
            ended = frozenset(ask.id for ask in conversation.waiting() if ask.local_question)
            conversation = replace(conversation, cancelled=conversation.cancelled | ended)
            if isinstance(item.closed, datetime):
                moment = max(moment, item.closed + timedelta(microseconds=1))
            current = _archive_unanswered_questions(current, moment, PAGE_SOURCE)
        intent = list_exchange.SendIntent(recipient, secrets.token_hex(32)) if notify and recipient is not None else None
        message = list_exchange.Message(key, sender, words, answered_at or moment, reply_to, request, action,
                                        intent, local_id, recipient if opened else None, unavailable_producer, source_slot,
                                        review_unavailable)
        changed = _append_message(current, conversation, message, moment)
        if outbound_words and intent is not None:
            notice = PageFeedback(intent.key, outbound_words, action="action-words", recipient=intent.recipient,
                                  origin=PageNoticeOrigin.CLI, carries_action_words=True)
            changed = replace(changed, log=(*changed.log, ItemChange(moment, notice, PAGE_SOURCE)))
        if opened:
            if item.question_kind is not NoQuestionItem.ORDINARY and item.state in (ItemState.NEW, ItemState.ANSWERED):
                changed = _move_question(changed, QuestionMove.FOLLOW_UP, ItemState.WORKING, moment, PAGE_SOURCE)
            followup = item.question_kind is not NoQuestionItem.ORDINARY
            if followup:
                changed = with_marks(_clear_unread(changed), changed.marks - {ItemMark.NEW_ANSWER})
            receipt = QuestionRequestReceipt(PageRequest(request, "question", words), local_id, followup)
            changed = replace(changed, log=(*changed.log, ItemChange(moment, receipt, PAGE_SOURCE)))
        elif action is list_exchange.ConversationAction.REPLY:
            target = next(message for message in conversation.messages if message.id == reply_to)
            event = QuestionAnswered(target.local_question) if target.local_question else None
            if event is not None:
                changed = replace(changed, log=(*changed.log, ItemChange(moment, event, log_source or str(sender))))
            changed = replace(changed, unread_since=moment)
        if changed.conversation is not None and not keep_closed:
            turn = changed.conversation.turn
            if turn is list_exchange.ConversationTurn.CLOSED and item.question_kind is not NoQuestionItem.ORDINARY:
                changed = with_marks(changed, changed.marks - {ItemMark.NEEDS_ME, ItemMark.NEW_ANSWER})
                changed = _move_question(changed, QuestionMove.FILE, ItemState.CLOSED, moment, PAGE_SOURCE)
            elif not opened and (turn is list_exchange.ConversationTurn.NATE or item.question_kind is NoQuestionItem.ORDINARY):
                if (item.question_kind is not NoQuestionItem.ORDINARY and item.state in (ItemState.WORKING, ItemState.CLOSED)
                        and not working_question_to_nate(keeper, item)):
                    changed = _move_question(changed, QuestionMove.REPLY, ItemState.ANSWERED, moment, PAGE_SOURCE)
                elif item.question_kind is NoQuestionItem.ORDINARY and changed.state in MARKABLE_STATES:
                    changed = _record_marks(changed, changed.marks | {ItemMark.NEW_ANSWER}, moment, log_source or str(sender))
        changed = _work_change(store, item, changed, moment, log_source or str(sender))
        changed = _close_answered_changes(store, item, changed, answer_author)
        try:
            _save_ask_changes(store, item, changed)
        except AtomicDurabilityUnconfirmed:
            saved = list_records.load(keeper, identity)
            if saved.conversation != changed.conversation:
                raise
        return SavedMessage(changed, message)


def question_origin_from_link(key: str) -> NativeQuestionItem | NoQuestionItem:
    if not key.startswith("submission/"):
        return NoQuestionItem.ORDINARY
    try:
        submission = new_item_dialog.read_submission_key(key)
    except ValueError:
        return NoQuestionItem.ORDINARY
    if submission.kind is new_item_dialog.SubmissionKind.QUESTION:
        return NativeQuestionItem(QuestionItemKind.FROM_NATE, f"submission/question/{submission.request_id}")
    return NoQuestionItem.ORDINARY


def _added_review_link(added: ItemChange) -> str:
    if not isinstance(added.what, FieldChange) or added.what.action != "Added":
        return ""
    evidence = added.what.fields.get("evidence", "").partition("\n")[0]
    try:
        url = urlsplit(evidence)
        if url.path == "/console/review.html":
            keys = parse_qs(url.fragment).get("jump", [])
            return keys[0] if len(keys) == 1 else ""
        if url.path == "/console/":
            fields = parse_qs(url.query)
            places = fields.get(console_paths.CONSOLE_PLACE_PREFIX + "studio", [])
            if fields.get("page") != ["studio"] or len(places) != 1:
                return ""
            place = urlsplit(places[0])
            if (place.scheme or place.netloc) and (place.scheme, place.netloc) != (url.scheme, url.netloc):
                return ""
            url = place
        if url.path == new_item_dialog.STUDIO_CARD_PATH:
            fields = parse_qs(url.query, keep_blank_values=True)
            keys = fields.get("body", [])
            if fields.keys() == {"body"} and len(keys) == 1:
                return keys[0]
    except ValueError:
        return ""
    return ""


def item_filing(item: ListItem) -> new_item_dialog.CommandFiling | new_item_dialog.NoCommandFiling:
    return (new_item_dialog.command_filing_source(item.log[0].source) if item.log
            else new_item_dialog.NoCommandFiling.RECORDED)


def _new_item_source(source: str) -> bool:
    """Tell if an Added source names the New item window or `/new_item`."""
    return (source in ("nate via New item", "nate via /new_item")
            or isinstance(new_item_dialog.command_filing_source(source), new_item_dialog.CommandFiling))


def nate_filed_with_new_item(item: ListItem) -> bool:
    return item.requested_by is RequestedBy.NATE and bool(item.log) and _new_item_source(item.log[0].source)


def original_question_link(item: ListItem) -> str:
    """Find the Review link saved when this List item was added."""
    if not item.log:
        return ""
    key = _original_question_link(iter(item.log))
    return key if key and not question_reports(item) else ""


def _original_question_link(log: Iterator[ItemChange]) -> str:
    added = next(log, None)
    if added is None:
        return ""
    if not is_page_source(added.source) and not _new_item_source(added.source):
        return ""
    if key := _added_review_link(added):
        return key
    if not is_page_source(added.source) and (link := next(log, None)) is not None:
        if (link.time == added.time and link.source == added.source and isinstance(link.what, ReviewLinksChanged)
                and link.what.action == "Linked reviews" and len(link.what.keys) == 1):
            return link.what.keys[0]
    return ""


def question_item(item: ListItem) -> QuestionItemKind | NoQuestionItem:
    return item.question_kind


@dataclass(frozen=True)
class ListOwnerUpdateCaller:
    member: staff.StaffRow


@dataclass(frozen=True)
class SavedEdit:
    before: ListItem
    item: ListItem


@dataclass(frozen=True)
class UnchangedEdit:
    item: ListItem


ListEdit = SavedEdit | UnchangedEdit


class ProducerRecordOmission(StrEnum):
    OUTSIDE_SCOPE = "outside the producer's scope"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class ProducerListRead:
    items: list[ListItem]
    incomplete: bool


class ItemChanges(ItemFieldChanges, total=False):
    not_before: datetime
    part_of: int | list_records.NoPlan
    eta: Eta
    state: ItemState
    tags: tuple[Tag, ...]


class NextNumber(StrEnum):
    AVAILABLE = "next available number"


@dataclass(frozen=True)
class ReservedNumber:
    """A number that reserve_numbers gave before its item was made."""

    number: int


def reserve_numbers(keeper: staff.StaffId, count: int) -> tuple[ReservedNumber, ...]:
    """Reserve item numbers in order, with no item. A number that gets no item stays unused."""
    if count < 0:
        raise ListError("The number of items cannot be negative.")
    if not count:
        return ()
    with _list_allocation(item_store(keeper)):
        numbers = reserve_change_backfill_numbers(keeper, count, ())
    return tuple(ReservedNumber(number) for number in numbers)


@contextmanager
def locked_item(keeper: staff.StaffId, identity: str) -> Generator[ListItem]:
    """Read the item and hold its List write lock."""
    with item_store(keeper).locked():
        yield list_records.load(keeper, identity)


def destination_key(destination: list_destination.ListDestination) -> tuple[Path, int]:
    return list_folder_identity(destination.keeper), destination.number


def unique_destinations(destinations: Iterable[list_destination.ListDestination]) -> tuple[list_destination.ListDestination, ...]:
    """Keep the first saved keeper for each physical row."""
    by_row: dict[tuple[Path, int], list_destination.ListDestination] = {}
    for destination in destinations:
        _ = by_row.setdefault(destination_key(destination), destination)
    return tuple(by_row.values())


def same_destination(first: list_destination.ListDestination, second: list_destination.ListDestination) -> bool:
    return destination_key(first) == destination_key(second)


def _same_list_item(first_keeper: staff.StaffId, first_id: str,
                    second_keeper: staff.StaffId, second_id: str) -> bool:
    if first_id != second_id:
        return False
    number = int(first_id.removeprefix("L"))
    return same_destination(list_destination.ListDestination(first_keeper, number),
                            list_destination.ListDestination(second_keeper, number))


def now() -> datetime:
    return datetime.now(UTC)


def parking_active(value: Parking, moment: datetime) -> bool:
    return question_path.later_active(later_value(value), moment)


def require_active_parking(value: Parking, moment: datetime) -> None:
    """Refuse a parking deadline that has passed."""
    if not parking_active(value, moment):
        raise ParkingDeadlinePassed("Choose a future parking date.")


def _run_delivery_fields(delivery: RunDelivery) -> dict[str, object]:
    match delivery.confirmation:
        case AwaitingConfirmation(deadline):
            confirmation, confirm_by = "waiting for confirmation", time_text(deadline)
        case AwaitingArrival(report_at):
            confirmation, confirm_by = "waiting for arrival", time_text(report_at)
        case waiting_or_result:
            confirmation, confirm_by = waiting_or_result.value, ""
    return {"key": delivery.key, **scheduled_run_fields(delivery.run),
            "title": delivery.title, "owner": delivery.owner, "producer": delivery.producer,
            "log_index": delivery.log_index,
            "confirmation": confirmation, "confirm_by": confirm_by,
            "notices": [[notice.kind, notice.state] for notice in delivery.notices]}


def _check_series_limit(schedule: Schedule) -> None:
    if not isinstance(schedule, ScheduledSeries):
        return
    limit = schedule.run_allowance
    if schedule.runs_used >= limit:
        raise ListError(f"the series has no runs left under the limit of {limit}")
    end = schedule.rule.end
    if isinstance(end, repeat_rule.RunCount) and schedule.pending_count(end) > limit - schedule.runs_used:
        raise ListError(f"COUNT exceeds the series limit of {limit} runs")
    if isinstance(end, repeat_rule.RunCount) or schedule.exceptions or isinstance(schedule.following_runs, RetainedFollowingRuns):
        schedule.validate_run_times()


def parking_date(moment: datetime, zone: tzinfo) -> str:
    return moment.astimezone(zone).date().isoformat()


def list_time(moment: datetime, today: datetime) -> str:
    local = moment.astimezone(today.tzinfo)
    return local.strftime("%H:%M %Z" if local.date() == today.date() else "%Y-%m-%d %H:%M %Z")


_ETA_INPUT_STATUSES = (EtaStatus.NO_ETA_YET, EtaStatus.DELIVERED)
_ETA_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_ETA_DATE = re.compile(r"([A-Z][a-z]{2}) ([0-9]{1,2})(?: ([01][0-9]|2[0-3]):([0-5][0-9]) (\S+))?")
_ETA_INPUT_ERROR = ("Use --eta with Mon D, Mon D HH:MM ZONE, No ETA yet, or Delivered. "
                    + "For other details, put the reason in --latest-status.")


def _cli_eta(text: str) -> datetime | date | EtaStatus:
    if text == LegacyEtaWord.WAITING_FOR_NATE:
        raise ListError('Use --mark "Needs me" with a sentence.')
    if text == LegacyEtaWord.PAUSED:
        raise ListError("Use --mark Paused.")
    if text == LegacyEtaWord.NO_TIME_YET:
        raise ListError("Use No ETA yet in place of No time yet. " + _ETA_INPUT_ERROR)
    if text in _ETA_INPUT_STATUSES:
        return EtaStatus(text)
    match = _ETA_DATE.fullmatch(text)
    if match is None or match[1] not in _ETA_MONTHS:
        raise ListError(_ETA_INPUT_ERROR)
    month, day = _ETA_MONTHS.index(match[1]) + 1, int(match[2])
    zone = user_zone()
    today = now().astimezone(zone).date()
    dates: list[date] = []
    # Four years on each side also cover the nearest leap day.
    for year in range(max(date.min.year, today.year - 4), min(date.max.year, today.year + 4) + 1):
        try:
            dates.append(date(year, month, day))
        except ValueError:
            continue
    if not dates:
        raise ListError(_ETA_INPUT_ERROR)
    nearest = min(dates, key=lambda candidate: abs(candidate - today))
    if match[5] is None:
        return nearest
    moment = datetime(nearest.year, month, day, int(match[3]), int(match[4]), tzinfo=zone)
    for fold in (0, 1):
        local = moment.replace(fold=fold)
        if local.astimezone(UTC).astimezone(zone) == local and zone_label(local) == match[5]:
            return local
    raise ListError(_ETA_INPUT_ERROR)


def working_eta(eta: Eta) -> Eta:
    """Give the ETA for Working state. Keep dates and legacy ETA descriptions."""
    return EtaStatus.NO_ETA_YET if isinstance(eta, EtaStatus) else eta


def _with_working_eta(item: ListItem) -> ListItem:
    eta = working_eta(item.eta) if item.state is ItemState.WORKING else item.eta
    return replace(item, eta=eta) if eta != item.eta else item


def eta_due(eta: Eta, *, zone: tzinfo | None = None) -> datetime | None:
    if isinstance(eta, datetime):
        return eta
    if isinstance(eta, date) and eta < date.max:
        return datetime.combine(eta + timedelta(days=1), time.min, tzinfo=zone or user_zone())
    if isinstance(eta, EtaRange):
        return eta.latest
    return None


def late_reason(item: ListItem | ListSummary, moment: datetime, *, zone: tzinfo | None = None,
                model: list_settings.Model = list_settings.Model.NEW, followup: bool = False) -> str:
    """Use the end of a date or range as the deadline."""
    if item.state is not ItemState.WORKING:
        return ""
    if model is list_settings.Model.NEW and not followup and isinstance(item, ListItem) and waits_for_nate_answer(item):
        return ""
    due = eta_due(item.eta, zone=zone)
    if due is None:
        return "Late: no ETA"
    return "Late: the ETA passed" if due < moment else ""


_SOURCE_CLOCK = re.compile(r"(?:^|(?<=[\s,]))(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.,]\d+)?)?"
                           + r"(?: [A-Z]{2,6}|Z| ?[+-]\d{2}(?::?\d{2})?)?$")


def source_without_clock(source: str) -> str:
    """Remove a hand-written clock time from the end of a log source."""
    text = source.rstrip()
    for boundary in re.finditer(r"^|[ \t,]", text):
        start = boundary.end()
        suffix = text[start:]
        try:
            _ = datetime.fromisoformat(suffix)
        except ValueError:
            continue
        try:
            _ = date.fromisoformat(suffix)
        except ValueError:
            return text[:start].rstrip(" ,\t")

    clock = _SOURCE_CLOCK.search(text)
    return text[:clock.start()].rstrip(" ,\t") if clock else source


def _cleared_needs_me(before: ListItem, after: ListItem) -> bool:
    return ItemMark.NEEDS_ME in before.marks and ItemMark.NEEDS_ME not in after.marks


def _left_paused(before: ListItem, after: ListItem) -> bool:
    return (ItemMark.PAUSED in before.marks and ItemMark.PAUSED not in after.marks
            and after.state in MARKABLE_STATES)


def _mark_log_fields(before: ListItem, after: ListItem) -> LogFields:
    fields: LogFields = {}
    if before.marks != after.marks:
        fields["marks"] = after.marks
    if before.needs_me_sentence != after.needs_me_sentence:
        fields["needs_me_sentence"] = after.needs_me_sentence
    return fields


def _record_marks(item: ListItem, marks: frozenset[ItemMark], moment: datetime, source: str) -> ListItem:
    changed = with_marks(item, marks)
    if not (fields := _mark_log_fields(item, changed)):
        return item
    event = ItemChange(moment, FieldChange("Updated", fields), source)
    return replace(changed, updated=max(item.updated, moment), log=(*changed.log, event))


def filing_requester(author: staff.StaffId, members: staff.StaffSnapshot) -> ListRequester:
    member = members.by_id(author)
    return member.id if member is not None else read_requester(author)


def _stored_ask(ask: Ask) -> dict[str, object]:
    fields: dict[str, object] = {
        "ask_id": ask.ask_id, "kind": ask.kind.value, "what": ask.what, "why": ask.why, "target": ask.target,
        "config": ask.config, "opened": ask.opened.isoformat(), "closed": time_text(ask.closed), "go_id": ask.go_id,
    }
    if isinstance(ask.details, ChoiceDetails):
        fields.update(answers=list(ask.details.answers), then=ask.details.then)
        if isinstance(ask.status, ChoiceAnswered):
            fields["answer"] = ask.status.answer
    if ask.withdrawn:
        fields["withdrawn"] = True
    if ask.kind is AskKind.GO:
        fields["state"] = ask.state.value
        if isinstance(ask.details, GoRequestDetails):
            fields.update(team=ask.details.team, stops=ask.details.stops, command=ask.details.command)
        if isinstance(ask.status, GoResult):
            fields.update(result=ask.status.result, result_at=ask.status.result_at.isoformat())
    return fields


def open_asks(item: ListItem) -> tuple[Ask, ...]:
    return tuple(ask for ask in item.asks if ask.is_open)


def title_limit_failure(title: str, *, page: bool = True) -> str:
    """Return the refusal for a title over the limit, or an empty string."""
    settings = conf.read_or_repository("the_list", missing_keys_from_repository=True)
    try:
        limit = settings.value("max_chars.title", conf.positive_whole, recover_invalid=False)
    except conf.Unusable as error:
        if page:
            raise
        raise ListError(f"A title needs a valid max_chars.title in {settings.source}.") from error
    if len(title) <= limit:
        return ""
    return (f"A title has {len(title)} characters. The limit is {limit}. "
            + "A title states the work to do. A Bug title states the fix. "
            + "An Enhancement title states the new ability. Put results and details in the status.")


def require_title_limit(title: str, *, page: bool = False) -> None:
    """Check a title supplied for a new or changed item."""
    if failure := title_limit_failure(title, page=page):
        raise ListError(failure)


# Item 753 (nate, 12-01): each item with no type gets its most likely type from its own words.
# A lead word before a colon that is not a type word, and what it means.
_LEAD_TYPES = {"unstable test": ItemType.BUG, "flaky test": ItemType.BUG, "goal": ItemType.ENHANCEMENT,
               "job": ItemType.TASK}
# Lead words that a migrated change row carries before its own words.
_LEADS_TO_SKIP = ("no longer applies:", "this is an addition you did not ask for:")
_DIRECTIVE = re.compile(r"(?:nate|you)\s+\w+s\b|(?:remove|move|delete|review|check|confirm|measure|run|ask|clean|rename"
                        + r"|migrate|make|set|test|verify|decide|choose|retire|merge|install)\b")
# A line that says what a thing now does is an outcome, not a directive, even when it starts with a verb.
_OUTCOME = re.compile(r"\b(?:now|no longer|is|are|shows?|has|gives|says|accepts|counts|equals?|opens?)\b")
_QUESTION = re.compile(r"(?:should|how come)\b")
_INVESTIGATION = re.compile(r"(?:investigate|assess|find (?:the cause|out|why)|why|cause of)\b")
_PROPOSAL = re.compile(r"(?:a )?(?:mockup|proposal)\b|(?:plan|design)\b|.*\bplan$")
_REPAIR = re.compile(r"\b(?:no longer|bug|fix(?:e[sd]|ing)?|repair\w*|broken|break\w*|crash\w*|fail\w*|error\w*|wrong|flak\w*"
                     + r"|unstable|lost|lose[sn]?|stuck|hang\w*|false|overlap\w*|correct\w*|never|keeps?|stays?"
                     + r"|again|slow\w*|overloaded|missed|leak\w*|race|corrupt\w*)\b")
# The lead word of a commit subject, as in "fix(list): ...".
_COMMIT_LEAD = re.compile(r"(\w+)(?:\([^)]*\))?!?:")
_COMMIT_TYPES = {"fix": ItemType.BUG, "feat": ItemType.ENHANCEMENT, "perf": ItemType.ENHANCEMENT}


def likely_type(title: str, commit_subjects: Iterable[str] = ()) -> ItemType:
    """Give the most likely type of an item from its title (item 753).

    A type word before a colon decides. A question is a Question, a true directive is a Task, a repair is a Bug.
    When the title has no sign, the lead word of a commit subject ("fix", "feat") decides.
    All else is a new or better thing: an Enhancement.
    """
    if isinstance(named := title_type(title), ItemType):
        return named
    words = " ".join(title.split()).casefold()
    for skip in _LEADS_TO_SKIP:
        words = words.removeprefix(skip).strip()
    lead, colon, _ = words.partition(":")
    if colon and (kind := _LEAD_TYPES.get(lead.strip())) is not None:
        return kind
    if words.endswith("?") or _QUESTION.match(words):
        return ItemType.QUESTION
    if _INVESTIGATION.match(words):
        return ItemType.INVESTIGATION
    if _PROPOSAL.match(words):
        return ItemType.PROPOSAL
    if _DIRECTIVE.match(words) and not _OUTCOME.search(words):
        return ItemType.TASK
    if _REPAIR.search(words):
        return ItemType.BUG
    leads = [kind for subject in commit_subjects
             if (match := _COMMIT_LEAD.match(subject.strip())) and (kind := _COMMIT_TYPES.get(match.group(1).casefold()))]
    return leads[0] if leads else ItemType.ENHANCEMENT


def approved_type(title: str) -> ItemType:
    """Give the type of approved or started work. It is no longer a Question or a Proposal, whatever its title."""
    kind = likely_type(title)
    return ItemType.ENHANCEMENT if kind in (ItemType.QUESTION, ItemType.PROPOSAL) else kind


def _check_tag_count(tags: tuple[Tag, ...]) -> None:
    """Item 941 caps the tags at max_tags. Only a save checks it, so an older record stays readable."""
    if not tags:
        return
    limit = conf.read("the_list").whole("max_tags")
    if len(tags) > limit:
        raise ListError(f"An item has at most {limit} tags. Remove a tag first.")


def request_fields(request: PageRequest) -> dict[str, str]:
    fields = {"request": request_id(request.request), "action": request.action, "words": request.words, "form_words": request.form_words}
    if request.parked_until is not NoTimestamp.UNSET:
        fields["parked_until"] = question_path.write_later(later_value(request.parked_until))
    return fields


def _log_content(content: LogContent) -> dict[str, object]:
    if isinstance(content, list_records.UnknownLogEntry):
        return content.raw
    if isinstance(content, list_records.StepStarted):
        return {"action": "Step started", "event_id": content.event_id, "working_count": content.working_count,
                "tool": content.tool, "worker": content.worker, "step": content.step, "started": content.started.isoformat()}
    if isinstance(content, list_records.NotBeforePassed):
        return {"action": "Not before passed", "not_before": content.not_before.isoformat()}
    if isinstance(content, list_records.QueueDone):
        return {"action": "Queue done", "row": content.row}
    if isinstance(content, list_records.PlanApproved):
        return {"action": "Plan approved", "revision": content.revision, "button": content.button}
    if isinstance(content, ChangeVerdict):
        if "\n" in content.words or "\r" in content.words:
            words = json.dumps(content.words, ensure_ascii=False)
            return {"note": f"{CHANGE_VERDICT_MULTILINE_NOTE}{content.evidence_key}: {words}"}
        return {"note": f"{CHANGE_VERDICT_NOTE}{content.evidence_key}: {content.words}"}
    if isinstance(content, str):
        return {"note": content}
    if isinstance(content, LegacyFieldChange):
        return {"note": content.note}
    if isinstance(content, PageParkingChange):
        return {"action": content.action, "fields": encode_log_fields(content.fields), "request": request_id(content.request)}
    if isinstance(content, OwnerUpdateChange):
        return {"action": content.action, "fields": encode_log_fields(content.fields), "owner_update": True}
    if isinstance(content, FieldChange):
        return {"action": content.action, "fields": encode_log_fields(content.fields)}
    if isinstance(content, TagsChanged):
        tags = ", ".join(tag.text for tag in content.tags) or EMPTY_TAG_LIST_TEXT
        return {"note": TAG_CHANGE_NOTE + tags}
    if isinstance(content, QuestionAnswered):
        return {"action": "Answered", "question_id": read_question_id(content.question_id)}
    if isinstance(content, ReturnedAnswer):
        return {"action": "Returned answer", "source_key": content.identity.source_key,
                "exchange_id": content.identity.exchange_id, "words": content.words}
    if isinstance(content, QuestionClosed):
        return {"action": "Question closed with item", "question": question_record.stored(content.question)}
    if isinstance(content, MarkedRead):
        receipt: dict[str, object] = {"action": "Marked read"}
        if isinstance(content, MarkedReadKeepingUpdates):
            receipt["first_unseen"] = content.first_unseen
        if isinstance(content.through, datetime):
            receipt["through"] = content.through.isoformat()
        return receipt
    if isinstance(content, Reopened):
        return {"action": "Reopened"}
    if isinstance(content, UnparkedForDelivery):
        if isinstance(content.reason, LinkedChangeDelivered):
            # Preserve old entries when saving the item.
            return {"action": "Unparked", "delivered_change": content.reason.key}
        return {"action": "Unparked", "delivered_item": True}
    if isinstance(content, Unparked):
        return {"action": "Unparked"}
    if isinstance(content, ReviewLinksChanged):
        return {"action": content.action, "keys": content.keys}
    if isinstance(content, EvidenceCopyRemoved):
        return {"action": "Removed Evidence copy", "copy": content.copy}
    if isinstance(content, list_records.AgentQuestionAsked):
        return {"action": "Agent asked", "question": list_records.agent_question_fields(content.question)}
    if isinstance(content, list_records.AgentQuestionAnswered):
        return {"action": "Agent answered", "question": list_records.agent_question_fields(content.question)}
    if isinstance(content, list_records.AgentQuestionWithdrawn):
        return {"action": "Agent withdrew", "question": list_records.agent_question_fields(content.question)}
    if isinstance(content, AskOpened):
        return {"action": "Ask opened", "ask": _stored_ask(content.ask)}
    if isinstance(content, AskWithdrawn):
        return {"action": "Ask withdrawn", "ask": _stored_ask(content.ask), "reason": content.reason}
    if isinstance(content, GoGiven):
        action = "Choice answered" if content.ask.kind is AskKind.CHOICE else "Go given"
        return {"action": action, "ask": _stored_ask(content.ask)}
    if isinstance(content, GoStateChanged):
        return {"action": "Go state changed", "ask": _stored_ask(content.ask)}
    if isinstance(content, GoReturned):
        return {"action": "Go returned", "ask": _stored_ask(content.ask), "reason": content.reason}
    if isinstance(content, GoNotDelivered):
        action = "Answer not delivered" if content.ask.kind is AskKind.CHOICE else "Go not delivered"
        return {"action": action, "ask": _stored_ask(content.ask), "recipient": content.recipient}
    if isinstance(content, PageFeedback):
        fields: dict[str, object] = {**request_fields(content.key())}
        if content.origin is PageNoticeOrigin.OWNER_MOVE:
            del fields["form_words"]
        fields.update(state=content.state, alerted_to=content.alerted_to)
        if isinstance(content.read_update, UnreadUpdate):
            fields["read_update"] = content.read_update.fingerprint
        if content.recipient is not LegacyFeedbackRecipient.KEEPER:
            fields["recipient"] = staff_id(content.recipient, "feedback recipient")
        if content.typed_words:
            fields["typed_words"] = True
            if content.choice_ids:
                fields["choice_ids"] = content.choice_ids
            if isinstance(content.delivered_at, datetime):
                fields["delivered_at"] = time_text(content.delivered_at)
        if content.recipient_names:
            fields["recipient_names"] = dict(content.recipient_names)
        for name, recipients in (("additional_recipient", content.additional_recipients),
                                 ("confirmed_recipients", content.confirmed_recipients),
                                 ("failed_recipients", content.failed_recipients)):
            if recipients:
                ids = [staff_id(person, name) for person in recipients]
                fields[name] = ids[0] if name == "additional_recipient" and len(ids) == 1 else ids
        if content.origin is not PageNoticeOrigin.LIST_PAGE:
            fields["origin"] = content.origin
        if content.carries_action_words:
            fields["carries_action_words"] = True
        if content.action_words_unconfirmed:
            fields["action_words_unconfirmed"] = True
        if isinstance(content.priority, PriorityWordsRequest):
            fields["priority"] = {"save": content.priority.save, "delivery_key": content.priority.delivery_key.value}
        return {"feedback": fields}
    if isinstance(content, QuestionRequestReceipt):
        return {"receipt": {**request_fields(content.request), "question_id": read_question_id(content.question_id),
                            **({"followup": True} if content.followup else {})}}
    if isinstance(content, UnparkNoChangeReceipt):
        return {"receipt": {**request_fields(content.request), "unpark_no_change": content.reason.value}}
    return {"receipt": request_fields(content)}


def _stored_report(report: ListReport) -> str:
    values: tuple[str | int, ...] = (report.kind, report.original_evidence_key or report.evidence_key, report.words)
    if isinstance(report.validation_log, ValidationLogStart):
        values += (report.validation_log.first_result_index,)
    elif report.submission_scope:
        values += (report.submission_scope,)
    return json.dumps(values, ensure_ascii=False)


def _store_later_reports(fields: dict[str, str], reports: tuple[ListReport, ...]) -> None:
    if reports:
        fields["later_reports"] = "[" + ", ".join(map(_stored_report, reports)) + "]"
        keys = [report.evidence_key if report.original_evidence_key else "" for report in reports]
        if any(keys):
            fields["later_report_review_keys"] = json.dumps(keys, ensure_ascii=False)


def _write_legacy_reply_marks(marks: frozenset[UnreadAnswerId]) -> str:
    questions = sorted(mark for mark in marks if isinstance(mark, str))
    exchanges = sorted((mark.source_key, mark.exchange_id) for mark in marks if isinstance(mark, ReturnedAnswerId))
    return json.dumps([*questions, *exchanges], ensure_ascii=False)


def _require_active_producers(producers: Iterable[staff.StaffId], record: staff.StaffSnapshot) -> None:
    for identity in dict.fromkeys(producers):
        producer = record.by_id(identity)
        if producer is None or base_kind(producer.kind) != "producer":
            raise UnavailableListProducer(f"{identity}: {_NO_CURRENT_PRODUCER_ROW}")
        if producer.awaits_legacy_removal:
            raise RetiredListProducer(f"{producer.name}: retired producer. Choose an active producer.")


def _stored_log_line(entry: ItemChange) -> str:
    if not entry.extra_keys and isinstance(entry.what, str) and entry.what.startswith(TAG_CHANGE_NOTE):
        return f"- {entry.time.isoformat(' ')} {entry.what} — {entry.source}"
    fields: dict[str, object] = _log_content(entry.what)
    if entry.verdict_action and isinstance(entry.what, ChangeVerdict):
        fields = {"action": "Does not work", "words": entry.what.words, "evidence_key": entry.what.evidence_key}
    elif entry.activity_prefix and isinstance(entry.what, PageActivity):
        activity = fields["feedback" if isinstance(entry.what, PageFeedback) else "receipt"]
        fields = {"note": entry.activity_prefix + json.dumps(activity, ensure_ascii=False)}
    if isinstance(entry, ImageAnswerChange):
        fields["image_answer"] = {"key": entry.key, "producer": entry.producer}
    if isinstance(entry, QuestionAskOrParkChange):
        seen = entry.seen_update
        fields["seen_update"] = seen.fingerprint if isinstance(seen, UnreadUpdate) else seen.value
    row = {"time": entry.time.isoformat(), "source": entry.source, **fields}
    return "- " + json.dumps(list_records.with_extra_keys(row, entry.extra_keys), ensure_ascii=False)


def _goal_status(item: ListItem) -> goal.ItemStatus:
    shown_eta = working_eta(item.eta) if item.state is ItemState.WORKING else item.eta
    eta = "none recorded" if shown_eta is EtaStatus.NOT_ASKED else eta_text(shown_eta)
    return goal.ItemStatus(item.title, _state_with_marks(item), "—" if ItemMark.PAUSED in item.marks else eta)


def _state_with_marks(item: ListItem) -> str:
    return " · ".join((item.state.value, *ordered_marks(item.marks)))


def _item_record(item: ListItem) -> record_store.RecordText:
    validate_item(item)
    _check_tag_count(item.tags)
    return _item_text(item)


def _item_text(item: ListItem) -> record_store.RecordText:
    if item.display_only:
        raise ListError("Cannot save a partial List item.")
    fields = {"id": item.id, "number": str(item.number), "title": item.title,
              "owner": item.owner, "producer": item.producer, "unit": item.unit, "state": item.state.value,
              "next_check": next_check_text(item.next_check), "eta": eta_text(item.eta),
              "eta_kind": eta_value_kind(item.eta),
              "unread_since": time_text(item.unread_since),
              "parked_until": question_path.write_later(later_value(item.parked_until)),
              "blocked_by": json.dumps([(entry.number, entry.condition) for entry in item.blocked_by], ensure_ascii=False),
              "related_to": json.dumps(item.related_to), "reviews": json.dumps(item.reviews),
              "tags": json.dumps([tag.text for tag in item.tags], ensure_ascii=False),
              "marks": json.dumps(ordered_marks(item.marks)),
              "requested_by": item.requested_by,
              "opened": time_text(item.opened), "updated": time_text(item.updated),
              "closed": time_text(item.closed), "closing_words": item.closing_words}
    if item.closed_by:
        fields["closed_by"] = item.closed_by
    if item.eta is EtaStatus.NO_ETA_YET and isinstance(retired := item.retired_eta, RetiredEta):
        fields.update(eta=retired.word, eta_kind=retired.kind)
    if item.eta_move_request is not EtaMoveRequest.ABSENT:
        fields["eta_move_request"] = item.eta_move_request
    if item.schedule is not NoSchedule.UNSET:
        fields["schedule"] = json.dumps(schedule_fields(item.schedule), ensure_ascii=False)
    if item.description:
        fields["description"] = item.description
    if isinstance(item.new_item_draft_id, list_draft.NewItemDraft):
        fields["new_item_draft_id"] = item.new_item_draft_id.stored()
    check = _scheduled_check(item)
    if isinstance(check, ScheduledCheckAt):
        fields["scheduled_check"] = check.time.isoformat()
    elif check is ScheduledCheckState.READY:
        fields["scheduled_check"] = _SCHEDULED_CHECK_READY
    elif item.schedule is not NoSchedule.UNSET:
        fields["scheduled_check"] = _SCHEDULED_CHECK_IDLE
    if item.run_deliveries:
        fields["run_deliveries"] = json.dumps([_run_delivery_fields(delivery) for delivery in item.run_deliveries],
                                             ensure_ascii=False)
    questions = _legacy_list_questions(item)
    if questions:
        fields["questions"] = json.dumps([question_record.stored(question) for question in questions], ensure_ascii=False)
    if item.question_history:
        fields["question_history"] = item.question_history
    if item.record_details:
        fields["record_details"] = new_records.encode(item.record_details)
    if item.question_registration:
        fields["question_registration"] = item.question_registration
    if item.conversation is not None:
        fields["conversation"] = list_exchange.encode_conversation(item.conversation)
    if item.filed_exchanges:
        fields["filed_exchanges"] = list_exchange.encode(item.filed_exchanges)
    if isinstance(origin := item.native_question, NativeQuestionItem):
        fields["question_kind"] = origin.kind.value
        fields["question_source_key"] = origin.source_key
    elif isinstance(kind := item.keyless_question_kind, QuestionItemKind):
        fields["question_kind"] = kind.value
    if item.legacy_read_replies:
        fields["legacy_read_replies"] = _write_legacy_reply_marks(item.legacy_read_replies)
    if item.agent_questions:
        fields["agent_questions"] = json.dumps([list_records.agent_question_fields(q) for q in item.agent_questions],
                                              ensure_ascii=False)
    if item.asks:
        fields["asks"] = json.dumps([_stored_ask(ask) for ask in item.asks], ensure_ascii=False)
    if isinstance(item.item_type, ItemType):
        fields["item_type"] = item.item_type.value
    if item.work_group:
        fields["work_group"] = item.work_group
    if item.start_delay_hours:
        fields["start_delay_hours"] = str(item.start_delay_hours)
    if item.needs_me_sentence and ItemMark.NEEDS_ME in item.marks:
        fields["needs_me_sentence"] = item.needs_me_sentence
    if isinstance(item.report, ListReport):
        fields["report"] = _stored_report(item.report)
        if item.report.original_evidence_key:
            fields["report_review_key"] = item.report.evidence_key
    if isinstance(item.part_of, int):
        fields["part_of"] = str(item.part_of)
    if isinstance(item.design, list_records.Design):
        fields["design"] = json.dumps(list_records.design_fields(item.design), ensure_ascii=False)
    if item.working_count:
        fields["working_count"] = str(item.working_count)
    if isinstance(item.not_before, datetime):
        fields["not_before"] = item.not_before.isoformat()
    _store_later_reports(fields, item.later_reports)
    if item.proofs:
        fields["proofs"] = json.dumps([list_records.with_extra_keys(
            {"id": proof.id, "time": proof.time.isoformat(), "source": proof.source, "words": proof.words,
             "link": proof.link}, proof.extra_keys) for proof in item.proofs], ensure_ascii=False)
    for key, value in item.unknown_fields:
        if key in list_records.KNOWN_HEADERS or key in fields or ": " in key or record_store.has_line_break(key):
            raise ListError(f"invalid extra List header: {key}")
        fields[key] = value
    body = "## Next step\n\n" + item.next_step
    log = "\n".join(_stored_log_line(entry) for entry in item.log)
    for key, text, heading, following in (("next_step", item.next_step, "Latest status", item.latest_status),
                                          ("latest_status", item.latest_status, "Evidence", item.evidence),
                                          ("evidence", item.evidence, "Done when", item.done_when)):
        fields[key + "_length"] = str(len(text))
        body += record_store.section(heading) + following
    fields["done_when_length"] = str(len(item.done_when))
    if item.unknown_sections:
        fields["sections"] = json.dumps([(name, len(text)) for name, text in item.unknown_sections], ensure_ascii=False)
        for heading, text in item.unknown_sections:
            validate_one_line(heading, "section heading")
            body += record_store.section(heading) + text
    body += record_store.section("Log") + log
    return record_store.RecordText(fields, body)


@dataclass(frozen=True)
class _PublishedListWrite:
    store: record_store.NumberedRecords
    path: Path
    original: bytes | None
    saved: bytes | None
    added_reviews: tuple[str, ...]


_publication_writes: ContextVar[list[_PublishedListWrite] | None] = ContextVar(
    "change review List writes", default=None)
_PUBLICATION_ROLLBACK_SOURCE = "change review rollback"


def _list_record_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if record_store.saved_path_exists(path) else None


@contextmanager
def rollback_published_changes() -> Generator[None]:
    """Restore List records written by a failed Review publication."""
    parent = _publication_writes.get()
    writes: list[_PublishedListWrite] = []
    token = _publication_writes.set(writes)
    try:
        yield
    except BaseException as error:
        failures: list[str] = []
        _publication_writes.reset(token)
        token = _publication_writes.set(None)
        for write in reversed(writes):
            path = write.path
            try:
                registration = (write.store.parse_text(path.stem, write.saved.decode()).fields.get("question_registration", "")
                                if write.saved is not None else "")
                with _question_lock(path.stem, registration), write.store.locked():
                    current = _list_record_bytes(path)
                    if current == write.original:
                        continue
                    if current != write.saved:
                        if current is None:
                            continue
                    elif write.original is None:
                        try:
                            path.unlink()
                            sync_folder(path.parent)
                        finally:
                            record_store.count_item_write()
                        continue
                    else:
                        try:
                            write_bytes_atomic(path, write.original)
                        finally:
                            record_store.count_item_write()
                        _publish_list_projection(write.store, path)
                        continue
                _ = unlink(write.store.owner, path.stem, write.added_reviews, source=_PUBLICATION_ROLLBACK_SOURCE)
            except (OSError, ValueError) as failure:
                failures.append(str(failure))
        if failures:
            raise ListError(f"{error}. Could not restore the List items. " + " ".join(failures)) from error
        raise
    else:
        if parent is not None:
            parent.extend(writes)
    finally:
        _publication_writes.reset(token)


def _save(store: record_store.NumberedRecords, item: ListItem, *, previous_producer: staff.StaffId | None = None) -> None:
    save_item(store, item, previous_producer=previous_producer)


def save_item(store: record_store.NumberedRecords, item: ListItem, *, previous_producer: staff.StaffId | None = None) -> None:
    """Save the item while the caller holds the store lock."""
    if item.agent_questions and item.log:
        if item.state is ItemState.CLOSED:
            _check_found_claims(store.owner, item)
        item = list_questions.settle(item, item.log[-1].time, item.log[-1].source)
    if isinstance(store, list_records.UnallocatedQuestions):
        text = _item_record(item)
        with _question_lock(item.id, item.question_registration, wait=False):
            store.write(item.id, text.fields, text.body)
        return
    before = _folder_stamp(store.folder())
    _publish_item(store, item, _item_record(item), previous_producer=previous_producer)
    _record_handoffs(store.owner, item, before)


def _publish_item(store: record_store.NumberedRecords, item: ListItem, text: record_store.RecordText, *,
                  previous_producer: staff.StaffId | None = None, first_registration: bool = False) -> None:
    if any(followers.pending_notices(item)) and _new_model(store.owner):
        text.fields["scheduled_check"] = _SCHEDULED_CHECK_READY
    store.record_list_publication()
    with goal.list_item_change(store.owner, item.id, item.producer, _goal_status(item), previous_producer,
                               same_item=_same_list_item):
        writes = _publication_writes.get()
        if writes is None:
            _write_projected_list_item(store, item.id, text.fields, text.body, first_registration=first_registration)
        else:
            path = store.path(item.id)
            original = _list_record_bytes(path)
            original_fields = store.parse_text(item.id, original.decode()).fields if original is not None else {}
            original_reviews = read_review_keys(cast(object, json.loads(original_fields.get("reviews", "[]"))))
            added_reviews = tuple(key for key in item.reviews if key not in original_reviews)
            try:
                _write_projected_list_item(store, item.id, text.fields, text.body, first_registration=first_registration)
            finally:
                if added_reviews:
                    writes.append(_PublishedListWrite(store, path, original, _list_record_bytes(path), added_reviews))


def save_change_text(store: record_store.NumberedRecords, item: ListItem, text: record_store.RecordText) -> None:
    """Publish the change while the caller holds the store lock."""
    _publish_item(store, item, text)


_load = list_records.load_from_store


def records(keeper: staff.StaffId, *, include_closed: bool = False,
            sources: list[Path] | None = None,
            on_read_error: Callable[[Path, Exception], None] | None = None,
            only_items: frozenset[str] | AllItems = AllItems.INCLUDED,
            tolerate_read_errors: bool = False, zone: ZoneInfo | None = None) -> list[ListItem]:
    """Read the selected List rows. Use the tolerant mode for display."""
    if only_items is not AllItems.INCLUDED and not only_items:
        return []
    store = item_store(keeper)
    zone = zone if zone is not None else kept_zone()

    items: list[ListItem] = []
    for path in issues.source_paths(store.folder(), "L*.md", sources=sources if sources is not None else []):
        if sources is not None:
            sources.append(path)
        identity = path.stem
        if not store.valid_id(identity) or (only_items is not AllItems.INCLUDED and identity not in only_items):
            continue
        try:
            item = _load(store, identity, zone, retain=False)
        except (OSError, ListError, RecursionError) as error:
            if not tolerate_read_errors:
                if isinstance(error, RecursionError):
                    raise store.invalid(identity, error) from error
                raise
            _report_display_read_error(path, error, sources, on_read_error)
            continue
        if tolerate_read_errors and isinstance(item.keyless_question_kind, QuestionItemKind):
            print(f"List question conversion for {keeper}/{item.id}: no saved source key.", file=sys.stderr)
        if include_closed or item.state is not ItemState.CLOSED:
            items.append(item)
    return sorted(items, key=lambda item: item.number)


def read_records_for_write(keeper: staff.StaffId) -> list[ListItem]:
    """Read all List rows for a keeper before a batch write."""
    return records(keeper, include_closed=True)


def _report_display_read_error(path: Path, error: Exception, sources: list[Path] | None,
                               on_read_error: Callable[[Path, Exception], None] | None) -> None:
    if isinstance(sources, record_store.RecordReadFailures):
        sources.unavailable.add(path)
    if on_read_error is not None:
        on_read_error(path, error)
    else:
        detail = " ".join(str(error).splitlines())
        print(f"List item {path}: {detail}", file=sys.stderr)


@dataclass(frozen=True)
class ListReviewRow(ScannedListRow):
    """Keep a List row and the Question link saved when it was added."""

    original_question: str


def display_list_records(*, include_closed: bool, sources: list[Path] | None = None,
                         aliases: dict[Path, list[staff.StaffId]] | None = None,
                         on_read_error: Callable[[Path, Exception], None] | None = None,
                         on_folder_read: Callable[[Path], None] | None = None,
                         zone: ZoneInfo | None = None,
                         only_items: frozenset[str] | AllItems = AllItems.INCLUDED) -> list[ScannedListRow]:
    """Read each available List folder once for display."""
    if only_items is not AllItems.INCLUDED and not only_items:
        return []

    def read_rows(keeper: staff.StaffId) -> list[ScannedListRow]:
        return [ScannedListRow(keeper, item) for item in records(
            keeper, include_closed=include_closed, sources=sources, on_read_error=on_read_error,
            only_items=only_items, tolerate_read_errors=True, zone=zone)]

    return _display_list_folders(read_rows, sources=sources, aliases=aliases, on_read_error=on_read_error,
                                 on_folder_read=on_folder_read)


def _display_list_folders[T](read: Callable[[staff.StaffId], list[T]], *, sources: list[Path] | None = None,
                             aliases: dict[Path, list[staff.StaffId]] | None = None,
                             on_read_error: Callable[[Path, Exception], None] | None = None,
                             on_folder_read: Callable[[Path], None] | None = None, silent: bool = False) -> list[T]:
    found: list[T] = []
    seen: set[Path] = set()
    root = record_store.list_root()
    if sources is not None:
        sources.append(root)
    try:
        owners = sorted(root.iterdir())
    except FileNotFoundError:
        return found
    except OSError as error:
        if not silent:
            print(f"List folders {root}: {error}", file=sys.stderr)
        if on_read_error is not None:
            on_read_error(root, error)
        if isinstance(sources, record_store.RecordReadFailures):
            sources.unavailable.add(root)
        return found
    if on_folder_read is not None:
        on_folder_read(root)
    for owner in owners:
        keeper = staff.StaffId(owner.name)
        path = folder(keeper)
        try:
            # Do not watch the statusline cache directory for an absent List folder.
            if owner.name == "counts" and not path.exists():
                continue
            if sources is not None:
                sources.append(path)
            if owner.is_symlink() or not owner.is_dir():
                continue
            physical = list_folder_identity(keeper)
            if aliases is not None:
                aliases.setdefault(physical, []).append(keeper)
            if physical in seen:
                continue
            items = read(keeper)
            folder_read = on_folder_read is not None and path.is_dir()
        except (OSError, ValueError) as error:
            if not silent:
                print(f"List folder {path}: {error}", file=sys.stderr)
            if on_read_error is not None:
                on_read_error(path, error)
            if isinstance(sources, record_store.RecordReadFailures):
                sources.unavailable.add(path)
            continue
        seen.add(physical)
        found.extend(items)
        if folder_read and on_folder_read is not None:
            on_folder_read(path)
    return found


class ClosedRowDisplay(TypedDict):
    """Keep the fields visible in a Closed row and the inputs to its version."""

    revision: str
    opened: str
    unread_at: str
    report: str
    report_since: str
    question_kind: str
    question_update: str
    question_read_updates: list[str]
    review_keys: tuple[str, ...]
    feedback: tuple[str, str, str]
    choice_failures: NotRequired[tuple[staff.StaffId, ...]]
    choice_names: NotRequired[dict[staff.StaffId, str]]
    prose_numbers: list[int]
    prose_tags: list[str]
    picture_urls: tuple[str, ...]


class StudioRowFacts(TypedDict):
    """Keep results of log reads that the Studio row uses."""

    revision: str
    unread_at: str
    unread_delivery: bool
    asked_after_park: bool
    followup: bool
    answer_seen: bool
    state_entered: str
    follow_scheduled: bool
    repair_step: bool
    feedback: tuple[str, str, str]
    choice_failures: NotRequired[tuple[staff.StaffId, ...]]
    choice_names: NotRequired[dict[staff.StaffId, str]]
    answer_deliveries: tuple[str, ...]
    review_version: str
    question_review_key: str
    prose_numbers: list[int]
    prose_tags: list[str]
    # Only a row from an older index version has this mark, and only until the repair makes it again.
    waits_for_repair: NotRequired[bool]
    picture_urls: tuple[str, ...]
    question_updates: tuple[tuple[str, str], ...]
    question_read_updates: list[str]
    replies: list[tuple[str, str, str, str]]
    search_words: NotRequired[tuple[str, str]]
    feedback_recovery: NotRequired[bool]
    closed_import: NotRequired[bool]


@dataclass(frozen=True)
class StudioRow:
    """Give row display fields and results derived from the full record."""

    display: ListItem
    facts: StudioRowFacts


class NoClosedRow(Enum):
    OPEN = "this item is not Closed"


@dataclass(frozen=True)
class ListProjection:
    """Keep the fields and row data from one validated List revision."""

    summary: ListSummary
    related: tuple[int, ...]
    sources: tuple[tuple[int, NewItemSource], ...]
    tags: tuple[str, ...]
    closed: ClosedRowDisplay | NoClosedRow
    studio: StudioRow

    @property
    def number(self) -> int:
        return self.summary.number

    @property
    def befores(self) -> tuple[int, ...]:
        return after_numbers(self.summary)


class UnindexedListRevision(Enum):
    MISSING = "this List revision has no projection"


class InvalidListRevision(Enum):
    REJECTED = "the full List reader rejected this revision"


ListLinkVersion = tuple[record_store.FileStamp, record_store.FileStamp, record_store.FileStamp, str]


def _projection_folder(folder: Path) -> Path:
    folder = record_store.live_list_folder(folder)
    return folder.with_name(f".{folder.name}-projection")


def list_link_version(folder: Path) -> ListLinkVersion:
    """Atomic item and projection replacements change their respective directory stamps."""
    return (record_store.file_stamp(folder), record_store.file_stamp(_projection_folder(folder)),
            _projection_allowance_stamp(), user_zone().key)


@record_store.shared_record_folders()
def list_index_version() -> tuple[ListLinkVersion, ...]:
    """Stamp the List root, each List folder and each index folder."""
    allowance, zone = _projection_allowance_stamp(), user_zone().key

    def stamps(keeper: staff.StaffId) -> list[ListLinkVersion]:
        path = list_folder_identity(keeper)
        return [(record_store.file_stamp(path), record_store.file_stamp(_projection_folder(path)), allowance, zone)]

    root = record_store.file_stamp(record_store.list_root())
    return (root, record_store.MISSING_STAMP, allowance, zone), *_display_list_folders(stamps)


@dataclass(frozen=True)
class ListProjectionScan:
    rows: tuple[ListProjection, ...]
    unindexed: bool
    unreadable: bool
    link_versions: tuple[tuple[Path, ListLinkVersion], ...] = ()


# The new item, the item with the question, the question, its answerer, whether the answerer has no staff ID, and the time.
_StoredSource = tuple[int, int, str, str, bool, str]


class _SavedListProjection(TypedDict):
    version: int
    stamp: record_store.FileStamp
    fields: dict[str, str]
    work: plan_state.SavedWorkFacts
    allowance_stamp: record_store.FileStamp
    zone: str
    has_unread_reply: bool
    news_time: str
    sources: list[_StoredSource]
    closed: ClosedRowDisplay | None
    studio_fields: dict[str, str]
    studio_next_step: str
    studio_facts: StudioRowFacts


_LIST_PROJECTION_VERSION = 20
# Older rows can show ended questions or the wrong time for a Closed answer.
_SHOWN_PROJECTION_VERSION = 20
_UNAFFECTED_PROJECTION_VERSION = 14
_TEAM_TURN = "nate_waits_for_team"
_ASKED_AGENT = "asked_agent"
_CHANGE_QUESTIONS = "waiting_change_question_ids"
_TELL_WAITS = "tell_waits"
_projection_rejections: dict[Path, tuple[record_store.FileStamp, record_store.FileStamp, str]] = {}


@dataclass(frozen=True)
class PendingListRevision:
    path: Path
    stamp: record_store.FileStamp
    allowance_stamp: record_store.FileStamp
    zone: str

    def rejected(self) -> bool:
        return _projection_rejections.get(self.path) == (self.stamp, self.allowance_stamp, self.zone)


class ListProjectionSources(dict[Path, record_store.FileStamp]):
    """Track file stamps and the revisions that still need validation."""

    def __init__(self) -> None:
        super().__init__()
        self.pending: list[PendingListRevision] = []


def _projection_path(folder: Path, identity: str) -> Path:
    return _projection_folder(folder) / f"{identity}.json.z"


def _read_list_projection(store: record_store.NumberedRecords, path: Path, allowance_stamp: record_store.FileStamp,
                          zone: str, limit: int, source_stamps: dict[Path, record_store.FileStamp] | None, *,
                          repair: bool = False
                          ) -> tuple[ListProjection | InvalidListRevision | UnindexedListRevision, bool]:
    """Return only current rows. Pending means the disk index still needs repair."""
    stamp = record_store.file_stamp(path)
    if source_stamps is not None:
        _ = source_stamps.setdefault(path, stamp)
    if stamp == record_store.MISSING_STAMP or not stat.S_ISREG(stamp[0]):
        return InvalidListRevision.REJECTED, False
    if _projection_rejections.get(path) == (stamp, allowance_stamp, zone):
        return InvalidListRevision.REJECTED, False
    entry = _projection_path(path.parent, path.stem)
    try:
        saved = None
        index_stamp = record_store.MISSING_STAMP
        if path in _decoded_projections:
            # Studio tracks the index even when the cache supplies the row.
            sys.audit("open", str(entry), "rb", os.O_RDONLY)
            index_stamp = record_store.file_stamp(entry)
            saved = _kept_projection(store, path, index_stamp, limit)
        if (saved is None or saved.stamp != stamp or saved.zone != zone
                or saved.allowance_stamp not in (record_store.MISSING_STAMP, allowance_stamp)
                or repair and saved.publication is ProjectionPublication.OLDER):
            with entry.open("rb") as stream:
                index_stamp = record_store.stat_stamp(os.fstat(stream.fileno()))
                data = cast(_SavedListProjection, json.loads(zlib.decompress(stream.read())))
            if data["version"] not in (6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, _LIST_PROJECTION_VERSION) or data["zone"] != zone:
                return UnindexedListRevision.MISSING, True
            publication: ProjectionPublication | _SavedListProjection = ProjectionPublication.CURRENT
            pending = False
            allowed = tuple(data["allowance_stamp"]) in (record_store.MISSING_STAMP, allowance_stamp)
            older = data["version"] != _LIST_PROJECTION_VERSION
            turn_known = _TEAM_TURN in data["studio_fields"] or not _question_of_nate_waits(data["studio_fields"])
            # A saved unread mark must agree with the Studio unread time.
            unread = data["fields"]["unread_since"]
            unread_agrees = not unread or unread == data["studio_facts"]["unread_at"]
            unchanged = allowed and turn_known and tuple(data["stamp"]) == stamp
            affected = (bool(data["studio_fields"].get("questions"))
                        or data["fields"].get("state") == ItemState.CLOSED and data["has_unread_reply"])
            minimum = _SHOWN_PROJECTION_VERSION if affected else _UNAFFECTED_PROJECTION_VERSION
            can_show_older = older and not repair and data["version"] >= minimum
            if not unchanged or older and not (unread_agrees and can_show_older):
                content = path.read_bytes()
                if record_store.file_stamp(path) != stamp:
                    return UnindexedListRevision.MISSING, True
                revision = hashlib.sha256(content).hexdigest()
                # A copy can have a new stamp and the same contents.
                same = allowed and turn_known and unread_agrees and revision == data["studio_facts"]["revision"]
                if same and not older:
                    data["stamp"] = stamp
                    publication = data
                elif not (same and can_show_older):
                    data = _build_list_projection(store, path, stamp, allowance_stamp, zone, content, revision)
                    pending = not isinstance(record_store.list_view().backup, Path)
                    publication = data
            if can_show_older and publication is ProjectionPublication.CURRENT:
                publication = ProjectionPublication.OLDER
                data["studio_facts"]["waits_for_repair"] = True
            required = (record_store.MISSING_STAMP if tuple(data["allowance_stamp"]) == record_store.MISSING_STAMP
                        else allowance_stamp)
            saved = ValidatedListProjection(_load_list_projection(store, data), stamp, required, zone, publication, pending)
            _cache_projection(path, index_stamp, saved, limit)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, zlib.error):
        return UnindexedListRevision.MISSING, True
    if repair and isinstance(saved.publication, dict) and not isinstance(record_store.list_view().backup, Path):
        written = _write_list_projection(path, saved.publication, index_stamp)
        if written == record_store.MISSING_STAMP:
            return saved.row, True
        saved = replace(saved, publication=ProjectionPublication.CURRENT, pending=False)
        _cache_projection(path, written, saved, limit)
    return saved.row, saved.pending


class ProjectionPublication(Enum):
    CURRENT = "the disk entry matches the record stamp"
    OLDER = "the disk entry has an older version, and the next repair makes it again"


@dataclass(frozen=True)
class ValidatedListProjection:
    row: ListProjection
    stamp: record_store.FileStamp
    allowance_stamp: record_store.FileStamp
    zone: str
    publication: ProjectionPublication | _SavedListProjection
    pending: bool


_list_cache_lock = threading.Lock()
_decoded_projections: dict[Path, tuple[record_store.FileStamp, ValidatedListProjection]] = {}


def _projection_cache_limit() -> int:
    return conf.read_or_repository("the_list").value("projection_cache_rows", conf.positive_whole)


def _trim_projections(limit: int) -> None:
    while len(_decoded_projections) > limit:
        del _decoded_projections[next(iter(_decoded_projections))]


def _kept_projection(store: record_store.NumberedRecords, path: Path, index_stamp: record_store.FileStamp,
                     limit: int) -> ValidatedListProjection | None:
    """Give the decoded row while its index file is unchanged."""
    kept = _decoded_projections.get(path)
    if kept is None or kept[0] != index_stamp or kept[1].row.summary.keeper != store.owner:
        return None
    if len(_decoded_projections) > limit:
        with _list_cache_lock:
            _trim_projections(limit)
    return kept[1]


def _stored_sources(sources: Iterable[tuple[int, NewItemSource]]) -> list[_StoredSource]:
    return [(target, source.number, source.question,
             source.answerer.name if isinstance(source.answerer, list_exchange.RecordedAnswerer) else source.answerer,
             isinstance(source.answerer, list_exchange.RecordedAnswerer),
             source.answered.isoformat() if isinstance(source.answered, datetime) else "")
            for target, source in sources]


def _saved_sources(stored: Iterable[_StoredSource]) -> tuple[tuple[int, NewItemSource], ...]:
    return tuple((target, NewItemSource(
        number, question,
        list_exchange.RecordedAnswerer(answerer) if recorded else staff.StaffId(answerer),
        datetime.fromisoformat(answered) if answered else list_exchange.TimeNotRecorded.ABSENT))
        for target, number, question, answerer, recorded, answered in stored)


def _load_list_projection(store: record_store.NumberedRecords, data: _SavedListProjection) -> ListProjection:
    keeper = store.owner
    fields = data["fields"]
    work = data["work"]
    owner = fields["owner"]
    projected = _studio_display_item(store, data)
    tags = read_tags(cast(object, json.loads(fields["tags"])))
    summary = ListSummary(
        keeper, int(fields["number"]), fields["title"],
        UnassignedOwner(owner) if owner in UnassignedOwner else staff_id(owner, "owner"),
        staff_id(fields["producer"], "producer"), ItemState(fields["state"]),
        next_check_value(fields["next_check"]), read_eta(fields["eta"], fields["eta_kind"]),
        time_value(fields["unread_since"]), parking_value(fields["parked_until"]),
        read_marks(cast(object, json.loads(fields["marks"]))),
        read_review_keys(cast(object, json.loads(fields["reviews"]))),
        read_item_type(fields["kind"]) if fields["kind"] else NoItemType.ABSENT,
        fields["work_group"], data["has_unread_reply"], time_value(data["news_time"]),
        read_dependencies(cast(object, json.loads(fields["blocked_by"]))), int(fields["start_delay_hours"]),
        list_records.WorkStep(work["step"]) if work["step"] is not None else list_records.NoStep.ABSENT,
        work["part_of"] if work["part_of"] is not None else list_records.NoPlan.ABSENT,
        work["delivered_in_plan"], work["plan_approved"], projected.design, time_value(work["not_before"]),
        work["is_question"], tags)
    sources = _saved_sources(data["sources"])
    related = read_related_items(cast(object, json.loads(fields["related_to"])))
    closed = data["closed"]
    return ListProjection(summary, related, sources, tuple(tag.text for tag in tags),
                          closed if closed is not None else NoClosedRow.OPEN, StudioRow(projected, data["studio_facts"]))


def _cache_projection(path: Path, index_stamp: record_store.FileStamp,
                      saved: ValidatedListProjection, limit: int) -> None:
    with _list_cache_lock:
        _ = _decoded_projections.pop(path, None)
        _decoded_projections[path] = index_stamp, saved
        _trim_projections(limit)


def _question_of_nate_waits(fields: Mapping[str, str]) -> bool:
    """Tell if a published row has a question that a producer or a unit must answer."""
    return "questions" in fields or fields.get("conversation_turn", "") not in ("", *list_exchange.ConversationTurn)


def _studio_display_item(store: record_store.NumberedRecords, data: _SavedListProjection) -> ListItem:
    fields = {**data["fields"], **data["studio_fields"]}
    fields.update(next_step_length=str(len(data["studio_next_step"])), latest_status_length="0",
                  evidence_length="0", done_when_length="0")
    body = (NEXT_STEP_SECTION + data["studio_next_step"] + record_store.section("Latest status")
            + record_store.section("Evidence") + record_store.section("Done when") + record_store.section("Log"))
    exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
    origin = read_native_question(fields, exchanges) if "question_source_key" in fields else NoQuestionItem.ORDINARY
    item = decode_item(store, fields, body, exchanges, origin,
                        keyless_kind=QuestionItemKind(fields["question_kind"])
                        if "question_kind" in fields and "question_source_key" not in fields else NoQuestionItem.ORDINARY)
    # The full log determined the state and marks before publication.
    direction = fields.get("conversation_origin", "")
    turn = fields.get("conversation_turn", "")
    conversation = (list_exchange.Conversation(list_exchange.ConversationOrigin(direction), "",
                    list_exchange.ConversationTurn(turn) if turn in list_exchange.ConversationTurn else staff.StaffId(turn), ())
                    if direction and turn else None)
    return replace(item, state=ItemState(fields["state"]), conversation=conversation, display_only=True, unknown_fields=(),
                   waiting_question_ids=tuple(cast(list[str], json.loads(fields.get("waiting_question_ids", "[]")))),
                   waiting_change_question_ids=tuple(cast(list[str], json.loads(fields.get(_CHANGE_QUESTIONS, "[]")))),
                   asked_agent=staff.StaffId(fields[_ASKED_AGENT]) if _ASKED_AGENT in fields else None,
                   marks=read_marks(cast(object, json.loads(fields["marks"]))),
                   published_team_turn=cast(bool, json.loads(fields[_TEAM_TURN])) if _TEAM_TURN in fields else None,
                   published_tell_waits=_TELL_WAITS in fields)



def _projection_news(item: ListItem, replies: Mapping[UnreadAnswerId, datetime]) -> Timestamp:
    if isinstance(item.native_question, NativeQuestionItem) and replies:
        return item.unread_since if isinstance(item.unread_since, datetime) else max(replies.values())
    if (item.state not in (ItemState.CLOSED, ItemState.SCHEDULED) and isinstance(item.unread_since, datetime)
            and (item.parked_until is not ParkUntilDelivered.DELIVERED or replies or question_read_kept_updates(item))):
        return item.unread_since
    return NoTimestamp.UNSET


def list_summary(keeper: staff.StaffId, item: ListItem) -> ListSummary:
    """Give the same summary for a full record as for its saved row."""
    replies = unread_reply_times(item)
    work = plan_state.saved_work_facts(item)
    return ListSummary(
        keeper, item.number, item.title, item.owner, item.producer, item.state, item.next_check, item.eta,
        item.unread_since, item.parked_until, item.marks, item.reviews, item_type(item), item.work_group,
        bool(replies), _projection_news(item, replies), item.blocked_by, item.start_delay_hours,
        list_records.shown_step(item), item.part_of, work["delivered_in_plan"], work["plan_approved"],
        item.design, item.not_before, work["is_question"], item.tags)


def _projection_allowance_stamp() -> record_store.FileStamp:
    return record_store.file_stamp(conf.path("the_list"))


def _project_list_revision(store: record_store.NumberedRecords, path: Path,
                           allowance_stamp: record_store.FileStamp, zone: str) -> None:
    stamp = record_store.file_stamp(path)
    if not stat.S_ISREG(stamp[0]):
        return
    index_stamp = record_store.file_stamp(_projection_path(path.parent, path.stem))
    content = path.read_bytes()
    if record_store.file_stamp(path) != stamp:
        return
    try:
        data = _build_list_projection(store, path, stamp, allowance_stamp, zone, content,
                                      hashlib.sha256(content).hexdigest())
    except (ValueError, RecursionError) as error:
        _projection_rejections[path] = (stamp, allowance_stamp, zone)
        print(f"List projection {path}: {error}", file=sys.stderr)
        return
    _ = _write_list_projection(path, data, index_stamp)


def _build_list_projection(store: record_store.NumberedRecords, path: Path, stamp: record_store.FileStamp,
                           allowance_stamp: record_store.FileStamp, zone: str, content: bytes,
                           revision: str) -> _SavedListProjection:
    allowance = AllowanceRead()
    fields, body = store.parse_text(path.stem, content.decode())
    item = read_item(store, path.stem, fields, body, allowance=allowance)
    item = settled_item(item)
    replies = unread_reply_times(item)
    kind = item_type(item)
    projection = {
        "number": str(item.number), "title": item.title, "owner": item.owner, "producer": item.producer,
        "state": item.state.value, "next_check": next_check_text(item.next_check), "eta": eta_text(item.eta),
        "eta_kind": eta_value_kind(item.eta), "unread_since": time_text(item.unread_since),
        "parked_until": question_path.write_later(later_value(item.parked_until)),
        "marks": json.dumps(ordered_marks(item.marks)), "reviews": json.dumps(item.reviews),
        "kind": kind.value if isinstance(kind, ItemType) else "", "work_group": item.work_group,
        "blocked_by": json.dumps([(link.number, link.condition) for link in item.blocked_by], ensure_ascii=False),
        "related_to": json.dumps(item.related_to), "start_delay_hours": str(item.start_delay_hours),
        "tags": json.dumps([tag.text for tag in item.tags], ensure_ascii=False),
    }
    project_studio = cast(Callable[[staff.StaffId, ListItem, str], tuple[StudioRowFacts, ClosedRowDisplay | None]],
                         import_module("scripts.review_links.list_page").project_studio_row)
    facts, closed = project_studio(store.owner, item, revision)
    studio_fields = _studio_display_fields(item)
    data: _SavedListProjection = {
        "version": _LIST_PROJECTION_VERSION,
        "stamp": stamp,
        "allowance_stamp": allowance_stamp if allowance.read else record_store.MISSING_STAMP,
        "zone": zone,
        "fields": projection,
        "work": plan_state.saved_work_facts(item),
        "has_unread_reply": bool(replies),
        "news_time": time_text(_projection_news(item, replies)),
        "sources": _stored_sources(new_item_sources(store.owner, item)),
        "closed": closed,
        "studio_fields": studio_fields,
        "studio_next_step": item.next_step if item.state is not ItemState.CLOSED or bool(replies) else "",
        "studio_facts": facts,
    }
    return data


def _write_list_projection(path: Path, data: _SavedListProjection,
                           index_stamp: record_store.FileStamp) -> record_store.FileStamp:
    entry = _projection_path(path.parent, path.stem)
    entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    compressed = zlib.compress(content, level=1)
    with exclusive(entry.parent / ".write.lock"):
        if (record_store.file_stamp(path) != data["stamp"] or record_store.file_stamp(entry) != index_stamp
                or (tuple(data["allowance_stamp"]) != record_store.MISSING_STAMP
                    and _projection_allowance_stamp() != tuple(data["allowance_stamp"]))
                or user_zone().key != data["zone"]):
            return record_store.MISSING_STAMP
        write_rebuildable_locked_atomic(entry, compressed, mode=0o600)
        _ = _projection_rejections.pop(path, None)
        return record_store.file_stamp(entry)


def _studio_display_fields(item: ListItem) -> dict[str, str]:
    """Encode the fields needed to display a row and check its delivery."""
    fields = {
        "unit": "", "requested_by": item.requested_by, "opened": time_text(item.opened), "updated": time_text(item.updated),
        "closed": time_text(item.closed), "closing_words": "", "needs_me_sentence": item.needs_me_sentence,
    }
    # Studio needs only the keys of the old investigations and the published changes. The detail reads the rest from the item.
    if item.record_details and (keys := (*investigation.moved_keys(item), *list_records.held_change_keys(item))):
        fields["record_details"] = json.dumps({key: {} for key in keys})
    if isinstance(item.design, list_records.Design):
        fields["design"] = json.dumps(list_records.design_fields(item.design), ensure_ascii=False)
    if item.schedule is not NoSchedule.UNSET:
        fields["schedule"] = json.dumps(schedule_fields(item.schedule), ensure_ascii=False)
    if unanswered := [question_record.stored(question) for question in active_questions(item) if question.answer is None]:
        fields["questions"] = json.dumps(unanswered, ensure_ascii=False)
    if item.filed_exchanges:
        exchanges = tuple(replace(exchange, question="-", answer=replace(exchange.answer, text="-")
                                  if isinstance(exchange.answer, list_exchange.ExchangeAnswer) else exchange.answer)
                          for exchange in item.filed_exchanges)
        fields["filed_exchanges"] = list_exchange.encode(exchanges)
    if isinstance(origin := item.native_question, NativeQuestionItem):
        fields.update(question_kind=origin.kind.value, question_source_key=origin.source_key)
    elif isinstance(kind := item.keyless_question_kind, QuestionItemKind):
        fields["question_kind"] = kind.value
    if item.agent_questions:
        fields["agent_questions"] = json.dumps([list_records.agent_question_fields(q) for q in item.agent_questions],
                                              ensure_ascii=False)
    if asks := open_asks(item):
        # The Studio Go box shows the text of a Go request; the row needs no text of the other asks.
        fields["asks"] = json.dumps([_stored_ask(ask if ask.kind is AskKind.GO else replace(ask, what="-", why="-"))
                                     for ask in asks], ensure_ascii=False)
    if isinstance(item.item_type, ItemType):
        fields["item_type"] = item.item_type.value
    if isinstance(report := item.report, ListReport):
        fields["report"] = _stored_report(replace(report, words="-"))
        if report.original_evidence_key:
            fields["report_review_key"] = report.evidence_key
    _store_later_reports(fields, tuple(replace(entry, words="-") for entry in item.later_reports))
    if item.conversation is not None:
        fields["conversation_origin"] = item.conversation.origin
        fields["conversation_turn"] = item.conversation.turn
    if waiting := waiting_new_item_ids(item):
        fields["waiting_question_ids"] = json.dumps(waiting)
    if on_changes := waiting_change_question_ids(item):
        fields[_CHANGE_QUESTIONS] = json.dumps(on_changes)
    if native := waiting_native_questions(item):
        fields[_ASKED_AGENT] = native[-1].asked
    if (team_turn := nate_waits_for_team(item)) or _question_of_nate_waits(fields):
        fields[_TEAM_TURN] = json.dumps(team_turn)
    if tell_waits(item):
        fields[_TELL_WAITS] = json.dumps(True)
    return fields


def _publish_list_projection(store: record_store.NumberedRecords, path: Path) -> None:
    try:
        zone = kept_zone()
        if zone is None:
            return
        path = record_store.folder_identity(path.parent) / path.name
        _project_list_revision(store, path, _projection_allowance_stamp(), zone.key)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        print(f"List projection {path}: {error}", file=sys.stderr)


def publish_list_replacements(paths: Iterable[Path]) -> None:
    """Update projections after an atomic Review write replaces List files."""
    for path in paths:
        if path.parent.name != "list" or path.suffix != ".md":
            continue
        record_store.count_item_write()
        store = item_store(staff.StaffId(path.parent.parent.name))
        if store.valid_id(path.stem) and path.is_file():
            _publish_list_projection(store, path)


def _write_projected_list_item(store: record_store.NumberedRecords, identity: str,
                               fields: Mapping[str, str], body: str, *, first_registration: bool = False) -> None:
    # A batch edit already holds the List lock. Check the saved owner again before publication.
    registration = fields.get("question_registration", "")
    metadata = update_registration.read_question_metadata(identity, registration) if registration else None
    with _question_owner_lock(identity, metadata.owner, wait=False) if metadata else nullcontext():
        if metadata and not first_registration and record_store.saved_path_exists(store.path(identity)):
            current = store.field(identity, "question_registration")
            if not current or update_registration.read_question_metadata(identity, current).owner != metadata.owner:
                raise ListError(f"{identity}: the question owner changed.")
        try:
            store.write(identity, fields, body)
        finally:
            _publish_list_projection(store, store.path(identity))


def _closed_import_index(folder: Path) -> Path:
    folder = record_store.live_list_folder(folder)
    return folder.with_name(f".{folder.name}-closed-imports.json")


def index_closed_imports(keeper: staff.StaffId, identities: Iterable[str]) -> None:
    """Record the verified Closed batch under the List lock. Each edit invalidates its own stamp."""
    store = item_store(keeper)
    index = _closed_import_index(record_store.folder_identity(store.folder()))
    stamps: dict[str, record_store.FileStamp] = {}
    for identity in identities:
        path = store.path(identity)
        stamp = record_store.file_stamp(path)
        item = list_records.load(keeper, identity)
        if (item.state is not ItemState.CLOSED or item.unread_at is not NoTimestamp.UNSET
                or item.marks or item.log[0].source != CLOSED_IMPORT_SOURCE or record_store.file_stamp(path) != stamp):
            raise ListError(f"{identity}: expected an unchanged Closed import")
        stamps[path.name] = stamp
    content = json.dumps(stamps, separators=(",", ":"))
    if not index.exists() or index.read_text() != content:
        write_locked_atomic(index, content, mode=0o600)


CLOSED_IMPORT_SOURCE = "List 2304 archive"


@lru_cache(maxsize=8)
def _import_stamps(index: Path, _revision: record_store.FileStamp) -> dict[str, record_store.FileStamp]:
    if _revision == record_store.MISSING_STAMP:
        return {}
    try:
        values = cast(dict[str, list[int]], json.loads(index.read_bytes()))
        return {name: cast(record_store.FileStamp, tuple(value)) for name, value in values.items()}
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        # An unavailable index costs a full scan. It cannot hide a List row.
        return {}


def closed_import(item: ListItem) -> bool:
    return item.state is ItemState.CLOSED and bool(item.log) and item.log[0].source == CLOSED_IMPORT_SOURCE


def _unchanged_import(item: ListItem) -> bool:
    # The importer records creation and closure. A later reply adds a log entry.
    return closed_import(item) and len(item.log) == 2 and item.unread_since is NoTimestamp.UNSET


def projected_import(keeper: staff.StaffId, identity: str, facts: StudioRowFacts) -> bool:
    if "closed_import" in facts and not isinstance(record_store.list_view().backup, Path):
        return facts["closed_import"]
    # Older projections use the stamp from the original import.
    folder = list_records.list_folder_identity(keeper)
    index = _closed_import_index(folder)
    stamp = _import_stamps(index, record_store.file_stamp(index)).get(identity + ".md")
    if stamp is not None and isinstance(record_store.list_view().backup, Path):
        return _unchanged_import(list_records.load(keeper, identity))
    return stamp is not None and stamp == record_store.file_stamp(folder / (identity + ".md"))


type DeferredImports = dict[staff.StaffId, list[str]]


@lru_cache(maxsize=8192)
def _list_record_path(folder: Path, name: str) -> Path:
    return folder / name


def _defer_closed_imports(folder: Path, keeper: staff.StaffId, names: list[str], deferred: DeferredImports,
                          seen: set[Path] | None, source_stamps: dict[Path, record_store.FileStamp] | None) -> list[str]:
    index = _closed_import_index(folder)
    imports = _import_stamps(index, record_store.file_stamp(index))
    if not imports:
        return names
    # Resolve the folder once for the whole batch. A changed file needs the normal projection check.
    remaining = set(names)
    skipped: list[str] = []
    backup = isinstance(record_store.list_view().backup, Path)
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name, stamp in imports.items():
            if name not in remaining:
                continue
            try:
                actual = record_store.stat_stamp(os.stat(name, dir_fd=descriptor, follow_symlinks=False))
                if actual != stamp and not (backup and _unchanged_import(list_records.load(keeper, name[:-3]))):
                    continue
            except (OSError, ListError):
                continue
            remaining.remove(name)
            skipped.append(name[:-3])
            path = _list_record_path(folder, name)
            if seen is not None:
                seen.add(path)
            if source_stamps is not None:
                _ = source_stamps.setdefault(path, actual)
    finally:
        os.close(descriptor)
    if skipped:
        deferred[keeper] = skipped
    return list(remaining)


def _projected_list_folder(keeper: staff.StaffId, limit: int, *, repair: bool = False,
                           sources: record_store.RecordReadFailures | None = None,
                           source_stamps: dict[Path, record_store.FileStamp] | None = None,
                           stopping: Callable[[], bool] = lambda: False,
                           seen: set[Path] | None = None,
                           defer_imports: DeferredImports | None = None) -> ListProjectionScan:
    if stopping():
        return ListProjectionScan((), True, False)
    store = item_store(keeper)
    folder = record_store.folder_identity(store.folder())
    rows: list[ListProjection] = []
    unindexed = unreadable = False
    version = list_link_version(folder)
    backup = isinstance(record_store.list_view().backup, Path)
    _, _, allowance, zone = version
    try:
        names = os.listdir(folder)
        if defer_imports is not None:
            names = _defer_closed_imports(folder, keeper, names, defer_imports, seen, source_stamps)
    except FileNotFoundError:
        return ListProjectionScan((), False, False)
    for name in sorted(names):
        if stopping():
            return ListProjectionScan(tuple(rows), True, unreadable)
        if not name.startswith("L") or not name.endswith(".md"):
            continue
        path = _list_record_path(folder, name)
        if seen is not None:
            seen.add(path)
        try:
            if not store.valid_id(path.stem):
                continue
            row, pending = _read_list_projection(store, path, allowance, zone, limit, source_stamps, repair=repair)
            if backup and row is UnindexedListRevision.MISSING:
                content = path.read_bytes()
                stamp = record_store.file_stamp(path)
                data = _build_list_projection(store, path, stamp, allowance, zone, content, hashlib.sha256(content).hexdigest())
                row = _load_list_projection(store, data)
                pending = False
                saved = ValidatedListProjection(row, stamp, allowance, zone, ProjectionPublication.CURRENT, False)
                _cache_projection(path, record_store.file_stamp(_projection_path(folder, path.stem)), saved, limit)
            elif repair and row is UnindexedListRevision.MISSING:
                _project_list_revision(store, path, allowance, zone)
                row, pending = _read_list_projection(store, path, allowance, zone, limit, source_stamps)
            if pending and isinstance(source_stamps, ListProjectionSources):
                # Acceptance replaces the index file. Rejection changes only the in-memory record.
                source_stamps.pending.append(PendingListRevision(path, source_stamps[path], allowance, zone))
            unindexed |= pending
        except (OSError, ValueError, RecursionError) as error:
            unreadable = True
            print(f"List projection {path}: {error}", file=sys.stderr)
            continue
        match row:
            case ListProjection():
                rows.append(row)
            case UnindexedListRevision.MISSING:
                unindexed = True
            case InvalidListRevision.REJECTED:
                unreadable = True
                if sources is not None:
                    sources.unavailable.add(path)
    # Deferred imports leave the rows partial, so their links must not be published as the folder's links.
    partial = defer_imports is not None and keeper in defer_imports
    stable = bool(rows) and not (unindexed or unreadable or partial) and version == list_link_version(folder)
    return ListProjectionScan(tuple(rows), unindexed, unreadable, ((folder, version),) if stable else ())


def refresh_list_projections(*, stopping: Callable[[], bool] = lambda: False) -> ListProjectionScan:
    """Validate missing or changed List entries outside a page request."""
    return _scan_projections(repair=True, stopping=stopping)


@record_store.shared_record_folders()
def _scan_projections(*, repair: bool = False, defer_imports: DeferredImports | None = None,
                      sources: record_store.RecordReadFailures | None = None,
                      aliases: dict[Path, list[staff.StaffId]] | None = None,
                      source_stamps: dict[Path, record_store.FileStamp] | None = None,
                      stopping: Callable[[], bool] = lambda: False) -> ListProjectionScan:
    failures = record_store.RecordReadFailures() if sources is None else sources
    seen: set[Path] = set()
    limit = _projection_cache_limit()
    folders = _display_list_folders(lambda keeper: [_projected_list_folder(
                                        keeper, limit, repair=repair, sources=failures, source_stamps=source_stamps,
                                        stopping=stopping, seen=seen, defer_imports=defer_imports)],
                                    sources=failures, aliases=aliases)
    if not stopping():
        with _list_cache_lock:
            for path in _decoded_projections.keys() - seen:
                if not path.is_file():
                    del _decoded_projections[path]
        list_records.forget_deleted_items(seen)
        for path in _projection_rejections.keys() - seen:
            if not path.is_file():
                _ = _projection_rejections.pop(path, None)
    return ListProjectionScan(tuple(row for folder in folders for row in folder.rows),
                              any(folder.unindexed for folder in folders),
                              bool(failures.unavailable) or any(folder.unreadable for folder in folders),
                              tuple(pair for folder in folders for pair in folder.link_versions))


def list_projections(*, require_root: bool = False, defer_imports: DeferredImports | None = None,
                     sources: record_store.RecordReadFailures | None = None,
                     aliases: dict[Path, list[staff.StaffId]] | None = None,
                     source_stamps: dict[Path, record_store.FileStamp] | None = None) -> ListProjectionScan:
    """Read published rows and mark revisions that still need validation."""
    if require_root and not record_store.saved_path_exists(record_store.list_root()):
        raise IncompleteListScan(f"{record_store.list_root()}: missing List root")
    return _scan_projections(sources=sources, aliases=aliases, source_stamps=source_stamps, defer_imports=defer_imports)


def display_list_review_rows(*, sources: list[Path], aliases: dict[Path, list[staff.StaffId]],
                             on_read_error: Callable[[Path, Exception], None]) -> list[ListReviewRow]:
    """Read Review links from the current List projections."""
    rows = display_projected_list_records(
        lambda row: ListReviewRow(row.summary.keeper, row.studio.display, row.studio.facts["question_review_key"]),
        lambda keeper, item, _: ListReviewRow(keeper, item, original_question_link(item)),
        sources=sources, aliases=aliases, on_read_error=on_read_error)
    return sorted(rows, key=lambda row: (row.keeper, row.item.number))


def display_projected_list_records[T](projected: Callable[[ListProjection], T | None],
                                      full: Callable[[staff.StaffId, ListItem, ListProjection | None], T], *,
                                      sources: list[Path] | None = None,
                                      aliases: dict[Path, list[staff.StaffId]] | None = None,
                                      only_keeper: staff.StaffId | AllItems = AllItems.INCLUDED,
                                      require_current: bool = False,
                                      on_read_error: Callable[[Path, Exception], None] | None = None) -> list[T]:
    """Use current projections and decode only rows that need a full read."""
    zone = kept_zone()
    allowance = _projection_allowance_stamp()
    limit = _projection_cache_limit()
    if sources is not None:
        sources.append(conf.path("the_list"))

    def read_folder(keeper: staff.StaffId) -> list[T]:
        store = item_store(keeper)
        physical = record_store.folder_identity(store.folder())

        def read(identity: str) -> T | None:
            if not store.valid_id(identity):
                return None
            path = physical / f"{identity}.md"
            current: ListProjection | None = None
            try:
                if zone is not None:
                    row, pending = _read_list_projection(store, path, allowance, zone.key, limit, None)
                    if isinstance(row, ListProjection) and not (require_current and pending):
                        if (value := projected(row)) is not None:
                            return value
                        current = row
                item = _load(store, identity, zone, retain=False)
                if current is not None:
                    kept = _decoded_projections.get(path)
                    if (kept is None or kept[1].row is not current
                            or tuple(kept[1].stamp) != record_store.file_stamp(path)):
                        current = None
            except (OSError, ListError, RecursionError) as error:
                _report_display_read_error(store.folder() / path.name, error, sources, on_read_error)
                return None
            return full(keeper, item, current)

        return [row for row in store.records(read, sources=sources) if row is not None]

    def folder_error(path: Path, error: Exception) -> None:
        raise IncompleteListScan(f"{path}: {error}") from error

    # A source collector makes source_paths report folder errors that glob skips.
    if require_current and sources is None:
        sources = []
    if not isinstance(only_keeper, AllItems):
        try:
            return read_folder(only_keeper)
        except (OSError, ValueError) as error:
            raise IncompleteListScan(f"{folder(only_keeper)}: {error}") from error
    return _display_list_folders(read_folder, sources=sources, aliases=aliases,
                                 on_read_error=folder_error if require_current else on_read_error)


@dataclass(frozen=True)
class ReviewHandoffRow(ScannedListRow):
    """Keep the revision that supplied the report and exchange fields."""

    revision: record_store.FileStamp


def read_review_handoff(keeper: staff.StaffId, identity: str, zone: ZoneInfo, *,
                        exchange_keys: Collection[str] = (), sources: list[Path] | None = None,
                        projection_limit: int | None = None) -> ReviewHandoffRow:
    """Read exact exchange words only when a Review key needs them."""
    store = item_store(keeper)
    saved = store.path(identity)
    if sources is not None:
        sources.append(saved)
        sources.append(conf.path("the_list"))
    path = record_store.folder_identity(saved.parent) / saved.name
    stamps: dict[Path, record_store.FileStamp] = {}
    limit = _projection_cache_limit() if projection_limit is None else projection_limit
    projection, _ = _read_list_projection(store, path, _projection_allowance_stamp(), zone.key, limit, stamps)
    # The projection omits the question, change details and verdict events.
    if (isinstance(projection, ListProjection)
            and not (any(r.kind is ReportKind.CHANGE for r in list_records.item_reports(projection.studio.display))
                     and _changes_moved())
            and (projection.studio.display.conversation is None
                 or isinstance(projection.studio.display.conversation.turn, list_exchange.ConversationTurn))):
        revision = stamps[path]
        item = projection.studio.display
        if all(exchange.source_key not in exchange_keys for exchange in item.filed_exchanges):
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            try:
                if record_store.stat_stamp(os.fstat(descriptor)) != revision:
                    raise record_store.ReviewSourceRevisionChanged(str(saved))
            finally:
                os.close(descriptor)
            return ReviewHandoffRow(keeper, replace(item, filed_exchanges=()), revision)
        if (exchanges := _read_current_exchanges(path, revision, exchange_keys)) is not None:
            return ReviewHandoffRow(keeper, replace(item, filed_exchanges=exchanges), revision)
    revision = record_store.file_stamp(saved)
    item = _load(store, identity, zone, sources=sources, retain=False)
    if record_store.file_stamp(saved) != revision:
        raise record_store.ReviewSourceRevisionChanged(str(saved))
    item = list_records.map_reports(item, lambda report: replace(report, words="-"))
    exchanges = tuple(exchange for exchange in item.filed_exchanges if exchange.source_key in exchange_keys)
    return ReviewHandoffRow(keeper, replace(item, filed_exchanges=exchanges, display_only=True), revision)


def _read_current_exchanges(path: Path, revision: record_store.FileStamp, keys: Collection[str]
                            ) -> tuple[list_exchange.FiledExchange, ...] | None:
    with path.open(encoding="utf-8", newline="\n") as stream:
        if record_store.stat_stamp(os.fstat(stream.fileno())) != revision:
            return None
        fields = issues.numbered_header_fields(issues.read_numbered_header(stream))
        exchanges = list_exchange.decode(fields["filed_exchanges"].text)
        if record_store.stat_stamp(os.fstat(stream.fileno())) != revision or record_store.file_stamp(path) != revision:
            return None
    return tuple(exchange for exchange in exchanges if exchange.source_key in keys)


def list_record_keys() -> frozenset[str]:
    """Check current List names without reading any records or projections."""
    if not record_store.saved_path_exists(record_store.list_root()):
        raise IncompleteListScan("The List folder is unavailable.")
    failures = record_store.RecordReadFailures()

    def keys(keeper: staff.StaffId) -> list[str]:
        store = item_store(keeper)
        return [f"{keeper}/{path.stem}" for path in issues.source_paths(store.folder(), "L*.md", sources=[])
                if store.valid_id(path.stem)]

    current = _display_list_folders(keys, sources=failures)
    if failures.unavailable:
        raise IncompleteListScan("The List folder is unavailable.")
    return frozenset(current)


class HandoffIndexRow(TypedDict):
    keeper: str
    id: str
    exchange_keys: list[str]
    report_keys: list[str]


class HandoffIndex(TypedDict):
    version: int
    rows: dict[str, HandoffIndexRow]


class SavedHandoffMatch(Enum):
    """Say whether the saved index names the failed row or its unreadable folder."""
    KNOWN = "the saved index names this handoff"
    UNKNOWN = "the saved index does not identify a handoff"


type HandoffReadErrorHandler = Callable[[Path, Exception, SavedHandoffMatch], None]


HANDOFF_INDEX_VERSION = 3


def handoff_index_path() -> Path:
    """Name the one file that lists each List row with a filed exchange or a report key (List 391)."""
    return record_store.state_root() / ".list-handoffs.json"


def _handoff_index_lock() -> Path:
    return record_store.state_root() / ".list-handoffs.lock"


def _handoff_rebuild_lock() -> Path:
    """Name the lock of a rebuild. It is not the index lock, because a List save must not wait for a rebuild."""
    return record_store.state_root() / ".list-handoffs-rebuild.lock"


def _handoff_stamps_path() -> Path:
    return record_store.state_root() / ".list-handoffs.stamps"


def _folder_stamp(path: Path) -> str:
    try:
        status = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return ""
    return f"{status.st_dev}:{status.st_ino}:{status.st_mtime_ns}"


def _list_folder_stamps() -> dict[str, str]:
    """Stamp each List folder that display_list_records reads.

    A folder stamp changes with each row write, so a write the index did not record shows as a changed stamp.
    """
    stamps: dict[str, str] = {}
    try:
        owners = sorted(record_store.state_root().iterdir())
    except FileNotFoundError:
        return stamps
    for owner in owners:
        if owner.is_symlink() or not owner.is_dir():
            continue
        path = folder(staff.StaffId(owner.name))
        if stamp := _folder_stamp(path):
            stamps[str(path)] = stamp
    return stamps


def _read_handoff_stamps() -> dict[str, str] | None:
    try:
        value = cast(object, json.loads(_handoff_stamps_path().read_text(encoding="utf-8")))
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    stamps = {key: stamp for key, stamp in cast(dict[str, object], value).items() if isinstance(stamp, str)}
    return stamps if len(stamps) == len(cast(dict[str, object], value)) else None


def _write_handoff_stamps(stamps: dict[str, str]) -> None:
    # Write in place: a replace would change the state folder, and status line renders can watch that folder.
    # A reader that sees a part-written file cannot parse it and rebuilds under the lock.
    with _handoff_stamps_path().open("a+", encoding="utf-8") as stream:
        _ = stream.seek(0)
        _ = stream.truncate()
        _ = stream.write(json.dumps(stamps, sort_keys=True))


def _index_keeper(keeper: staff.StaffId) -> staff.StaffId:
    # The index names the keeper that display_list_records reads, not an alias folder.
    physical = list_folder_identity(keeper)
    if physical.parent.parent != record_store.list_root().resolve():
        return keeper
    # A link to a folder with another name, such as legacy/saved-list, has no keeper of its own.
    derived = staff.StaffId(physical.parent.name)
    return derived if list_folder_identity(derived) == physical else keeper


def _handoff_row(keeper: staff.StaffId, item: ListItem) -> HandoffIndexRow | None:
    exchange_keys = sorted({exchange.source_key for exchange in item.filed_exchanges})
    report_keys = sorted({key for report in list_records.item_reports(item)
                          for key in (report.evidence_key, report.submission_scope) if key})
    if item.conversation is not None and not isinstance(item.conversation.turn, list_exchange.ConversationTurn):
        report_keys = sorted(set(report_keys).union(key for key in item.reviews
                                                   if key.startswith(("proposal/", "investigation/", "efficiency/"))))
    if not exchange_keys and not report_keys:
        return None
    return {"keeper": keeper, "id": item.id, "exchange_keys": exchange_keys, "report_keys": report_keys}


def _handoff_key(keeper: staff.StaffId, identity: str) -> str:
    return f"{keeper}/{identity}"


def handoff_index_files() -> tuple[Path, ...]:
    """Name the index and each file that its writers make beside it."""
    return handoff_index_path(), _handoff_index_lock(), _handoff_rebuild_lock(), _handoff_stamps_path()


def _string_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    strings = [entry for entry in cast(list[object], value) if isinstance(entry, str)]
    return strings if len(strings) == len(cast(list[object], value)) else None


def _decoded_handoff_index(text: str) -> HandoffIndex | None:
    try:
        value = cast(object, json.loads(text))
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    saved = cast(dict[str, object], value)
    rows = saved.get("rows")
    if saved.get("version") != HANDOFF_INDEX_VERSION or not isinstance(rows, dict):
        return None
    decoded: dict[str, HandoffIndexRow] = {}
    for key, row in cast(dict[str, object], rows).items():
        if not isinstance(row, dict):
            return None
        fields = cast(dict[str, object], row)
        keeper, identity = fields.get("keeper"), fields.get("id")
        exchange_keys, report_keys = _string_list(fields.get("exchange_keys")), _string_list(fields.get("report_keys"))
        if not isinstance(keeper, str) or not isinstance(identity, str) or exchange_keys is None or report_keys is None:
            return None
        decoded[key] = {"keeper": keeper, "id": identity, "exchange_keys": exchange_keys, "report_keys": report_keys}
    return {"version": HANDOFF_INDEX_VERSION, "rows": decoded}


def _read_handoff_index() -> HandoffIndex | None:
    try:
        text = handoff_index_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return _decoded_handoff_index(text)


def _scanned_handoff_index(*, on_read_error: Callable[[Path, Exception], None],
                           on_read_success: Callable[[Path], None] | None = None,
                           zone: ZoneInfo | None = None) -> HandoffIndex:
    rows: dict[str, HandoffIndexRow] = {}
    # A source collector makes the folder reader report errors that Path.glob skips.
    for entry in display_list_records(include_closed=True, sources=[], on_read_error=on_read_error,
                                      on_folder_read=on_read_success, zone=zone):
        if on_read_success is not None:
            on_read_success(folder(entry.keeper) / f"{entry.item.id}.md")
        if (row := _handoff_row(entry.keeper, entry.item)) is not None:
            rows[_handoff_key(entry.keeper, entry.item.id)] = row
    return {"version": HANDOFF_INDEX_VERSION, "rows": rows}


def _write_handoff_index(index: HandoffIndex) -> None:
    # Write only a changed index: each write expires every status line render that reads it.
    text = json.dumps(index, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    path = handoff_index_path()
    with suppress(FileNotFoundError):
        if path.read_text(encoding="utf-8") == text:
            return
    # The index has its own writer, apart from the writer of List rows and receipts.
    write_bytes_atomic(path, text.encode())


# A rebuild adds these names to the stamps file until it ends. The file then matches no folder state, so a rebuild that
# stopped early leaves the index out of date for the next reader.
_SCAN_STAMP = "scan "
_SAVED_ROW = "saved "


def _start_handoff_scan() -> None:
    """Record the folder stamps before the scan, so a List save during the scan can add its own write."""
    # A write during the scan that no List save records then shows as a changed stamp at the next read.
    _write_handoff_stamps(_handoff_stamps_without_scan() | {_SCAN_STAMP + path: stamp for path, stamp in _list_folder_stamps().items()})


def _handoff_stamps_without_scan() -> dict[str, str]:
    return {name: stamp for name, stamp in (_read_handoff_stamps() or {}).items()
            if not name.startswith((_SCAN_STAMP, _SAVED_ROW))}


def _end_failed_handoff_scan() -> None:
    """Keep the earlier stamps, which differ from the folders, so the next reader rebuilds the index again."""
    _write_handoff_stamps(_handoff_stamps_without_scan())


def _finish_handoff_scan(scanned: HandoffIndex) -> HandoffIndex:
    """Write the scanned index and keep each row that a List save recorded during the scan."""
    stamps, now = _read_handoff_stamps() or {}, _read_handoff_index()
    rows = dict(scanned["rows"])
    if now is not None:
        for key in [name.removeprefix(_SAVED_ROW) for name in stamps if name.startswith(_SAVED_ROW)]:
            _ = rows.pop(key, None)
            if row := now["rows"].get(key):
                rows[key] = row
    index: HandoffIndex = {"version": HANDOFF_INDEX_VERSION, "rows": rows}
    _write_handoff_index(index)
    _write_handoff_stamps({name.removeprefix(_SCAN_STAMP): stamp for name, stamp in stamps.items()
                           if name.startswith(_SCAN_STAMP)})
    return index


def _rebuilt_handoff_index(failures: list[tuple[Path, Exception]],
                           on_read_success: Callable[[Path], None] | None = None, *,
                           zone: ZoneInfo | None = None) -> HandoffIndex:
    """Read each List row, then write the index. No List save waits for the reads."""
    with exclusive(_handoff_index_lock()):
        _start_handoff_scan()
    index = _scanned_handoff_index(on_read_error=lambda path, error: failures.append((path, error)),
                                   on_read_success=on_read_success, zone=zone)
    with exclusive(_handoff_index_lock()):
        if failures:
            _end_failed_handoff_scan()
            return index
        return _finish_handoff_scan(index)


_backup_handoffs: dict[Path, tuple[HandoffIndex, list[tuple[Path, Exception]], list[Path]]] = {}
_backup_scan = threading.Lock()


def _current_handoff_index(on_read_error: HandoffReadErrorHandler,
                           on_read_success: Callable[[Path], None] | None = None, *,
                           zone: ZoneInfo | None = None) -> HandoffIndex:
    if isinstance(backup := record_store.list_view().backup, Path):
        with _backup_scan:
            if backup not in _backup_handoffs:
                errors: list[tuple[Path, Exception]] = []
                paths: list[Path] = []
                scanned = _scanned_handoff_index(on_read_error=lambda path, error: errors.append((path, error)),
                                                 on_read_success=paths.append, zone=zone)
                _backup_handoffs.clear()
                _backup_handoffs[backup] = scanned, errors, paths
            scanned, errors, paths = _backup_handoffs[backup]
        for path, error in errors:
            on_read_error(path, error, SavedHandoffMatch.UNKNOWN)
        if on_read_success is not None:
            for path in paths:
                on_read_success(path)
        return scanned
    index = _read_handoff_index()
    if index is None:
        # The first List save writes the index. A render that made the file would change the watched state
        # folder and expire its own cache.
        return _scanned_handoff_index(
            on_read_error=lambda path, error: on_read_error(path, error, SavedHandoffMatch.UNKNOWN),
            on_read_success=on_read_success, zone=zone)
    if _read_handoff_stamps() == _list_folder_stamps():
        return index
    failures: list[tuple[Path, Exception]] = []
    successes: list[Path] = []
    # A live read can reach the repair after the stop starts.
    with ExitStack() as locks:
        if record_store.page_view_installed():
            entered = locks.enter_context(admission.operation(wait=False))
            if entered is admission.Admission.STOPPED:
                return _scanned_handoff_index(
                    on_read_error=lambda path, error: on_read_error(path, error, SavedHandoffMatch.UNKNOWN),
                    on_read_success=on_read_success, zone=zone)
        # One reader at a time does the rebuild.
        _ = locks.enter_context(exclusive(_handoff_rebuild_lock()))
        saved = _read_handoff_index()
        if saved is not None and _read_handoff_stamps() == _list_folder_stamps():
            return saved
        index = _rebuilt_handoff_index(failures, None if on_read_success is None else successes.append, zone=zone)
    # Send alerts after releasing the rebuild lock.
    if failures:
        _report_handoff_failures(failures, saved, on_read_error)
    if on_read_success is not None:
        for path in successes:
            on_read_success(path)
    return index


def _report_handoff_failures(failures: list[tuple[Path, Exception]], saved: HandoffIndex | None,
                             on_read_error: HandoffReadErrorHandler) -> None:
    known: set[Path] = set()
    if saved is not None:
        with record_store.shared_record_folders():
            for row in saved["rows"].values():
                with suppress(ListError):
                    directory = folder(staff.StaffId(row["keeper"]))
                    name = f"{row['id']}.md"
                    known.update((directory, directory / name))
                    with suppress(OSError, RuntimeError):
                        physical = record_store.folder_identity(directory)
                        known.update((physical, physical / name))
    for path, error in failures:
        physical = path
        if known and path not in known:
            with suppress(OSError, RuntimeError):
                physical = (record_store.folder_identity(path.parent) / path.name if path.suffix == ".md"
                            else record_store.folder_identity(path))
        match = SavedHandoffMatch.KNOWN if path in known or physical in known else SavedHandoffMatch.UNKNOWN
        on_read_error(path, error, match)


def _keep_handoff_stamp(path: Path, before: str) -> None:
    """Record the new folder stamp when the index held the stamp from before the write; the caller holds the index lock."""
    stamps = _read_handoff_stamps()
    if stamps is None:
        return
    names = [str(path)]
    if any(name.startswith(_SCAN_STAMP) for name in stamps):
        names.append(_SCAN_STAMP + str(path))
    if held := [name for name in names if stamps.get(name, "") == before]:
        _write_handoff_stamps(stamps | dict.fromkeys(held, _folder_stamp(path)))


def _keep_saved_row(key: str) -> None:
    """Tell a rebuild in progress that the index has the newer row; the caller holds the index lock."""
    stamps = _read_handoff_stamps()
    if stamps is not None and any(name.startswith(_SCAN_STAMP) for name in stamps):
        _write_handoff_stamps(stamps | {_SAVED_ROW + key: ""})


@contextmanager
def _counter_write(store: record_store.NumberedRecords) -> Generator[None]:
    """Keep the handoff index current while the number counter changes.

    The counter is in the List folder, so its write changes the folder stamp and no row. Without the new stamp,
    the next reader rebuilds the index from every row while each List save waits for it.
    """
    path = folder(_index_keeper(store.owner))
    with exclusive(_handoff_index_lock()):
        before = _folder_stamp(path)
        yield
        _keep_handoff_stamp(path, before)


def _reserve_number(store: record_store.NumberedRecords, number: int) -> None:
    with _counter_write(store):
        store.reserve_number(number)


def _record_handoffs(keeper: staff.StaffId, item: ListItem, before: str) -> None:
    """Keep the handoff index equal to the saved row; the caller holds the List lock of the row.

    before is the stamp of the List folder before this save. The new stamp is recorded only when the index
    already held that stamp, so an earlier write the index did not record still causes a rebuild.
    """
    keeper = _index_keeper(keeper)
    key, row = _handoff_key(keeper, item.id), _handoff_row(keeper, item)
    path = folder(keeper)
    with exclusive(_handoff_index_lock()):
        index = _read_handoff_index()
        if index is not None and _read_handoff_stamps() is not None:
            rows = dict(index["rows"])
            if row is None:
                _ = rows.pop(key, None)
            else:
                rows[key] = row
            _write_handoff_index({"version": HANDOFF_INDEX_VERSION, "rows": rows})
            _keep_saved_row(key)
            _keep_handoff_stamp(path, before)
            return
    with exclusive(_handoff_rebuild_lock()):
        _ = _rebuilt_handoff_index([])


def handoff_list_records(keys: Collection[str], *, sources: list[Path] | None = None,
                         on_read_error: HandoffReadErrorHandler | None = None) -> list[ScannedListRow]:
    """Read only the List rows whose filed exchange or report key is in keys.

    The status line reads and watches the one index file, not every List row (List 391).
    on_read_error gets each failed path, its error, and its match in the index that selected the row.
    """
    return _handoff_list_records(keys, lambda keeper, identity: ScannedListRow(
        keeper, list_records.load(keeper, identity, sources=sources)), sources=sources, on_read_error=on_read_error)


class ReviewHandoffIndex:
    """Share the handoff index and projection limit for one Review snapshot."""

    @cached_property
    def projection_limit(self) -> int:
        return _projection_cache_limit()

    def __init__(self, zone: ZoneInfo | None = None) -> None:
        self.zone: ZoneInfo | None = zone
        self._current: tuple[HandoffIndex, list[tuple[Path, Exception, SavedHandoffMatch]], list[Path]] | None = None

    @classmethod
    def from_records(cls, records: Iterable[ScannedListRow], zone: ZoneInfo) -> ReviewHandoffIndex:
        """Use the move snapshot without a write to the shared index or its stamps."""
        rows = {_handoff_key(entry.keeper, entry.item.id): row for entry in records
                if (row := _handoff_row(entry.keeper, entry.item)) is not None}
        index = cls(zone)
        index._current = ({"version": HANDOFF_INDEX_VERSION, "rows": rows}, [], [])
        return index

    @classmethod
    def for_page(cls, zone: ZoneInfo, opened: Iterable[ScannedListRow] = ()) -> ReviewHandoffIndex:
        """Use the saved index for a page request, with the current keys of the opened items."""
        index = cls(zone)
        # A stopped List shows the rows of its backup, which has its own index.
        if (record_store.list_view().backup is not record_store.LiveList.CURRENT
                or (saved := _read_handoff_index()) is None):
            return index
        rows = dict(saved["rows"])
        for entry in opened:
            key = _handoff_key(entry.keeper, entry.item.id)
            if (row := _handoff_row(entry.keeper, entry.item)) is None:
                _ = rows.pop(key, None)
            else:
                rows[key] = row
        index._current = ({"version": HANDOFF_INDEX_VERSION, "rows": rows}, [], [])
        return index

    def _scan(self, recover: bool) -> tuple[HandoffIndex, list[tuple[Path, Exception, SavedHandoffMatch]], list[Path]]:
        failures: list[tuple[Path, Exception, SavedHandoffMatch]] = []
        successes: list[Path] = []
        index = _current_handoff_index(lambda path, error, match: failures.append((path, error, match)),
                                       successes.append if recover else None, zone=self.zone)
        return index, failures, successes

    def read(self, on_read_error: HandoffReadErrorHandler,
             on_read_success: Callable[[Path], None] | None = None) -> HandoffIndex:
        if self._current is None:
            self._current = self._scan(on_read_success is not None)
        index, failures, successes = self._current
        for path, error, match in failures:
            on_read_error(path, error, match)
        if on_read_success is not None:
            for path in successes:
                on_read_success(path)
        return index


def review_handoff_list_records(keys: Collection[str], exchange_keys: Collection[str], zone: ZoneInfo, *,
                                sources: list[Path] | None,
                                on_read_error: HandoffReadErrorHandler,
                                on_read_success: Callable[[Path], None] | None = None,
                                index: ReviewHandoffIndex) -> list[ReviewHandoffRow]:
    scanned: list[Path] = []
    failed: set[Path] = set()

    def report_error(path: Path, error: Exception, match: SavedHandoffMatch) -> None:
        failed.add(path)
        on_read_error(path, error, match)

    rows = _handoff_list_records(keys, lambda keeper, identity: read_review_handoff(
        keeper, identity, zone, exchange_keys=exchange_keys, sources=sources, projection_limit=index.projection_limit),
        sources=sources, on_read_error=report_error,
        read_index=lambda report: index.read(report, None if on_read_success is None else scanned.append))
    if on_read_success is not None:
        for path in scanned:
            if path not in failed:
                on_read_success(path)
    return rows


def _handoff_list_records[T: ScannedListRow](keys: Collection[str], read_row: Callable[[staff.StaffId, str], T], *,
                                           sources: list[Path] | None,
                                           on_read_error: HandoffReadErrorHandler | None,
                                           read_index: Callable[[HandoffReadErrorHandler], HandoffIndex]
                                           = _current_handoff_index) -> list[T]:
    if sources is not None:
        sources.append(handoff_index_path())
    if not record_store.saved_path_exists(record_store.list_root()):
        return []

    def report_read_error(path: Path, error: Exception, match: SavedHandoffMatch) -> None:
        if on_read_error is not None:
            on_read_error(path, error, match)

    wanted = set(keys)
    found: list[T] = []
    failures: list[tuple[Path, Exception]] = []
    index = read_index(report_read_error)
    for row in index["rows"].values():
        if wanted.isdisjoint(row["exchange_keys"]) and wanted.isdisjoint(row["report_keys"]):
            continue
        keeper = staff.StaffId(row["keeper"])
        try:
            found.append(read_row(keeper, row["id"]))
        except record_store.ReviewSourceRevisionChanged:
            raise
        except (OSError, ListError) as error:
            failures.append((folder(keeper) / f"{row['id']}.md", error))
            print(f"List item {keeper}/{row['id']}: {error}", file=sys.stderr)
    if failures and on_read_error is not None:
        _report_handoff_failures(failures, index, on_read_error)
    return found


@admitted
def rename_unit_references(identity: staff.StaffId, old: str, new: str, *, unique: bool) -> bool:
    """Change unit names and convert legacy owners to the fixed staff ID."""
    changed = False
    for row in list_records.scan_list_records():
        if row.item.owner != old and row.item.unit != old:
            continue
        store = item_store(row.keeper)
        with _question_lock(row.item.id, row.item.question_registration), store.locked():
            fields, body = store.read(row.item.id)
            updated = fields.copy()
            if unique and fields["owner"] == old and old != identity:
                changes: LogFields = {"owner": identity}
                _reset_owner_design(store, row.item.id, updated, body, changes)
                if "design" in changes:
                    event = ItemChange(now(), FieldChange("Updated", changes), OWNER_MOVE_SOURCE)
                    body = body.removesuffix("\n") + "\n" + _stored_log_line(event)
                updated["owner"] = identity
            if fields["unit"] == old and (unique or updated["owner"] == identity):
                updated["unit"] = new
            if updated != fields:
                _write_projected_list_item(store, row.item.id, updated, body)
                changed = True
    return changed


def tag_counts(items: Iterable[ListItem]) -> dict[Tag, int]:
    """Count the open items for each tag."""
    counts: dict[Tag, int] = {}
    for item in items:
        if item.state != ItemState.CLOSED:
            for tag in item.tags:
                counts[tag] = counts.get(tag, 0) + 1
    return counts


def select_by_tags(items: Iterable[ListItem], tags: Iterable[Tag]) -> list[ListItem]:
    """Keep items that have every requested tag."""
    required = frozenset(tags)
    return [item for item in items if required.issubset(item.tags)]


def _producer_records(keeper: staff.StaffId, producer: staff.StaffId, *, include_closed: bool) -> ProducerListRead:
    store = item_store(keeper)

    def read_visible(identity: str) -> ListItem | ProducerRecordOmission:
        try:
            fields, body = store.read(identity)
            assigned = staff_id(fields.get("producer", keeper), "producer")
            if assigned != producer:
                return ProducerRecordOmission.OUTSIDE_SCOPE
            return read_item(store, identity, fields, body)
        except (ListError, OSError):
            return ProducerRecordOmission.UNREADABLE

    try:
        # Request source paths so the directory scan reports read errors.
        results = store.records(read_visible, sources=[])
    except OSError:
        return ProducerListRead([], incomplete=True)
    items = [item for item in results if isinstance(item, ListItem) and (include_closed or item.state != ItemState.CLOSED)]
    return ProducerListRead(items, incomplete=ProducerRecordOmission.UNREADABLE in results)


_LINK_CYCLE = "dependencies must not form a cycle"
UNSTARTED_STATES = frozenset({ItemState.NEW, ItemState.QUEUED, ItemState.SCHEDULED})


def _check_links(number: int, changes: ItemChanges, *, require_related: Callable[[int], None],
                 read_dependency: Callable[[int], ListItem]) -> None:
    for related in changes.get("related_to", ()):
        require_related(related)
    visited: set[int] = set()

    def visit(target: int) -> None:
        if target == number:
            raise ListError(_LINK_CYCLE)
        if target in visited:
            return
        visited.add(target)
        for dependency in read_dependency(target).blocked_by:
            visit(dependency.number)

    for dependency in changes.get("blocked_by", ()):
        visit(dependency.number)


def create_records(keeper: staff.StaffId, items: Sequence[ListItem]) -> None:
    """Create complete typed records after checking the whole batch under one lock."""
    store = item_store(keeper)
    with _list_allocation(store):
        next_number = store.next_number()
        for item in items:
            if item.number < next_number:
                raise ListError(f"{item.id}: the next available number is L{next_number}")
        if any(store.folder().glob("*.md")):
            raise ListError("the list folder already holds a record")
        recovered_sequence = store.has_allocation_only_sequence()
        if os.path.lexists(store.counter_path()) and not recovered_sequence:
            raise ListError("the list folder already has a number sequence")
        pending = {item.number: item for item in items}
        if len(pending) != len(items):
            raise ListError("item numbers must be unique")

        def read(number: int) -> ListItem:
            item = pending.get(number)
            return item if item is not None else list_records.load(keeper, f"L{number}")

        def require_related(number: int) -> None:
            _ = read(number)

        for item in items:
            validate_item(item)
            if not item.log:
                raise ListError("the log must not be empty")
            if store.path(item.id).exists():
                raise ListError(f"{item.id}: the item already exists")
            _check_links(item.number, {"blocked_by": item.blocked_by, "related_to": item.related_to},
                         require_related=require_related, read_dependency=read)
        if items:
            _require_active_producers((item.producer for item in items), staff.authority_snapshot())
        if pending:
            _reserve_number(store, max(pending))
        for item in items:
            _save(store, item)


class _CreationDefaults(TypedDict):
    unit: str
    state: ItemState
    next_check: NextCheck
    eta: Eta
    parked_until: Parking
    blocked_by: tuple[ItemDependency, ...]
    related_to: tuple[int, ...]
    requested_by: ListRequester
    closing_words: str
    next_step: str
    latest_status: str
    evidence: str
    done_when: str


_CREATION_DEFAULTS: _CreationDefaults = {
    "unit": "", "state": ItemState.NEW, "next_check": NoTimestamp.UNSET, "eta": EtaStatus.NOT_ASKED,
    "parked_until": NoTimestamp.UNSET, "blocked_by": (), "related_to": (), "requested_by": RequestedBy.NATE,
    "closing_words": "", "next_step": "", "latest_status": "", "evidence": "", "done_when": "",
}


class StateRules(Enum):
    """Say whether a write follows the item model's state rules (item 941)."""

    FREE = "an internal or automatic write"
    MODEL = "a command write: the state must have what the model asks for"


QUEUE_COMMAND = "Use the_list.py queue to put an item in its owner's queue."
NEEDS_ME_SENTENCE = "A Needs me item needs one sentence that says what nate does. Set --needs-me-sentence."
BLOCKED_NUMBERS = "A Blocked item needs the numbers of the items it waits for. Set --blocked-by."
WORKING_FIELDS = "A Working item needs an owner and an ETA. Set --owner and --eta."
REPORT_DELIVERED_FROM_WORKING = "Only a Working report goes to Delivered."


@dataclass(frozen=True)
class MarkEdit:
    set_marks: frozenset[ItemMark] = NO_ITEM_MARKS
    clear_marks: frozenset[ItemMark] = NO_ITEM_MARKS

    def apply(self, item: ListItem, state: ItemState, fields: ItemChanges) -> ListItem:
        if not self.set_marks and not self.clear_marks:
            return item
        if self.set_marks and state not in MARKABLE_STATES:
            raise ListError("Only a New, Queued or Working item can have a mark.")
        if self.set_marks & self.clear_marks:
            raise ListError("Set or clear a mark in one command.")
        if ItemMark.NEEDS_ME in self.set_marks and not fields.get("needs_me_sentence", "").strip():
            raise ListError(NEEDS_ME_SENTENCE)
        if ItemMark.BLOCKED in self.set_marks and not fields.get("blocked_by"):
            raise ListError(BLOCKED_NUMBERS)
        return with_marks(item, (item.marks | self.set_marks) - self.clear_marks)


NO_MARK_EDIT = MarkEdit()


def working_without_person(item: ListItem) -> bool:
    """A Working item needs an owner and an ETA."""
    return item.owner is UnassignedOwner.NOT_RECORDED or (
        isinstance(item.eta, EtaStatus) and item.eta is not EtaStatus.NO_ETA_YET)


def _require_model_state(before: ItemState, item: ListItem, fields: Collection[str]) -> None:
    """Refuse a command write that breaks the item model's state rules."""
    moved = item.state is not before
    if moved and item.state is ItemState.QUEUED:
        raise ListError(QUEUE_COMMAND)
    if (ItemMark.NEEDS_ME in item.marks and ("marks" in fields or "needs_me_sentence" in fields)
            and not item.needs_me_sentence):
        raise ListError(NEEDS_ME_SENTENCE)
    if ItemMark.BLOCKED in item.marks and ("marks" in fields or "blocked_by" in fields) and not item.blocked_by:
        raise ListError(BLOCKED_NUMBERS)
    if item.state is ItemState.WORKING and (moved or "owner" in fields or "eta" in fields):
        if item.marks.isdisjoint(WAIT_MARKS) and working_without_person(item):
            raise ListError(WORKING_FIELDS)
        if "eta" in fields and working_eta(item.eta) != item.eta:
            raise ListError(WORKING_FIELDS)


type AssignmentNotices = Callable[[ListItem], tuple[PageFeedback, ...]]


def _mockup_choice(words: str) -> list_design.MockupChoice | list_records.NoDesign:
    paragraph = words.rstrip().split("\n\n")[-1]
    if paragraph == new_item_dialog.MOCKUP_FIRST:
        return list_design.MockupChoice.FIRST
    if paragraph == new_item_dialog.NO_MOCKUP:
        return list_design.MockupChoice.NONE
    return list_records.NoDesign.ABSENT


def _initial_design(store: record_store.NumberedRecords, item: ListItem,
                    choice: list_design.MockupChoice | list_records.NoDesign, *,
                    has_plan_document: bool = False) -> ListItem:
    kind = item_type(item)
    if has_plan_document and (item.state is not ItemState.NEW or kind is not ItemType.PLAN):
        raise ListError("Only a New Plan can start with a plan document.")
    if item.state is not ItemState.NEW or not isinstance(kind, ItemType):
        return item
    if item.requested_by is not RequestedBy.NATE or isinstance(choice, list_records.NoDesign):
        if kind is not ItemType.PLAN:
            return item
        choice = list_design.MockupChoice.FIRST
    design = list_design.new_item_design(kind, choice, list_settings.read_model(store.folder()))
    if isinstance(design, list_records.NoDesign):
        return item
    if has_plan_document:
        design = list_records.DesignReady()
    return _with_initial_design(item, design)


def _with_initial_design(item: ListItem, design: list_records.Design) -> ListItem:
    added = item.log[0]
    assert isinstance(added.what, FieldChange)
    event = replace(added.what, fields={**added.what.fields, "design": design})
    return replace(item, design=design, log=(replace(added, what=event), *item.log[1:]))


_TASK_START = "A Task starts now, after another item or at a scheduled time. Omit New."


def _new_model(keeper: staff.StaffId) -> bool:
    return list_settings.read_model(folder(keeper)) is list_settings.Model.NEW


def _work_change(store: record_store.NumberedRecords, before: ListItem, after: ListItem,
                 moment: datetime, source: str) -> ListItem:
    if list_settings.read_model(store.folder()) is list_settings.Model.OLD:
        return after
    return step_events.transition(before, after, moment, source)


@admitted
def record_step(keeper: staff.StaffId, identity: str, event: list_records.StepStarted, *, source: str) -> ListItem:
    """Save a tool event once. Keep the unread mark and send no message."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        if list_settings.read_model(store.folder()) is list_settings.Model.OLD:
            return item
        if item.state is not ItemState.WORKING or item.working_count != event.working_count:
            return item
        changed = step_events.record(item, event, source=source, moment=now())
        if changed is not item:
            _save(store, changed)
        return changed


@admitted
def record_plan_approval(keeper: staff.StaffId, identity: str, event: list_records.PlanApproved) -> ListItem:
    """Record the approval once. Keep the Plan state and unread mark. The press replaces the revision of an owner move."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        for entry in reversed(item.log):
            if isinstance(entry.what, list_records.PlanApproved):
                if entry.what == event:
                    return item
                break
        details = item.record_details
        if "moved_revision" in (plan := details.get("plan", {})):
            details = {**details, "plan": {name: value for name, value in plan.items() if name != "moved_revision"}}
        changed = replace(item, record_details=details, log=(*item.log, ItemChange(now(), event, PAGE_SOURCE)))
        _save(store, changed)
        return changed


class NotRecorded(Enum):
    """The reason why an owner move leaves a value out of the Plan."""

    STILL_WAITS = "the earlier text still waits for a press"
    NO_ANSWER = "nate gave no answer"


@admitted
def record_plan_move(keeper: staff.StaffId, identity: str, revision: str | NotRecorded, answer: str | NotRecorded, *,
                     source: str) -> ListItem:
    """Save the document revision that an owner move wrote and the answer of nate."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        changed = item
        if isinstance(revision, str):
            plan = {**item.record_details.get("plan", {}), "moved_revision": revision}
            changed = replace(changed, record_details={**item.record_details, "plan": plan})
        if isinstance(answer, str):
            changed = replace(changed, log=(*item.log, ItemChange(now(), answer, source)))
        if changed != item:
            _save(store, changed)
        return changed


class TaskWaiting(ListError):
    """An item before the Task is open."""


_WAIT_TASK = "Start the Task after the items before it are done."
_WAIT_TIME = "Remove the start time or the open dependencies before scheduling the Task."


def _task_start(keeper: staff.StaffId, kind: ItemType, owner: ItemOwner, changes: ItemChanges,
                *, reopening: bool = False, from_unit_queue: bool = False) -> ItemChanges:
    if isinstance(owner, UnassignedOwner):
        raise ListError(f"A {kind.value} item needs an owner.")
    if changes.get("state") is ItemState.NEW:
        raise ListError(_TASK_START)
    scheduled = changes.get("schedule", NoSchedule.UNSET) is not NoSchedule.UNSET
    if kind is ItemType.SCHEDULED and not reopening and not scheduled:
        raise ListError("Give the Scheduled item a start time and instructions.")
    if any(not _done_before(keeper, link.number) for link in changes.get("blocked_by", ())):
        if scheduled or changes.get("state") is ItemState.SCHEDULED:
            raise ListError(_WAIT_TIME)
        return {**changes, "state": ItemState.QUEUED, "work_group": ""}
    if scheduled:
        return {**changes, "state": ItemState.SCHEDULED}
    if changes.get("state") is ItemState.SCHEDULED:
        raise ListError("Give the Scheduled item a start time and instructions.")
    if from_unit_queue and kind is ItemType.TASK and changes.get("state") is ItemState.QUEUED:
        return changes
    return _start_fields(changes, reset_eta="eta" not in changes)


def _settle_task(keeper: staff.StaffId, before: ListItem, changed: ListItem,
                 *, requested: ItemChanges) -> ListItem:
    previous, target = item_type(before), item_type(changed)
    if ItemType.TASK not in (previous, target) or not _new_model(keeper):
        return changed
    waiting = before.state is ItemState.QUEUED and bool(before.blocked_by)
    if target is not ItemType.TASK:
        if waiting and target in list_workflows.QUEUE_BUTTON_TYPES:
            return replace(changed, state=ItemState.QUEUED)
        return changed
    if changed.state is ItemState.CLOSED:
        return changed
    if previous is not target and not before_done(changed):
        if changed.next_step == before.next_step and followers.blocked_by_links_only(before):
            changed = with_marks(changed, followers.wait_marks(changed.marks, waits=False))
        fields = _task_start(keeper, ItemType.TASK, changed.owner,
                             {"blocked_by": changed.blocked_by, "schedule": changed.schedule, "marks": changed.marks})
        changed = _with_item_changes(changed, fields)
    if any(not _done_before(keeper, link.number) for link in changed.blocked_by):
        if requested.get("state") in (ItemState.WORKING, ItemState.SCHEDULED, ItemState.DELIVERED):
            raise TaskWaiting(_WAIT_TASK)
        if changed.schedule is not NoSchedule.UNSET:
            raise ListError(_WAIT_TIME)
        _ = _queue_owner(changed)
        return replace(changed, state=ItemState.QUEUED, work_group="")
    return changed


def add(keeper: staff.StaffId, title: str, *, owner: ItemOwner, source: str,
        assignment_notices: AssignmentNotices = lambda item: (),
        changes: ItemChanges,
        mockup: list_design.MockupChoice | list_records.NoDesign = list_records.NoDesign.ABSENT,
        has_plan_document: bool = False,
        number: int | NextNumber | ReservedNumber = NextNumber.AVAILABLE,
        requested_by: ListRequester = _CREATION_DEFAULTS["requested_by"],
        assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
        new_item_draft_id: list_draft.ListDraftOrigin = list_draft.NoNewItemDraft.ABSENT,
        assignee_copy: ScheduledAssigneeCopy | NoScheduledAssigneeCopy = NoScheduledAssigneeCopy.ABSENT,
        before_save: Callable[[int], None] | None = None,
        state_rules: StateRules = StateRules.FREE,
        mark_edit: MarkEdit = NO_MARK_EDIT,
        from_unit_queue: bool = False,
        ) -> ListItem:
    """Create an item. Call before_save with its reserved number under the allocation lock."""
    store = item_store(keeper)

    def read_reference(number: int, *, scope: staff.StaffId | AllItems) -> ListItem:
        identity = f"L{number}"
        if assigned_to is AllItems.INCLUDED:
            return list_records.load(keeper, identity)
        try:
            fields, body = store.read(identity)
            if scope is AllItems.INCLUDED or fields.get("producer", keeper) == scope:
                return read_item(store, identity, fields, body)
        except (ListError, OSError):
            pass
        raise ListError("the referenced List item does not exist")

    def require_related(number: int) -> None:
        _ = read_reference(number, scope=AllItems.INCLUDED)

    model = list_settings.read_model(store.folder())
    kind = changes.get("item_type") or likely_type(title)
    task = model is list_settings.Model.NEW and list_workflows.workflow(kind) is list_workflows.Workflow.TASK
    actual_owner = changes.get("owner", owner)
    with _list_allocation(store):
        next_number = store.next_number()
        chosen = (next_number if isinstance(number, NextNumber)
                  else number.number if isinstance(number, ReservedNumber) else number)
        identity = f"L{chosen}"
        if os.path.lexists(store.path(identity)):
            raise ListError(f"{identity}: the item already exists")
        if isinstance(number, ReservedNumber):
            if chosen >= next_number:
                raise ListError(f"{identity}: the number is not reserved")
        elif chosen < next_number:
            raise ListError(f"{identity}: the next available number is L{next_number}")
        changes = {**changes, "item_type": kind}
        if task:
            changes = _task_start(keeper, kind, actual_owner, changes, from_unit_queue=from_unit_queue)
        item = _new_item(chosen, title, owner, keeper, source, changes, requested_by=requested_by,
                         new_item_draft_id=new_item_draft_id)
        item = _initial_design(store, item, mockup, has_plan_document=has_plan_document)
        marked = mark_edit.apply(item, item.state, changes)
        if state_rules is StateRules.MODEL:
            before = ItemState.QUEUED if task and item.state is ItemState.QUEUED else ItemState.NEW
            _require_model_state(before, marked, changes)
            marked = _with_working_eta(marked)
        if marked != item:
            added = item.log[0]
            assert isinstance(added.what, FieldChange)
            event = replace(added.what, fields={**added.what.fields, "marks": marked.marks, "eta": marked.eta})
            item = replace(marked, log=(replace(added, what=event), *item.log[1:]))
        if isinstance(assignee_copy, ScheduledAssigneeCopy):
            assert isinstance(item.opened, datetime)
            message = new_item_dialog.append_feedback(
                f"New Scheduled item {item.id}. You are the assignee.", assignee_copy.words)
            notice = PageFeedback(assignee_copy.draft.value, message,
                                  action="scheduled-assignee", recipient=assignee_copy.recipient)
            item = replace(item, log=(*item.log, ItemChange(item.opened, notice, PAGE_SOURCE)))
        if notices := assignment_notices(item):
            assert isinstance(item.opened, datetime)
            item = replace(item, log=(*item.log, *(ItemChange(item.opened, notice, PAGE_SOURCE) for notice in notices)))
        _check_series_limit(item.schedule)
        _check_links(item.number, changes, require_related=require_related,
                     read_dependency=lambda number: read_reference(number, scope=assigned_to))
        _require_active_producers((item.producer,), staff.authority_snapshot())
        if not isinstance(number, ReservedNumber):
            _reserve_number(store, chosen)
        if model is list_settings.Model.NEW:
            item = step_events.created(item)
        if before_save is not None:
            before_save(chosen)
        _save(store, item)
    if task:
        _save_queue_order(keeper, item, item)
    return item


def _new_item(number: int, title: str, owner: ItemOwner, keeper: staff.StaffId, source: str,
              changes: ItemChanges, *, requested_by: ListRequester = RequestedBy.NATE,
              reviews: tuple[str, ...] = (),
              new_item_draft_id: list_draft.ListDraftOrigin = list_draft.NoNewItemDraft.ABSENT) -> ListItem:
    moment = now()
    defaults = _CREATION_DEFAULTS.copy()
    filing = new_item_dialog.command_filing_source(source)
    if isinstance(filing, new_item_dialog.CommandFiling):
        if filing.words is new_item_dialog.FilingWords.NATE:
            requested_by = RequestedBy.NATE
        elif isinstance(filing.filer, new_item_dialog.StaffFiler):
            if requested_by is RequestedBy.NATE:
                requested_by = filing.filer.staff_id
        else:
            requested_by = SessionRequester(filing.filer.label)
    defaults["requested_by"] = requested_by
    item = ListItem(number, title, owner, keeper, unread_since=moment, opened=moment, updated=moment,
                    closed=NoTimestamp.UNSET, closed_by="", log=(), reviews=reviews,
                    new_item_draft_id=new_item_draft_id, **defaults)
    if changes:
        item = replace(item, **changes)
    fields = changes.copy()
    _ = fields.pop("tags", ())
    initial: LogFields = {"title": item.title, "owner": item.owner, "producer": item.producer,
                          "state": item.state, "eta": item.eta, "next_step": item.next_step,
                          "latest_status": item.latest_status, "requested_by": item.requested_by, **fields}
    log = (ItemChange(moment, FieldChange("Added", initial), source),)
    if item.tags:
        log += (ItemChange(moment, TagsChanged(item.tags), source),)
    if reviews:
        log += (ItemChange(moment, ReviewLinksChanged("Linked reviews", reviews), source),)
    item = replace(item, log=log)
    validate_item(item)
    return item


def _change_item(number: int, title: str, owner: staff.StaffId, review_key: str, source: str,
                 kind: ItemType, route: ReportRoute, *, requested_by: ListRequester) -> ListItem:
    fields: ItemChanges = {"producer": route.producer, "unit": route.unit, "item_type": kind}
    if kind is ItemType.TASK and _new_model(route.keeper):
        fields = _task_start(route.keeper, kind, owner, fields)
    return _new_item(number, title, owner, route.keeper, source, fields,
                     requested_by=requested_by, reviews=(review_key,))


def _first_step(item: ListItem, event_id: str, step: list_records.WorkStep, source: str) -> ListItem:
    item = step_events.begin_again(item)
    moment = item.log[0].time
    event = list_records.StepStarted(event_id, item.working_count, source, str(item.owner), step, moment)
    return step_events.record(item, event, source=source, moment=moment)


def change_task(title: str, owner: staff.StaffId, requester: staff.StaffId | list_exchange.Nate,
                key: Callable[[int], str], attach: Callable[[ListItem], ListItem], preview: int, *,
                merge: str, check: str, live: bool) -> ScannedListRow:
    """Save the new Task and its first report together. A preview only assigns the number."""
    members = staff.authority_snapshot()
    route = report_route(owner, members)
    requested_by = RequestedBy.NATE if requester is list_exchange.Nate.USER else filing_requester(requester, members)
    store = item_store(route.keeper)
    with nullcontext() if preview else _list_allocation(store):
        number = max(preview, store.next_number())
        review_key = key(number)
        if live and _new_model(route.keeper):
            item = _new_item(number, title, owner, route.keeper, "change review",
                             {"producer": route.producer, "unit": route.unit, "item_type": ItemType.TASK,
                              "state": ItemState.DELIVERED, "eta": EtaStatus.DELIVERED, "next_step": check},
                             requested_by=requested_by, reviews=(review_key,))
        else:
            item = _change_item(number, title, owner, review_key, "change review", ItemType.TASK, route,
                                requested_by=requested_by)
            if item.state is ItemState.WORKING:
                item = _first_step(item, f"change:{merge}:{review_key}", list_records.WorkStep.PROVING, "change review")
        item = attach(item)
        _require_active_producers((item.producer,), members)
        if not preview:
            _reserve_number(store, number)
            _save(store, item)
        return ScannedListRow(route.keeper, item)


def add_change_item(title: str, *, owner: staff.StaffId, review_key: str, source: str,
                    requester: staff.StaffId | list_exchange.Nate = list_exchange.Nate.USER,
                    kind: ItemType = ItemType.TASK) -> str:
    """Create the item and its change review link in one List write. A new change to check is a Task."""
    members = staff.authority_snapshot()
    route = report_route(owner, members)
    requested_by = RequestedBy.NATE if requester is list_exchange.Nate.USER else filing_requester(requester, members)
    store = item_store(route.keeper)
    with _list_allocation(store):
        item = _change_item(store.next_number(), title, owner, review_key, source, kind, route, requested_by=requested_by)
        _require_active_producers((item.producer,), staff.authority_snapshot())
        with _assign_review_keys(store, item.id, item.reviews):
            _reserve_number(store, item.number)
            _save(store, step_events.created(item))
        return item.id


def review_reservation(
    path: Path, *, source_destinations: Iterable[list_destination.ListDestination] = (),
    current_links: Iterable[list_destination.ListDestination] = (),
) -> list_destination.ListDestination | NextNumber:
    """Resolve a saved reservation. Current links can only show a conflict."""
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if record_store.saved_path_exists(path):
            raise
        return NextNumber.AVAILABLE
    source_destinations = tuple(source_destinations)
    if re.fullmatch(r"[1-9][0-9]*", value):
        destination = _numeric_review_reservation(path, int(value), source_destinations)
    else:
        try:
            destination = list_destination.ListDestination.decode(value)
        except ValueError as error:
            raise ListError(f"{path}: invalid List reservation") from error
    current_links = (other for other in current_links if other.number == destination.number)
    if any(not same_destination(destination, other) for other in (*source_destinations, *current_links)):
        raise ListError(f"{path}: the List reservation conflicts with another destination")
    return destination


def _numeric_review_reservation(path: Path, number: int,
                                source_destinations: Iterable[list_destination.ListDestination]
                                ) -> list_destination.ListDestination:
    routed: list_destination.ListDestination | NextNumber = NextNumber.AVAILABLE
    route_path = path.with_name("list-filing.json")
    if record_store.saved_path_exists(route_path):
        match cast(object, json.loads(route_path.read_text(encoding="utf-8"))):
            case {"keeper": str(keeper)}:
                routed = list_destination.ListDestination(staff_id(keeper, "List producer"), number)
            case _:
                pass
    verified = unique_destinations(source_destinations)
    if len(verified) == 1 and verified[0].number == number:
        if isinstance(routed, list_destination.ListDestination) and same_destination(routed, verified[0]):
            return routed
        return verified[0]
    if verified:
        raise ListError(f"{path}: the List reservation conflicts with the saved source")
    if isinstance(routed, list_destination.ListDestination):
        return routed
    raise ListError(f"{path}: cannot verify the keeper for a numeric List reservation")


def confirm_question_destination(path: Path, destination: list_destination.ListDestination) -> None:
    _ = _save_review_reservation(path, destination)


def _save_review_reservation(path: Path, destination: list_destination.ListDestination) -> list_destination.ListDestination:
    payload = destination.encode() + "\n"
    if not record_store.saved_path_exists(path) or path.read_text(encoding="utf-8") != payload:
        write_text_atomic(path, payload, new_file_mode=0o600)
    return destination


def _review_source_rows(rows: tuple[ScannedListRow, ...], key: str) -> tuple[list_destination.ListDestination, ...]:
    if _moved_change_key(key):
        copies = [row for row in rows if key in row.item.record_details and has_report(row.item, ReportKind.CHANGE, key)]
        if len(copies) > 1:
            return (change_holder(copies, key).destination,)
    return unique_destinations(row.destination for row in rows if _review_source_matches(row.item, key)
                               or key in row.item.reviews)


def _changes_moved() -> bool:
    from scripts.production import item_changes
    return item_changes.moved()


def has_report(item: ListItem, kind: ReportKind, key: str) -> bool:
    """A publication and its validation can share an evidence key."""
    return any(report.kind is kind and report.evidence_key == key for report in list_records.item_reports(item))


def question_reports(item: ListItem) -> tuple[ListReport, ...]:
    """Ignore publications when testing whether a question can use this item."""
    reports = list_records.item_reports(item)
    if any(report.kind is ReportKind.CHANGE for report in reports) and _changes_moved():
        return tuple(report for report in reports if report.kind is not ReportKind.CHANGE)
    return reports


def _moved_change_key(key: str) -> bool:
    return (key.startswith("change/") or re.fullmatch(r"[^/]+/[CAD][0-9]+", key) is not None) and _changes_moved()


def _source_report_matches(item: ListItem, key: str) -> bool:
    if not isinstance(list_records.report_with_key(item, key), ListReport):
        return False
    if _moved_change_key(key):
        return has_report(item, ReportKind.CHANGE, key)
    return True


def _review_source_matches(item: ListItem, key: str) -> bool:
    return (original_question_link(item) == key
            or _source_report_matches(item, key))


def review_fallback_destination(key: str) -> list_destination.ListDestination | investigation.NoListDestination:
    """Check for a Review row before the caller saves a fallback under the List lock."""
    matches = _review_source_rows(list_records.scan_list_records(), key)
    if len(matches) > 1:
        raise ListError("The Review source has two List destinations.")
    return next(iter(matches)) if matches else investigation.NoListDestination.ABSENT


@dataclass(frozen=True)
class ReviewListUnit:
    """Read the current unit name from its fixed staff ID when the row saves."""

    id: staff.StaffId


def _review_unit_name(unit: ReviewListUnit, members: staff.StaffSnapshot) -> str:
    row = members.by_id(unit.id)
    return row.name if row is not None and base_kind(row.kind) == "unit" else ""


def _resolve_unit_change(changes: ItemChanges, members: staff.StaffSnapshot | None) -> ItemChanges:
    if not (value := changes.get("unit")):
        return changes
    try:
        identity = staff.native_id(value)
    except staff.StaffRefused:
        return changes
    unit = _review_unit_name(ReviewListUnit(identity), members if members is not None else staff.snapshot())
    return {**changes, "unit": unit} if unit else changes


def add_review_item(keeper: staff.StaffId, title: str, *, owner: staff.StaffId, producer: staff.StaffId,
                    unit: str | ReviewListUnit, words: str, evidence: str, review_key: str, source: str, reservation: Path,
                    item_type: ItemType) -> int:
    return file_review_item(keeper, title, owner=owner, producer=producer, unit=unit, words=words, evidence=evidence,
                            review_key=review_key, source=source, reservation=reservation, item_type=item_type).number


def file_review_item(keeper: staff.StaffId, title: str, *, owner: staff.StaffId, producer: staff.StaffId,
                     unit: str | ReviewListUnit, words: str, evidence: str, review_key: str, source: str,
                     reservation: Path, item_type: ItemType,
                     requested_by: ListRequester = RequestedBy.NATE) -> list_destination.ListDestination:
    """Reserve a number for this Review filing and publish its List row."""
    if review_key.startswith("investigation/"):
        try:
            record = investigation.list_evidence_record(review_key)
        except (FileNotFoundError, list_destination.InvestigationError):
            pass
        else:
            report_kind = investigation_report_kind(record)
            if isinstance(report_kind, ReportKind):
                path = investigation.review_record_path(record.owner, record.id)
                def finish_report(current: investigation.Investigation) -> list_destination.ListDestination:
                    report = report_from_investigation(current, report_kind, review_key)
                    unit_name = _review_unit_name(unit, staff.authority_snapshot()) if isinstance(unit, ReviewListUnit) else unit
                    return file_report(keeper, report, current.title, owner=owner, producer=producer, unit=unit_name,
                                       source=source, reservation=reservation, requested_by=requested_by)

                record = investigation.file_on_list(path, finish_report)
                assert isinstance(record.list_destination, list_destination.ListDestination)
                return record.list_destination
    store = item_store(keeper)
    with record_store.list_destination_lock():
        rows = list_records.scan_list_records()
        matches = _review_source_rows(rows, review_key)
        verified = tuple(row.destination for row in rows if _review_source_matches(row.item, review_key))
        reserved = review_reservation(reservation, source_destinations=verified, current_links=matches)
        if isinstance(reserved, NextNumber) and not verified:
            if any(list_folder_identity(match.keeper) != list_folder_identity(keeper) for match in matches):
                raise ListError("The Review link conflicts with the saved List route.")
            matches = tuple(list_destination.ListDestination(keeper, match.number) for match in matches)
        destinations = unique_destinations((reserved,) if isinstance(reserved, list_destination.ListDestination)
                                           else matches)
        if len(destinations) > 1:
            raise ListError("The Review source has two List destinations.")
        if destinations:
            destination, = destinations
            keeper = destination.keeper
            store = item_store(destination.keeper)
            identity = f"L{destination.number}"
            if record_store.saved_path_exists(store.path(identity)):
                item = list_records.load(destination.keeper, identity)
                if review_key not in item.reviews and not _review_source_matches(item, review_key):
                    raise ListError(f"{identity}: the Review reservation names a different item")
                destination = _save_review_reservation(reservation, destination)
                sync_folder(store.folder())
                return destination
            reserved = destination
        lock = _list_allocation(store) if isinstance(reserved, NextNumber) else store.locked()
        with lock:
            destination = (list_destination.ListDestination(keeper, store.next_number())
                           if isinstance(reserved, NextNumber) else reserved)
            unit_name = _review_unit_name(unit, staff.authority_snapshot()) if isinstance(unit, ReviewListUnit) else unit
            item = _new_item(destination.number, title, owner, keeper, source,
                             {"producer": producer, "unit": unit_name, "latest_status": words, "evidence": evidence,
                              "item_type": item_type}, reviews=(review_key,), requested_by=requested_by)
            item = _initial_design(store, item, _mockup_choice(words))
            _require_active_producers((item.producer,), staff.authority_snapshot())
            if isinstance(reserved, NextNumber):
                _reserve_number(store, destination.number)
            destination = _save_review_reservation(reservation, destination)
            with _assign_review_keys(store, item.id, item.reviews, rows):
                _save(store, item)
            return destination


class QuestionFiling(Enum):
    LIVE = "file a current question"
    HISTORY = "migrate a question"
    INVESTIGATION_MOVE = "keep an unread Review answer"


class QuestionMove(Enum):
    FILE = "file"
    NATE_ANSWER = "nate answers"
    WITHDRAW = "withdraw"
    REPLY = "receive a reply"
    FOLLOW_UP = "ask a follow-up"
    READ = "mark read"
    REOPEN = "reopen"
    CLOSE = "close"
    CLOSE_WITHOUT_ANSWER = "close without Nate's answer"
    MAKE_WORK_ITEM = "make it a work item"
    TURN_INTO = "turn into"
    OTHER = "ordinary item action"


type QuestionTransition = tuple[QuestionItemKind, ItemState, QuestionMove, ItemState]

_QUESTION_TRANSITIONS: frozenset[QuestionTransition] = frozenset({
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.NATE_ANSWER, ItemState.WORKING),
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.WITHDRAW, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.WORKING, QuestionMove.WITHDRAW, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.CLOSE, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.WORKING, QuestionMove.CLOSE, ItemState.CLOSED),
    *((QuestionItemKind.TO_NATE, state, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED) for state in ItemState),
    *((kind, ItemState.ANSWERED, QuestionMove.READ, ItemState.WORKING) for kind in QuestionItemKind),
    # List 2495: Mark read on the last open answer ends the question.
    (QuestionItemKind.TO_NATE, ItemState.ANSWERED, QuestionMove.READ, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.CLOSED, QuestionMove.REOPEN, ItemState.NEW),
    (QuestionItemKind.TO_NATE, ItemState.CLOSED, QuestionMove.REOPEN, ItemState.WORKING),
    (QuestionItemKind.TO_NATE, ItemState.CLOSED, QuestionMove.REOPEN, ItemState.ANSWERED),
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.FOLLOW_UP, ItemState.WORKING),
    (QuestionItemKind.FROM_NATE, ItemState.ANSWERED, QuestionMove.READ, ItemState.CLOSED),
    *((kind, ItemState.CLOSED, QuestionMove.REPLY, ItemState.ANSWERED) for kind in QuestionItemKind),
    (QuestionItemKind.FROM_NATE, ItemState.CLOSED, QuestionMove.FILE, ItemState.ANSWERED),
    *((kind, ItemState.WORKING, QuestionMove.REPLY, ItemState.ANSWERED) for kind in QuestionItemKind),
    *((kind, ItemState.ANSWERED, QuestionMove.FOLLOW_UP, ItemState.WORKING) for kind in QuestionItemKind),
    *((kind, state, QuestionMove.TURN_INTO, target) for kind in QuestionItemKind
      for state in ItemState for target in (ItemState.NEW, ItemState.WORKING)),
    *((kind, state, QuestionMove.MAKE_WORK_ITEM, ItemState.WORKING) for kind in QuestionItemKind
      for state in (ItemState.NEW, ItemState.ANSWERED, ItemState.DELIVERED, ItemState.CLOSED)),
    *((QuestionItemKind.TO_NATE, state, QuestionMove.FILE, target)
      for state in (ItemState.NEW, ItemState.WORKING, ItemState.ANSWERED)
      for target in (ItemState.NEW, ItemState.WORKING, ItemState.CLOSED)),
    *((QuestionItemKind.FROM_NATE, state, QuestionMove.FILE, target)
      for state in (ItemState.NEW, ItemState.WORKING, ItemState.ANSWERED)
      for target in (ItemState.WORKING, ItemState.ANSWERED, ItemState.CLOSED)),
})

_QUESTION_CLOSE_REFUSAL = "Only the asker can close this question."


def _require_question_move(item: ListItem, move: QuestionMove, state: ItemState, *,
                           working_prompt: bool = False) -> None:
    if state is ItemState.ANSWERED and state is not item.state and not is_question_type(item):
        raise ListError("Only a question can be Answered.")
    if (isinstance(kind := item.question_kind, QuestionItemKind) and state is not item.state
            and (kind, item.state, move, state) not in _QUESTION_TRANSITIONS):
        raise ListError("Close a question only from New or Working state." if move is QuestionMove.CLOSE
                        else "You cannot set a question's state directly.")
    if (move in (QuestionMove.CLOSE, QuestionMove.CLOSE_WITHOUT_ANSWER)
            and ItemMark.NEEDS_ME in item.marks and is_question_type(item)
            and not (move is QuestionMove.CLOSE_WITHOUT_ANSWER and is_refusal_question(item))
            and (item.question_kind, item.state) != (QuestionItemKind.TO_NATE, ItemState.NEW)
            and not working_prompt):
        raise ListError("Clear the Needs me mark before you close this question.")


def _move_question(item: ListItem, move: QuestionMove, state: ItemState, moment: datetime,
                   source: str, *, closing_words: str = "Question closed.") -> ListItem:
    _require_question_move(item, move, state)
    if state is item.state:
        return item
    before = item
    replies_unread = move is not QuestionMove.READ and bool(unread_answer_ids(item))
    if state is ItemState.CLOSED:
        event = FieldChange("Closed", {"closing_words": closing_words})
        item = replace(item, state=state, closed=moment, closing_words=closing_words, closed_by=source,
                       unread_since=item.unread_since if replies_unread else NoTimestamp.UNSET,
                       parked_until=NoTimestamp.UNSET)
        item = _close_conversation(item)
    else:
        event = FieldChange("Updated", {"state": state})
        unread = (moment if state is ItemState.ANSWERED
                  and not isinstance(item.unread_since, datetime) else item.unread_since)
        if state is ItemState.WORKING and not replies_unread:
            unread = NoTimestamp.UNSET
        item = replace(item, state=state, closed=NoTimestamp.UNSET, closing_words="", closed_by="", unread_since=unread)
        item = _with_working_eta(item)
    event = replace(event, fields={**event.fields, **_mark_log_fields(before, item)})
    return replace(item, updated=max(moment, item.updated), log=(*item.log, ItemChange(moment, event, source)))


def _close_conversation(item: ListItem) -> ListItem:
    """Close the conversation and cancel its open questions. A question on an open change still waits for its answer."""
    from scripts.production import item_changes
    conversation = item.conversation
    if conversation is None or conversation.turn is list_exchange.ConversationTurn.CLOSED:
        return item
    replies = conversation.replies()
    waiting = {message.id for _, message in item_changes.waiting_questions(item)}
    cancelled = frozenset(message.id for message in conversation.messages
                          if message.recipient is not None and message.id not in replies and message.id not in waiting)
    return replace(item, conversation=replace(conversation, turn=conversation.next_turn(end=True),
                                               cancelled=conversation.cancelled | cancelled))


def _unread_exchange(exchange: list_exchange.Exchange) -> bool:
    return isinstance(exchange.answer, list_exchange.ExchangeAnswer) and exchange.answer.read is list_exchange.AnswerRead.UNREAD


def _native_prompt[Prompt: list_exchange.Exchange](exchanges: Sequence[Prompt]) -> Prompt:
    for exchange in reversed(exchanges):
        if is_refusal_reopening(exchange):
            return exchange
    return next((exchange for exchange in exchanges if exchange.direction is list_exchange.Direction.QUESTION_TO_NATE),
                exchanges[0])


def question_filing_source(exchanges: Sequence[list_exchange.FiledExchange]) -> str:
    asker = _native_prompt(exchanges).asker
    return PAGE_SOURCE if asker is list_exchange.Nate.USER else asker


def is_refusal_reopening(exchange: list_exchange.Exchange) -> bool:
    """Identify a new opening on a saved refusal question."""
    return (exchange.source is list_exchange.Source.STAFF_QUESTION
            and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
            and exchange.exchange_id.startswith("refusal:"))


def _refusal_prompt(item: ListItem) -> tuple[str, str] | None:
    native = question_item_exchanges(item)
    if item.question_kind is not QuestionItemKind.TO_NATE or not native:
        return None
    prompt = _native_prompt(native)
    if item.question_registration:
        fields = update_registration.read_question_metadata(item.id, item.question_registration).fields
        if "permission_refusals" not in fields:
            return None
    elif not update_registration.is_refusal_question_file(prompt.source_key.rsplit("/", 1)[-1]):
        return None
    return prompt.source_key, prompt.exchange_id


def is_refusal_question(item: ListItem) -> bool:
    """Identify a Studio refusal from its saved List prompt."""
    return _refusal_prompt(item) is not None


def refusal_studio_item(record: update_registration.QuestionRecord, *, sources: list[Path] | None = None,
                        require_receipt: bool = True) -> tuple[list_destination.ListDestination, ListItem] | None:
    """Find the Studio item and check its filing receipt."""
    key = update_registration.staff_question_source_key(record)
    route = exchange_reservation(key)
    if not isinstance(route, ExchangeDestination):
        return None
    destination = route.destination
    identity = f"L{destination.number}"
    path = folder(destination.keeper) / f"{identity}.md"
    if sources is not None:
        sources.append(path)
    if not record_store.saved_path_exists(path):
        return None
    item = list_records.load(destination.keeper, identity, sources=sources)
    exchanges = frozenset(exchange for exchange in item.filed_exchanges if exchange.source_key == key)
    if not exchanges or (require_receipt and confirmed_exchanges(key, destination, exchanges, sources=sources) != exchanges):
        return None
    return destination, item


def refusal_needs_filing(record: update_registration.QuestionRecord) -> bool:
    """Check for a missing or unfinished Studio filing."""
    if "permission_refusals" not in record.item:
        return False
    if record.status == "open":
        return refusal_studio_item(record) is None
    if record.item.get("closed_by") not in (PAGE_SOURCE, list_exchange.Nate.USER):
        return False
    linked = refusal_studio_item(record, require_receipt=False)
    if linked is None:
        return False
    destination, item = linked
    key = update_registration.staff_question_source_key(record)
    episode = update_registration.staff_question_exchange_id(record.item)
    prompt = next((exchange for exchange in item.filed_exchanges
                   if exchange.source_key == key and exchange.exchange_id == episode
                   and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE), None)
    return prompt is not None and (prompt.answer is list_exchange.QuestionWithoutAnswer.OPEN
                                   or not confirmed_exchanges(key, destination, (prompt,)))


def refusal_still_open_in_studio(record: update_registration.QuestionRecord) -> bool:
    """Find a resumed refusal that still has an open Studio prompt."""
    saved = refusal_studio_item(record, require_receipt=False)
    return saved is not None and has_open_question_to_nate(saved[1])


def _read_list_question_source(owner: staff.StaffId, filename: str, members: staff.StaffSnapshot
                               ) -> update_registration.QuestionRecord | update_registration.MissingStaffQuestion:
    try:
        # TEMPORARY: removed in List 2973 phase 4
        return update_registration.read_filed_staff_question(owner, filename, members)
    except FileNotFoundError:
        return update_registration.MissingStaffQuestion.ABSENT
    except (OSError, ValueError, update_registration.RegistrationFailure) as error:
        raise ListError(f"Cannot read the source question. {error}") from error


_held_start_notices: ContextVar[list[tuple[staff.StaffId, str, PageFeedback]] | None] = ContextVar(
    "held start notices", default=None)


@contextmanager
def start_notices_after_locks() -> Generator[None]:
    """Send the start notices of an edit after it releases its locks.

    Each notice is saved with its start. If the process stops before the send, the saved notice goes out later.
    """
    if _held_start_notices.get() is not None:
        yield
        return
    held: list[tuple[staff.StaffId, str, PageFeedback]] = []
    token = _held_start_notices.set(held)
    try:
        yield
    finally:
        _held_start_notices.reset(token)
        for keeper, identity, notice in held:
            try:
                deliver_start_notice(keeper, identity, notice)
            except (OSError, ListError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
                details = " ".join(str(error).splitlines())
                print(f"the_list: Cannot send the start notice of {identity}. {details}", file=sys.stderr)


def _linked_change_locks() -> AbstractContextManager[object]:
    """Take the locks of the Changes in the order of a page action, before a question owner lock.

    A close saves the verdicts of the Changes that the item has at the write. A writer can link one before that.
    """
    from scripts.production import change_review, change_routing

    root = change_routing.review_root()
    root.mkdir(parents=True, exist_ok=True)
    return change_review.linked_answer_read_lock(root)


@contextmanager
def _studio_refusal(keeper: staff.StaffId, identity: str, enabled: bool, *,
                    close_moved: bool = False, allow_unreadable: bool = False
                    ) -> Generator[update_registration.QuestionRecord | None]:
    prompt = _refusal_prompt(list_records.load(keeper, identity)) if enabled else None
    if prompt is None:
        yield None
        return
    key, episode = prompt
    _, owner_text, filename = key.split("/", 2)
    owner = staff_id(owner_text, "question owner")
    with _linked_change_locks(), update_registration.wrap_question_locks(owner):
        members = staff.snapshot()
        try:
            record = _read_list_question_source(owner, filename, members)
        except ListError as error:
            if not allow_unreadable:
                raise
            print(f"Studio close {identity}: {error}", file=sys.stderr)
            yield None
            return
        if (not isinstance(record, update_registration.QuestionRecord)
                or "permission_refusals" not in record.item or record.status != "open"
                or update_registration.staff_question_exchange_id(record.item) != episode):
            yield None
            return
        linked = refusal_studio_item(record, require_receipt=False)
        at_item = (linked is not None and same_destination(linked[0], list_destination.ListDestination(keeper, linked[1].number))
                   and linked[1].id == identity and _refusal_prompt(linked[1]) == prompt)
        if not at_item and not close_moved:
            yield None
            return
        if at_item and update_registration.list_question_path(record.path):
            # The List close already changes the conversation on this record.
            yield None
            return
        yield record
        if at_item:
            update_registration.file_studio_refusal_end(record, members)


@start_notices_after_locks()
def close_refusal_from_for_you(owner: staff.StaffId, filename: str, episode: str) -> None:
    """Close the refusal shown on the card and its Studio item if it has one."""
    def read_refusal() -> update_registration.QuestionRecord:
        record = _read_list_question_source(owner, filename, staff.snapshot())
        if (not isinstance(record, update_registration.QuestionRecord) or "permission_refusals" not in record.item
                or update_registration.staff_question_exchange_id(record.item) != episode):
            raise ActionChanged("The refusal question changed. Refresh For you.")
        return record

    before = read_refusal()
    saved = refusal_studio_item(before, require_receipt=False) if before.status != "closed" else None
    destination = saved[0] if saved is not None else None
    guarded = open_question_ids(saved[1]) if saved is not None else frozenset[str]()
    with ExitStack() as locks:
        if saved is not None:
            path = item_store(saved[0].keeper).path(saved[1].id)
            _ = locks.enter_context(_question_locks(path, guarded))
            _ = locks.enter_context(_linked_change_locks())
        _ = locks.enter_context(update_registration.wrap_question_locks(owner))
        record = read_refusal()
        if record.status == "closed":
            return
        current = refusal_studio_item(record, require_receipt=False)
        if (current[0] if current is not None else None) != destination:
            raise ActionChanged("The refusal question changed. Refresh For you.")
        prompt = (update_registration.staff_question_source_key(record), episode)
        if current is not None and current[1].state is not ItemState.CLOSED and _refusal_prompt(current[1]) == prompt:
            _ = close(current[0].keeper, current[1].id, "Closed in For you.", source=PAGE_SOURCE, guarded=guarded)
            return
        try:
            with update_registration.save_studio_refusal_end(record, now(), PAGE_SOURCE):
                pass
        except update_registration.RegistrationFailure as error:
            raise ListError(str(error)) from error


_NO_ACKNOWLEDGED_EXCHANGES: frozenset[ReturnedAnswerId] = frozenset()


def question_filing_state(exchanges: Sequence[list_exchange.Exchange], filing: QuestionFiling, *, model: list_settings.Model,
                          acknowledged: frozenset[ReturnedAnswerId] = _NO_ACKNOWLEDGED_EXCHANGES) -> ItemState:
    """Use the same native question state for a save and a preview."""
    prompt = _native_prompt(exchanges)
    historical = filing is QuestionFiling.HISTORY
    if native_question_kind(prompt) is QuestionItemKind.TO_NATE:
        if prompt.answer is list_exchange.QuestionWithoutAnswer.OPEN:
            return ItemState.WORKING if model is list_settings.Model.NEW else ItemState.NEW
        if historical:
            return ItemState.CLOSED
        if prompt.answer is list_exchange.QuestionWithoutAnswer.CLOSED:
            # A follow-up that waits for its answer keeps the closed question open.
            pending = any(exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN for exchange in exchanges)
            return ItemState.WORKING if pending else ItemState.CLOSED
        return ItemState.WORKING
    if any(_unread_exchange(exchange) and ReturnedAnswerId(exchange.source_key, exchange.exchange_id) not in acknowledged
           for exchange in exchanges):
        return ItemState.ANSWERED
    pending = any(exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN for exchange in exchanges)
    return ItemState.WORKING if pending and not historical else ItemState.CLOSED


def _acknowledged_replies(item: ListItem) -> frozenset[UnreadAnswerId]:
    replies = {content.question_id if isinstance(content, QuestionAnswered) else content.identity
               for entry in item.log if isinstance(content := entry.what, (QuestionAnswered, ReturnedAnswer))}
    return frozenset(replies - unread_answer_ids(item))


def _bind_question_origin(item: ListItem, origin: NativeQuestionItem,
                          acknowledged: frozenset[UnreadAnswerId]) -> ListItem:
    return replace(item, native_question=origin, legacy_read_replies=acknowledged,
                   keyless_question_kind=NoQuestionItem.ORDINARY)


def _file_question_kind(item: ListItem, before: ListItem, filing: QuestionFiling,
                        origin: NativeQuestionItem | NoQuestionItem, *, model: list_settings.Model,
                        closing_source: str = "the List") -> ListItem:
    if not isinstance(origin, NativeQuestionItem) or work_type(item):
        return item
    marks = _acknowledged_replies(before)
    item = _bind_question_origin(item, origin, marks)
    exchanges = question_item_exchanges(item)
    before_exchanges = question_item_exchanges(replace(before, native_question=origin))
    historical = filing is QuestionFiling.HISTORY or bool(
        before_exchanges and isinstance(_native_prompt(before_exchanges).answer, list_exchange.ExchangeAnswer))
    mode = QuestionFiling.HISTORY if historical else filing
    acknowledged = frozenset(mark for mark in marks if isinstance(mark, ReturnedAnswerId))
    state = question_filing_state(exchanges, mode, model=model, acknowledged=acknowledged)
    if item.state is ItemState.CLOSED and state is not ItemState.ANSWERED:
        return item
    words = ("Closed when questions became items" if historical and origin.kind is QuestionItemKind.TO_NATE
             else "Question closed.")
    moment = now()
    waiting = (origin.kind is QuestionItemKind.TO_NATE
               and _native_prompt(exchanges).answer is list_exchange.QuestionWithoutAnswer.OPEN)
    target = item.state if model is list_settings.Model.OLD and waiting and item.state in MARKABLE_STATES else state
    source = closing_source if target is ItemState.CLOSED else question_filing_source(exchanges)
    item = _move_question(item, QuestionMove.FILE, target, moment, source, closing_words=words)
    if waiting:
        return _record_marks(item, item.marks | {ItemMark.NEEDS_ME}, moment, source)
    return item


def project_question_migration(item: ListItem, exchanges: tuple[list_exchange.FiledExchange, ...] = (), *,
                               model: list_settings.Model,
                               submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY
                               ) -> ListItem:
    """Project the question migration without saving it."""
    if exchanges:
        item = _with_filed_exchanges(item, exchanges, QuestionFiling.HISTORY, submission_question, model=model)
    origin = item.native_question
    if origin is NoQuestionItem.ORDINARY:
        if (isinstance(submission_question, NativeQuestionItem) and item.keyless_question_kind is NoQuestionItem.ORDINARY
                and not question_reports(item)
                and submission_question in list_records.native_question_origins(item.filed_exchanges)):
            return _file_question_kind(item, item, QuestionFiling.HISTORY, submission_question, model=model)
        return item
    if work_type(item):
        return item
    if model is list_settings.Model.NEW and item.state is ItemState.NEW and waits_for_nate_answer(item):
        return _file_question_kind(item, item, QuestionFiling.HISTORY, origin, model=model)
    if (origin.kind is QuestionItemKind.FROM_NATE and item.state is ItemState.CLOSED
            and any(isinstance(answer, str) or answer.source_key == origin.source_key for answer in unread_answer_ids(item))):
        return _move_question(item, QuestionMove.FILE, ItemState.ANSWERED, now(), PAGE_SOURCE)
    return item


def _with_filed_exchanges(item: ListItem, exchanges: tuple[list_exchange.FiledExchange, ...],
                          filing: QuestionFiling,
                          submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY, *,
                          model: list_settings.Model, closing_source: str = "the List") -> ListItem:
    saved = {(exchange.source_key, exchange.exchange_id): exchange for exchange in item.filed_exchanges}
    returns: list[ItemChange] = []
    ends_wait = False
    received_native_reply = False
    for exchange in exchanges:
        key = (exchange.source_key, exchange.exchange_id)
        previous = saved.get(key)
        current = previous.updated(exchange) if previous is not None else exchange
        saved[key] = current
        answer = current.answer
        if (current.direction is list_exchange.Direction.QUESTION_TO_NATE and previous is not None
                and previous.answer is list_exchange.QuestionWithoutAnswer.OPEN
                and answer is not list_exchange.QuestionWithoutAnswer.OPEN):
            ends_wait = True
        if (current.source in (list_exchange.Source.SCOPED_REPLY, list_exchange.Source.STAFF_QUESTION)
                and current.direction is list_exchange.Direction.ANSWER_TO_NATE
                and isinstance(answer, list_exchange.ExchangeAnswer)
                and (previous is None or isinstance(previous.answer, list_exchange.QuestionWithoutAnswer))):
            if (current.source is list_exchange.Source.STAFF_QUESTION
                    and isinstance(origin := item.native_question, NativeQuestionItem)
                    and origin.source_key == current.source_key
                    and (previous is not None and previous.answer is list_exchange.QuestionWithoutAnswer.OPEN
                         or filing is QuestionFiling.LIVE and answer.read in (
                             list_exchange.AnswerRead.UNREAD, list_exchange.AnswerRead.UNKNOWN))):
                received_native_reply = True
            if (item.question_registration and item.conversation is not None
                    and any(reply.words == answer.text and reply.time == answer.time
                            for reply in item.conversation.replies().values())):
                continue
            # The Works verdict at close cannot acknowledge a later reply to a linked change.
            if not isinstance(answer.time, datetime):
                continue
            late_reply = (filing is QuestionFiling.LIVE and current.source is list_exchange.Source.SCOPED_REPLY
                          and current.source_key in item.reviews and change_keys.split_row_key(current.source_key) is not None
                          and isinstance(item.closed, datetime) and answer.time > item.closed)
            if answer.read is list_exchange.AnswerRead.UNREAD or late_reply:
                author = current.answerer
                source = author.name if isinstance(author, list_exchange.RecordedAnswerer) else author
                returns.append(ItemChange(answer.time, ReturnedAnswer(ReturnedAnswerId(*key), answer.text), source))
    changed = replace(item, filed_exchanges=tuple(saved.values()))
    if returns:
        returns.sort(key=lambda entry: entry.time)
        latest = returns[-1].time
        unread_since = max(item.unread_since, latest) if isinstance(item.unread_since, datetime) else latest
        if filing is QuestionFiling.INVESTIGATION_MOVE and item.state is ItemState.CLOSED:
            # A Closed item uses the time of the last log reply. Earlier unread replies stay in the log.
            unread_since = latest
        changed = replace(changed, log=(*item.log, *returns), updated=max(item.updated, latest), unread_since=unread_since)
    if filing is QuestionFiling.INVESTIGATION_MOVE:
        return changed
    studio_refusal_close = closing_source == PAGE_SOURCE and any(
            _is_closed_staff_prompt(exchange)
            and update_registration.is_refusal_question_file(exchange.source_key.rsplit("/", 1)[-1])
            for exchange in exchanges) and not has_open_question_to_nate(changed)
    if studio_refusal_close and ends_wait:
        changed = _record_marks(changed, changed.marks - {ItemMark.NEEDS_ME}, now(), PAGE_SOURCE)
    origin = item.native_question
    if not is_question_type(item) and (work_type(item) or not isinstance(submission_question, NativeQuestionItem)):
        marks = changed.marks
        if changed.state in MARKABLE_STATES:
            if has_open_question_to_nate(changed):
                marks |= {ItemMark.NEEDS_ME}
            elif ends_wait:
                marks -= {ItemMark.NEEDS_ME}
            if returns:
                marks |= {ItemMark.NEW_ANSWER}
        return _record_marks(changed, marks, now(), PAGE_SOURCE) if marks != changed.marks else changed
    if origin is NoQuestionItem.ORDINARY:
        return _file_question_kind(changed, item, filing, submission_question, model=model,
                                   closing_source=closing_source)
    if work_type(item):
        return changed
    native = question_item_exchanges(changed)
    if not any(exchange.source_key == origin.source_key for exchange in exchanges):
        return changed
    if origin.kind is QuestionItemKind.TO_NATE:
        prompt = _native_prompt(native)
        if (is_refusal_reopening(prompt) and prompt.answer is list_exchange.QuestionWithoutAnswer.OPEN
                and not any(previous.exchange_id == prompt.exchange_id for previous in question_item_exchanges(item))):
            moment = now()
            move = QuestionMove.REOPEN if changed.state is ItemState.CLOSED else QuestionMove.FILE
            state = question_filing_state(native, filing, model=model)
            source = question_filing_source(native)
            changed = _move_question(changed, move, state, moment, source)
            return _record_marks(changed, changed.marks | {ItemMark.NEEDS_ME}, moment, source)
        if _waits_for_question_followup(changed):
            if (changed.state is ItemState.ANSWERED
                    or changed.state is ItemState.NEW and is_refusal_reopening(prompt)):
                return _move_question(changed, QuestionMove.FOLLOW_UP, ItemState.WORKING, now(), PAGE_SOURCE)
            return changed
        if model is list_settings.Model.NEW and waits_for_nate_answer(changed) and not _waits_for_question_followup(item):
            if item.state is ItemState.NEW:
                return _file_question_kind(changed, item, filing, origin, model=model)
            return changed
        if (received_native_reply or returns) and item.state is ItemState.WORKING:
            moment = now()
            changed = _record_marks(changed, changed.marks - {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
            return _move_question(changed, QuestionMove.REPLY, ItemState.ANSWERED, moment, PAGE_SOURCE)
    if ItemMark.NEEDS_ME in changed.marks:
        answer = _native_prompt(native).answer
        if isinstance(answer, list_exchange.ExchangeAnswer):
            moment = now()
            changed = _record_marks(changed, changed.marks - {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
            moved = _move_question(changed, QuestionMove.NATE_ANSWER, ItemState.WORKING, moment, PAGE_SOURCE)
            if unread_answer_ids(moved):
                return moved
            return _record_cleared_question_updates(item, _clear_unread(moved), moment)
        if (answer is list_exchange.QuestionWithoutAnswer.CLOSED and not studio_refusal_close
                and not _reopened_closed_question(item)):
            return _move_question(changed, QuestionMove.WITHDRAW, ItemState.CLOSED, now(), closing_source)
    # A question that nate closed on a refusal card stays Closed.
    if returns and (item.state is ItemState.WORKING or item.state is ItemState.CLOSED and (
            origin.kind is QuestionItemKind.FROM_NATE
            or not studio_refusal_close and unread_answer_ids(changed) - unread_answer_ids(item))):
        return _move_question(changed, QuestionMove.REPLY, ItemState.ANSWERED, now(), PAGE_SOURCE)
    if not studio_refusal_close and closed_question_left_working(changed):
        return _move_question(changed, QuestionMove.FILE, ItemState.CLOSED, now(), closing_source)
    return changed


def _reopened_closed_question(item: ListItem) -> bool:
    if item.question_kind is not QuestionItemKind.TO_NATE or item.state is ItemState.CLOSED:
        return False
    native = question_item_exchanges(item)
    return bool(native) and _native_prompt(native).answer is list_exchange.QuestionWithoutAnswer.CLOSED and any(
        isinstance(change.what, Reopened) for change in item.log)


def closed_question_left_working(item: ListItem) -> bool:
    """Find a Working question that still needs its source close applied.

    Preserve a reopen, a pending ask, and a recorded reply on the List.
    """
    if (item.state is not ItemState.WORKING or item.question_kind is not QuestionItemKind.TO_NATE
            or _reopened_closed_question(item) or item.questions
            or any(isinstance(change.what, ReturnedAnswer) for change in item.log)):
        return False
    native = question_item_exchanges(item)
    return (bool(native) and _native_prompt(native).answer is list_exchange.QuestionWithoutAnswer.CLOSED
            and not any(exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN for exchange in native))


@dataclass(frozen=True)
class ExchangeDestination:
    destination: list_destination.ListDestination
    reserved_new_item: bool


def _exchange_reservation(path: Path) -> ExchangeDestination | NextNumber:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if record_store.saved_path_exists(path):
            raise
        return NextNumber.AVAILABLE
    mode, separator, location = value.partition(" ")
    keeper, list_prefix, number = location.partition("/L")
    if not separator or mode not in ("new", "linked") or not list_prefix or not re.fullmatch(r"[1-9][0-9]*", number):
        raise ListError(f"{path}: invalid exchange reservation")
    return ExchangeDestination(list_destination.ListDestination(staff_id(keeper, "List producer"), int(number)), mode == "new")


def _save_exchange_reservation(path: Path, destination: list_destination.ListDestination, mode: Literal["new", "linked"]) -> None:
    write_text_atomic(path, f"{mode} {destination.keeper}/L{destination.number}\n", new_file_mode=0o600)


def _exchange_path(key: str) -> Path:
    return record_store.state_root() / ".list-exchanges" / hashlib.sha256(key.encode()).hexdigest()


def _exchange_read_path(key: str) -> Path:
    return record_store.list_root() / ".list-exchanges" / hashlib.sha256(key.encode()).hexdigest()


def exchange_reservation(key: str) -> ExchangeDestination | NextNumber:
    reservation = _exchange_read_path(key)
    journal = reservation.parent.parent / ".list-exchange-allocation"
    allocation = _read_exchange_allocation(journal)
    if isinstance(allocation, ExchangeAllocation) and allocation.digest == reservation.name:
        return ExchangeDestination(_allocated_destination(allocation, reservation), True)
    return _exchange_reservation(reservation)


def exchange_filing_started(key: str) -> bool:
    """Check for changes or receipts from an earlier List filing."""
    path = _exchange_read_path(key)
    return any(record_store.saved_path_exists(path.with_suffix(suffix)) for suffix in (".pending", ".saved"))


@dataclass(frozen=True)
class LockedExchangeSource:
    key: str
    reservation: Path


@contextmanager
def lock_exchange_source(key: str) -> Generator[LockedExchangeSource]:
    reservation = _exchange_path(key)
    reservation.parent.mkdir(parents=True, exist_ok=True)
    with after_locks.lock_scope(), exclusive(reservation.with_suffix(".lock")), record_store.list_destination_lock():
        yield LockedExchangeSource(key, reservation)


def _read_pending_exchanges(reservation: Path) -> tuple[list_exchange.FiledExchange, ...]:
    path = reservation.with_suffix(".pending")
    try:
        return list_exchange.decode(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if record_store.saved_path_exists(path):
            raise
        return ()


def pending_exchanges(key: str, *, sources: list[Path] | None = None) -> tuple[list_exchange.FiledExchange, ...]:
    reservation = _exchange_read_path(key)
    if sources is not None:
        sources.append(reservation.with_suffix(".pending"))
    return _read_pending_exchanges(reservation)


def exchange_history(key: str) -> tuple[list_exchange.FiledExchange, ...]:
    """Read the destination row and any changes that still need a receipt."""
    reservation = _exchange_read_path(key)
    destination = _exchange_reservation(reservation)
    saved: tuple[list_exchange.FiledExchange, ...] = ()
    if isinstance(destination, ExchangeDestination):
        keeper, identity = destination.destination.keeper, f"L{destination.destination.number}"
        path = item_store(keeper).path(identity)
        if record_store.saved_path_exists(path):
            row = list_records.load(keeper, identity)
            saved = tuple(exchange for exchange in row.filed_exchanges if exchange.source_key == key)
    return combine_exchange_history(saved, _read_pending_exchanges(reservation))


def combine_exchange_history(saved: tuple[list_exchange.FiledExchange, ...],
                             pending: tuple[list_exchange.FiledExchange, ...]) -> tuple[list_exchange.FiledExchange, ...]:
    history = {exchange.exchange_id: exchange for exchange in saved}
    for exchange in pending:
        previous = history.get(exchange.exchange_id)
        history[exchange.exchange_id] = previous.updated(exchange) if previous is not None else exchange
    return tuple(history.values())


def _exchange_digest(exchange: list_exchange.FiledExchange) -> str:
    return hashlib.sha256(list_exchange.encode((exchange,)).encode()).hexdigest()


def _exchange_receipt_line(destination: list_destination.ListDestination, exchange: list_exchange.FiledExchange) -> str:
    return f"{destination.keeper}/L{destination.number} {_exchange_digest(exchange)}"


def _exchange_receipts(key: str, sources: list[Path] | None = None) -> tuple[tuple[list_destination.ListDestination, str], ...]:
    path = _exchange_read_path(key)
    return _read_exchange_receipts(path.with_suffix(".saved"), sources)


def _read_exchange_receipts(path: Path, sources: list[Path] | None = None
                            ) -> tuple[tuple[list_destination.ListDestination, str], ...]:
    if sources is not None:
        sources.append(path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if record_store.saved_path_exists(path):
            raise
        return ()
    receipts: list[tuple[list_destination.ListDestination, str]] = []
    for line in lines:
        match = re.fullmatch(r"([^ /]+)/L([1-9][0-9]*) ([a-f0-9]{64})", line)
        if match is not None:
            keeper, number, digest = match.groups()
            if keeper in (".", ".."):
                continue
            destination = list_destination.ListDestination(staff.StaffId(keeper), int(number))
            if sources is not None:
                sources.append(folder(destination.keeper))
            receipts.append((destination, digest))
    return tuple(receipts)


def confirmed_exchanges(key: str, destination: list_destination.ListDestination,
                        exchanges: Iterable[list_exchange.FiledExchange],
                        *, sources: list[Path] | None = None) -> frozenset[list_exchange.FiledExchange]:
    receipts = _exchange_receipts(key, sources)
    if not receipts:
        return frozenset()
    target = destination_key(destination)
    digests = {digest for saved, digest in receipts if destination_key(saved) == target}
    return frozenset(exchange for exchange in exchanges if _exchange_digest(exchange) in digests)


@dataclass(frozen=True)
class ExchangeAllocation:
    digest: str
    destination: list_destination.ListDestination


def _read_exchange_allocation(journal: Path) -> ExchangeAllocation | NextNumber:
    try:
        value = journal.read_text(encoding="utf-8")
    except FileNotFoundError:
        if record_store.saved_path_exists(journal):
            raise
        return NextNumber.AVAILABLE
    saved = re.fullmatch(r"([a-f0-9]{64}) ([^ /\n]+)/L([1-9][0-9]*)\n", value)
    if saved is None:
        raise ListError(f"{journal}: invalid exchange allocation")
    digest, keeper, number_text = saved.groups()
    destination = list_destination.ListDestination(staff_id(keeper, "List producer"), int(number_text))
    return ExchangeAllocation(digest, destination)


def _recover_exchange_allocation(store: record_store.NumberedRecords, journal: Path) -> ExchangeAllocation | NextNumber:
    """Finish the number reservation from durable allocation metadata."""
    allocation = _read_exchange_allocation(journal)
    if isinstance(allocation, NextNumber):
        return allocation
    reservation = journal.parent / ".list-exchanges" / allocation.digest
    destination = _allocated_destination(allocation, reservation)
    sync_folder(journal.parent)
    reserved_store = item_store(destination.keeper)
    if list_folder_identity(store.owner) != list_folder_identity(destination.keeper):
        with reserved_store.locked():
            _finish_exchange_allocation(reserved_store, destination, reservation, journal)
    else:
        _finish_exchange_allocation(reserved_store, destination, reservation, journal)
    return allocation


def _allocated_destination(allocation: ExchangeAllocation, reservation: Path) -> list_destination.ListDestination:
    previous = _exchange_reservation(reservation)
    if isinstance(previous, ExchangeDestination):
        if not previous.reserved_new_item or not same_destination(previous.destination, allocation.destination):
            raise ListError(f"{reservation}: the exchange already has a different reservation")
        return previous.destination
    return allocation.destination


def _finish_exchange_allocation(store: record_store.NumberedRecords, destination: list_destination.ListDestination,
                                reservation: Path, journal: Path) -> None:
    with _counter_write(store):
        store.finish_exchange_number(destination.number)
    _save_exchange_reservation(reservation, destination, "new")
    journal.unlink()
    sync_folder(journal.parent)


@contextmanager
def _list_allocation(store: record_store.NumberedRecords) -> Generator[tuple[Path, ExchangeAllocation | NextNumber]]:
    """Complete an interrupted exchange reservation before allocating another number."""
    with store.list_allocation():
        journal = record_store.state_root() / ".list-exchange-allocation"
        yield journal, _recover_exchange_allocation(store, journal)


def _reserve_exchange_number(store: record_store.NumberedRecords, reservation: Path) -> ExchangeDestination:
    with _list_allocation(store) as (journal, _):
        current = _exchange_reservation(reservation)
        if isinstance(current, ExchangeDestination):
            return current
        destination = list_destination.ListDestination(store.owner, store.next_number())
        write_text_atomic(journal, f"{reservation.name} {destination.keeper}/L{destination.number}\n",
                          new_file_mode=0o600)
        _ = _recover_exchange_allocation(store, journal)
        return ExchangeDestination(destination, True)


_NO_UNRESOLVED_REPLIES: frozenset[str] = frozenset()


def _exchange_list_destinations(key: str, rows: tuple[ScannedListRow, ...]) -> tuple[list_destination.ListDestination, ...]:
    return tuple(row.destination for row in rows if (
        any(exchange.source_key == key for exchange in row.item.filed_exchanges)
        or key in row.item.reviews
        or _source_report_matches(row.item, key)
        or isinstance(row.item.native_question, NativeQuestionItem) and row.item.native_question.source_key == key
    ))


def _read_question_route_log(log: str, number: int) -> Iterator[ItemChange]:
    def read(first_or_second: str) -> ItemChange:
        change = list_records.read_log_line(first_or_second.removesuffix("\r"), number,
                                lambda value: decode_schedule(value, series_run_limit))
        validate_log_source(change.source)
        validate_time(change.time)
        return change

    first, _, rest = log.partition("\n")
    if first.startswith("- {"):
        entry = json_fields(cast(object, json.loads(first[2:])))
        if entry.get("action") == "Added":
            # The source and evidence determine the route for an Added entry.
            source = field_text(entry["source"], "log source")
            validate_log_source(source)
            time = required_time(field_text(entry["time"], "log time"))
            validate_time(time)
            fields = json_fields(entry["fields"])
            evidence = field_text(fields.get("evidence", ""), "evidence")
            yield ItemChange(time, FieldChange("Added", {"evidence": evidence}), source)
        else:
            yield read(first)
    else:
        yield read(first)
    if rest:
        yield read(rest.partition("\n")[0])


def exchange_naming(*keys: str) -> tuple[str, ...]:
    """Name the last part of each source key for a scan of the rows that hold it.

    A row can hold a key in an encoded link. The last part stays the same in each encoding.
    A last part that a link can encode selects every row.
    """
    parts = tuple(dict.fromkeys(key.rpartition("/")[2] for key in keys))
    return parts if all(re.fullmatch(r"[A-Za-z0-9._-]+", part) for part in parts) else ()


def scan_exchange_destinations(key: str, *, linked: list_destination.ListDestination | NextNumber = NextNumber.AVAILABLE
                               ) -> tuple[ScannedListRow, ...]:
    """Read the rows that name this source, its linked row and its reserved row.

    Skip a damaged row only if its saved routes exclude this source.
    """
    def unrelated(keeper: staff.StaffId, identity: str) -> bool:
        try:
            destination = list_destination.ListDestination(keeper, int(identity[1:]))
            reserved = exchange_reservation(key)
            if (isinstance(linked, list_destination.ListDestination) and same_destination(linked, destination)
                    or isinstance(reserved, ExchangeDestination) and same_destination(reserved.destination, destination)):
                return False
            fields, body = item_store(keeper).read(identity)
            reviews = read_review_keys(cast(object, json.loads(fields.get("reviews", "[]"))))
            validate_review_keys(reviews)
            exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
            report = read_report(fields.get("report", ""), fields.get("report_review_key", ""))
            if "question_kind" in fields and "question_source_key" not in fields:
                _ = QuestionItemKind(fields["question_kind"])
            else:
                _ = read_native_question(fields, exchanges)
            if (int(fields["number"]) != destination.number or key in reviews
                    or any(exchange.source_key == key for exchange in exchanges)
                    or fields.get("question_source_key") == key):
                return False
            later = list_records.read_later_reports(fields)
            reports = tuple(entry for entry in (report, *later) if isinstance(entry, ListReport))
            if any(key in (entry.evidence_key, entry.original_evidence_key) for entry in reports):
                return False
            if reports and (any(entry.kind is not ReportKind.CHANGE for entry in reports) or not _changes_moved()):
                return True
            _, log = item_sections(fields, body)
            original = _original_question_link(_read_question_route_log(log, destination.number))
            origin = question_origin_from_link(original)
            return original != key and (not isinstance(origin, NativeQuestionItem) or origin.source_key != key)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return False

    rows = list_records.scan_list_records(naming=exchange_naming(key), skip_unreadable=unrelated)
    known = [linked] if isinstance(linked, list_destination.ListDestination) else []
    # A caller that needs the reservation reads it again and reports its damage.
    with suppress(OSError, ValueError):
        if isinstance(reserved := exchange_reservation(key), ExchangeDestination):
            known.append(reserved.destination)
    missing = [destination for destination in unique_destinations(known)
               if not any(same_destination(row.destination, destination) for row in rows)]
    if not missing:
        return rows
    numbered = list_records.scan_list_records(only_items=frozenset(f"L{destination.number}" for destination in missing),
                                              skip_unreadable=unrelated)
    return (*rows, *(row for row in numbered if any(same_destination(row.destination, destination) for destination in missing)))


class ReservedNewExchangeRow(Enum):
    CREATE = "create a List row at the reserved number"


@dataclass(frozen=True)
class ExistingExchangeRow:
    item: ListItem


def file_exchanges(source: LockedExchangeSource, exchanges: tuple[list_exchange.Exchange, ...], title: str, *,
                   linked: list_destination.ListDestination | NextNumber,
                   owner: staff.StaffId, members: staff.StaffSnapshot,
                   question_filing: QuestionFiling = QuestionFiling.LIVE,
                   unresolved_reply_ids: frozenset[str] = _NO_UNRESOLVED_REPLIES,
                   submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY) -> list_destination.ListDestination:
    """Save one source and publish its receipt after the List row is durable."""
    key, reservation = source.key, source.reservation
    if not exchanges or any(exchange.source_key != key for exchange in exchanges):
        raise ListError("File one exchange source at a time.")
    filed = tuple(list_exchange.FiledExchange.from_exchange(exchange) for exchange in exchanges)
    rows = scan_exchange_destinations(key, linked=linked)
    journal = reservation.parent.parent / ".list-exchange-allocation"
    allocation = _read_exchange_allocation(journal)
    if isinstance(allocation, ExchangeAllocation) and allocation.digest == reservation.name:
        store = item_store(allocation.destination.keeper)
        with store.locked():
            _ = _recover_exchange_allocation(store, journal)
    reserved = _exchange_reservation(reservation)
    known: list[list_destination.ListDestination] = []
    if isinstance(reserved, ExchangeDestination):
        known.append(reserved.destination)
    if isinstance(linked, list_destination.ListDestination):
        known.append(linked)
    unpublished = (isinstance(reserved, ExchangeDestination) and reserved.reserved_new_item
                   and not any(same_destination(row.destination, reserved.destination) for row in rows))
    if isinstance(linked, NextNumber) or unpublished:
        known.extend(_exchange_list_destinations(key, rows))
    else:
        known.extend(row.destination for row in rows if any(exchange.source_key == key for exchange in row.item.filed_exchanges))
    destinations = unique_destinations(known)
    if len(destinations) > 1:
        raise ListError("The exchange source has two List destinations.")
    if destinations and isinstance(reserved, NextNumber):
        linked, = destinations
    if isinstance(linked, list_destination.ListDestination) and isinstance(reserved, NextNumber):
        if record_store.saved_path_exists(journal):
            keeper = record_store.list_keeper_row(conf.read_or_repository("console"), members, ListError)
            with _list_allocation(item_store(keeper.id)):
                reserved = _exchange_reservation(reservation)
    if isinstance(linked, list_destination.ListDestination):
        if isinstance(reserved, ExchangeDestination):
            if not same_destination(reserved.destination, linked):
                raise ListError("The exchange source has two List destinations.")
        else:
            row = next((row for row in rows if same_destination(row.destination, linked)), None)
            if row is None:
                raise ListError("The linked List destination has no readable row.")
            digests = {_exchange_digest(exchange) for exchange in row.item.filed_exchanges if exchange.source_key == key}
            linked = next((saved for saved, digest in _exchange_receipts(key)
                           if digest in digests and same_destination(saved, linked)), linked)
            _save_exchange_reservation(reservation, linked, "linked")
            reserved = ExchangeDestination(linked, False)
    if isinstance(reserved, NextNumber):
        if record_store.saved_path_exists(reservation.with_suffix(".saved")):
            raise ListError("The exchange has a save receipt without a verified List destination.")
        proposed = combine_exchange_history(_read_pending_exchanges(reservation), filed)
        conflicts = list_exchange.conflicting_reply_ids(proposed, members) | unresolved_reply_ids
        if all(exchange.exchange_id in conflicts for exchange in proposed):
            raise ConflictingExchangeReplies("The exchanges claim the same reply.")
        route = report_route(owner, members)
        reserved = _reserve_exchange_number(item_store(route.keeper), reservation)
    destination = reserved.destination
    store = item_store(destination.keeper)
    with store.locked():
        identity = f"L{destination.number}"
        new_row = reserved.reserved_new_item and not record_store.saved_path_exists(store.path(identity))
        filing_row = ReservedNewExchangeRow.CREATE if new_row else ExistingExchangeRow(list_records.load(destination.keeper, identity))
        if (isinstance(filing_row, ExistingExchangeRow) and filing_row.item.conversation is not None
                and not (filing_row.item.question_registration and key.startswith("submission/question/"))
                and isinstance(origin := filing_row.item.native_question, NativeQuestionItem) and origin.source_key == key):
            return destination
        if (isinstance(filing_row, ExistingExchangeRow) and reserved.reserved_new_item
                and not any(exchange.source_key == key for exchange in filing_row.item.filed_exchanges)):
            raise ListError(f"{identity} holds a different source.")
        record = _closing_staff_question(key, filed, members)
        withdrawal = (update_registration.list_question_withdrawal(record) if isinstance(
            record, update_registration.QuestionRecord) else update_registration.NoListQuestionWithdrawal.ABSENT)
        closing_source = record.item.get("closed_by", "the List") if isinstance(
            record, update_registration.QuestionRecord) else "the List"
        item = _file_locked_exchange_row(source, store, destination, filing_row, filed, title, owner, members,
                                         question_filing=question_filing, unresolved_reply_ids=unresolved_reply_ids,
                                         submission_question=submission_question, withdrawal=withdrawal,
                                         closing_source=closing_source)
    if isinstance(withdrawal, update_registration.ListQuestionWithdrawal):
        _start_followers(destination.keeper, item)
        initial = _closed_staff_prompt(item)
        if initial and confirmed_exchanges(key, destination, initial):
            _notify_question_asker(item, reservation, withdrawal, initial[0].asker, members)
    return destination


def _file_locked_exchange_row(source: LockedExchangeSource, store: record_store.NumberedRecords,
                              destination: list_destination.ListDestination, row: ReservedNewExchangeRow | ExistingExchangeRow,
                              filed: tuple[list_exchange.FiledExchange, ...], title: str, owner: staff.StaffId,
                              members: staff.StaffSnapshot, *, question_filing: QuestionFiling,
                              unresolved_reply_ids: frozenset[str],
                              submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY,
                              withdrawal: QuestionCloseOnFiling, closing_source: str = "the List",
                              guarded: frozenset[str] | None = None
                              ) -> ListItem:
    """Save the exchange and close under the already held keeper lock."""
    key, reservation = source.key, source.reservation
    history = (tuple(exchange for exchange in row.item.filed_exchanges if exchange.source_key == key)
               if isinstance(row, ExistingExchangeRow) else ())
    pending_path = reservation.with_suffix(".pending")
    pending = _read_pending_exchanges(reservation)
    candidate = combine_exchange_history(combine_exchange_history(history, pending), filed)
    conflicts = list_exchange.conflicting_reply_ids(candidate, members) | unresolved_reply_ids
    candidate = tuple(exchange for exchange in candidate if exchange.exchange_id not in conflicts)
    if not candidate:
        raise ConflictingExchangeReplies("The exchanges claim the same reply.")
    if isinstance(submission_question, NativeQuestionItem):
        if ((isinstance(row, ExistingExchangeRow) and row.item.native_question not in (NoQuestionItem.ORDINARY, submission_question))
                or submission_question not in list_records.native_question_origins(candidate)):
            raise ListError(f"L{destination.number}: the filed question does not match the submission source.")
    disputed_pending = tuple(exchange for exchange in pending if exchange.exchange_id in conflicts)
    staged = (*candidate, *disputed_pending)
    safe_history = tuple(exchange for exchange in history if exchange.exchange_id not in conflicts)
    changed = row
    if isinstance(row, ExistingExchangeRow):
        before_filing = row.item
        if isinstance(withdrawal, update_registration.ListQuestionWithdrawal) and not work_type(before_filing):
            if before_filing.native_question is NoQuestionItem.ORDINARY:
                origin = NativeQuestionItem(QuestionItemKind.TO_NATE, key)
                if (submission_question != origin
                        or before_filing.keyless_question_kind not in (NoQuestionItem.ORDINARY, origin.kind)):
                    raise ListError("The List withdrawal does not match the filed question.")
                before_filing = _bind_question_origin(before_filing, origin, _acknowledged_replies(before_filing))
            before_filing = _apply_withdrawn_question_close(store.owner, before_filing, candidate, withdrawal, members)
        changed = ExistingExchangeRow(_with_filed_exchanges(
            before_filing, candidate, question_filing, submission_question, model=list_settings.read_model(store.folder()),
            closing_source=closing_source))
    elif isinstance(withdrawal, update_registration.ListQuestionWithdrawal):
        raise ListError("The List withdrawal has no matching row.")
    if staged != pending:
        closing = (isinstance(row, ExistingExchangeRow) and isinstance(changed, ExistingExchangeRow)
                   and row.item.state is not ItemState.CLOSED and changed.item.state is ItemState.CLOSED)
        prompt = _native_prompt(candidate)
        closed_prompts = (prompt,) if _is_closed_staff_prompt(prompt) else ()
        if (candidate != safe_history or closing
                or (closed_prompts and not confirmed_exchanges(key, destination, closed_prompts))):
            write_bytes_atomic(pending_path, list_exchange.encode(staged).encode(), mode=0o600)
            pending = staged
    if isinstance(row, ExistingExchangeRow) and isinstance(changed, ExistingExchangeRow):
        item = _save_linked_exchanges(store, row.item, changed.item, guarded)
    else:
        item = _save_new_exchanges(store, destination.number, title, owner, report_route(owner, members),
                                   candidate, question_filing, members, source_name=question_filing_source(candidate),
                                   closing_source=closing_source)
    saved = tuple(exchange for exchange in item.filed_exchanges if exchange.source_key == key)
    confirmed = confirmed_exchanges(key, destination, saved)
    receipted = tuple(exchange for exchange in saved if exchange.exchange_id not in conflicts or exchange in confirmed)
    if frozenset(receipted) != confirmed:
        receipt = "".join(_exchange_receipt_line(destination, exchange) + "\n" for exchange in receipted)
        write_text_atomic(reservation.with_suffix(".saved"), receipt, new_file_mode=0o600)
    else:
        sync_folder(reservation.parent)
    if disputed_pending:
        if disputed_pending != pending:
            write_bytes_atomic(pending_path, list_exchange.encode(disputed_pending).encode(), mode=0o600)
    else:
        _clear_exchange_journal(pending_path)
    return item


def _clear_exchange_journal(path: Path) -> None:
    try:
        journal = path.read_bytes()
        path.unlink()
    except FileNotFoundError:
        return
    try:
        sync_folder(path.parent)
    except OSError:
        write_bytes_atomic(path, journal, mode=0o600)
        raise


def _closing_staff_question(key: str, exchanges: tuple[list_exchange.FiledExchange, ...],
                            members: staff.StaffSnapshot
                            ) -> update_registration.QuestionRecord | update_registration.MissingStaffQuestion:
    parts = key.split("/", 2)
    if (len(parts) == 3 and parts[0] == "question"
            and any(exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
                    and native_question_kind(exchange) is QuestionItemKind.TO_NATE
                    and exchange.answer is not list_exchange.QuestionWithoutAnswer.OPEN for exchange in exchanges)):
        _, owner, filename = parts
        # TEMPORARY: removed in List 2973 phase 4
        record = update_registration.read_filed_staff_question(staff_id(owner, "question owner"), filename, members)
        if isinstance(record, update_registration.QuestionRecord) and record.status == "closed":
            return record
    return update_registration.MissingStaffQuestion.ABSENT


def _save_linked_exchanges(store: record_store.NumberedRecords, item: ListItem, changed: ListItem,
                           guarded: frozenset[str] | None) -> ListItem:
    if changed != item:
        path = store.path(item.id)
        closing = item.state is not ItemState.CLOSED and changed.state is ItemState.CLOSED
        ids = open_question_ids(item) if closing else open_question_ids(item) - open_question_ids(changed)
        if guarded:
            ids -= guarded
        with _question_locks(path, ids, wait=False), _keep_list_projection_on_error(store, path):
            changed = _work_change(store, item, changed, now(), PAGE_SOURCE)
            changed = _close_answered_changes(store, item, changed)
            _save(store, changed)
    else:
        sync_folder(store.folder())
    return changed


def allocate_question(asker: staff.StaffId, members: staff.StaffSnapshot, form_key: str = "") -> Path:
    if form_key:
        reservation = exchange_reservation(form_key)
        if isinstance(reservation, ExchangeDestination) and reservation.reserved_new_item:
            destination = reservation.destination
            path = item_store(destination.keeper).path(f"L{destination.number}")
            if not path.exists():
                return path
    store = item_store(report_route(asker, members).keeper)
    with _list_allocation(store):
        number = store.next_number()
        _reserve_number(store, number)
    return store.path(f"L{number}")


def save_registered_reply(record: update_registration.QuestionRecord, origin: NativeQuestionItem,
                          words: str, prompt: str, question_id: str, answerer: staff.StaffId) -> bool | None:
    store = list_records.question_store(record.path)
    with (_question_owner_lock(record.path.stem, record.owner),
          _LockedListStore.hold(store.owner, store=store) as locked):
        item = list_records.load_question_item(record.path)
        conversation = item.conversation
        if item.native_question != origin or not item.question_registration or conversation is None:
            return None
        replies = conversation.replies()
        asks = [ask for ask in conversation.messages
                if ask.action is list_exchange.ConversationAction.ASK and ask.recipient is not None
                and (ask.id not in conversation.cancelled or _is_ended_nate_question(item, ask))]
        if "review_submission" in record.item and origin.source_key == f"submission/question/{question_id}":
            question_id = record.pending_id
        if question_id:
            target = next((ask for ask in asks if question_id in (ask.id, ask.source_slot)), None)
        else:
            target = next((ask for ask in reversed(asks) if ask.id not in replies), None)
        if target is None or target.words != prompt:
            return None
        if target.id in replies:
            if replies[target.id].words != words:
                raise ListError("This question already has a different reply.")
            return False
        saved = save_message(store.owner, item.id, sender=answerer, action=list_exchange.ConversationAction.REPLY,
                             words=words, reply_to=target.id, request=f"source-reply/{target.id}",
                             locked_store=locked, review_unavailable=record.reply_unavailable)
        return None if saved is None else not saved.repeated


@dataclass(frozen=True)
class MovedRegistration:
    """The full registration of an old question that still waits."""
    record: update_registration.QuestionRecord
    conversation: list_exchange.Conversation


@dataclass(frozen=True)
class MovedQuestion:
    exchanges: tuple[list_exchange.FiledExchange, ...]
    registration: MovedRegistration | None = None

    def merged(self, item: ListItem) -> tuple[list_exchange.FiledExchange, ...]:
        """Keep item replies and their evidence. The source supplies the original question time and asker."""
        saved = {(entry.source_key, entry.exchange_id): entry for entry in item.filed_exchanges}
        for source in self.exchanges:
            key = source.source_key, source.exchange_id
            held = saved.get(key)
            if held is not None:
                if held.question != source.question:
                    raise ListError(f"{item.id}: conflicting question in {key[0]}/{key[1]}.")
                if isinstance(source.asked_at, list_exchange.TimeNotRecorded):
                    source = replace(source, asked_at=held.asked_at)
                if isinstance(held.answer, list_exchange.ExchangeAnswer):
                    if isinstance(source.answer, list_exchange.ExchangeAnswer):
                        if held.answer.text != source.answer.text:
                            raise ListError(f"{item.id}: conflicting reply in {key[0]}/{key[1]}.")
                        unknown = list_exchange.UNRECORDED_ANSWERER
                        if held.answerer != unknown and source.answerer not in (unknown, held.answerer):
                            raise ListError(f"{item.id}: conflicting reply author in {key[0]}/{key[1]}.")
                        when = held.answer.time
                        if isinstance(when, list_exchange.TimeNotRecorded):
                            when = source.answer.time
                        elif isinstance(source.answer.time, datetime) and when != source.answer.time:
                            raise ListError(f"{item.id}: conflicting reply time in {key[0]}/{key[1]}.")
                        author = source.answerer if held.answerer == unknown else held.answerer
                        read = source.answer.read if held.answer.read is list_exchange.AnswerRead.UNKNOWN else held.answer.read
                        source = replace(source, answerer=author, answer=replace(held.answer, time=when, read=read))
                        if isinstance(held.binding, list_exchange.ExchangeBinding):
                            binding = held.binding
                            if isinstance(source.binding, list_exchange.ExchangeBinding) and source.binding.slot_id:
                                if binding.slot_id and binding.slot_id != source.binding.slot_id:
                                    raise ListError(f"{item.id}: conflicting slot in {key[0]}/{key[1]}.")
                                if not binding.slot_id and not isinstance(binding.question, list_exchange.QuestionSlot):
                                    binding = replace(binding, question=replace(binding.question, slot_id=source.binding.slot_id))
                            source = replace(source, binding=binding,
                                             legacy_binding=held.legacy_binding if binding == held.binding else "")
                    else:
                        source = replace(held, asked_at=source.asked_at, asker=source.asker)
            saved[key] = source
        return tuple(saved.values())


def _moved_text(stored: record_store.RecordText, encoded: dict[str, str], names: Iterable[str]) -> record_store.RecordText:
    for name in names:
        if name in encoded:
            stored.fields[name] = encoded[name]
    return stored


def moved_log_lines(entries: Iterable[ItemChange]) -> str:
    """Encode the log additions for the approved map and the item save."""
    return "\n".join(map(_stored_log_line, entries))


def save_moved_item(keeper: staff.StaffId, identity: str, transform: Callable[[ListItem], ListItem],
                    fields: frozenset[str]) -> None:
    """Keep the original text of each field and log entry outside the move."""
    store = item_store(keeper)
    with _item_question_lock(store, identity, finish_answers=False), store.locked():
        stored = store.read(identity)
        item = list_records.read_item(store, identity, stored.fields, stored.body)
        changed = transform(item)
        if changed == item:
            return
        old = _item_text(item).fields
        encoded = _item_record(changed).fields
        if item.needs_me_sentence and not changed.needs_me_sentence:
            _ = stored.fields.pop("needs_me_sentence", None)
        names = (name for name in fields if old.get(name) != encoded.get(name))
        body = _moved_text(stored, encoded, names).body
        if changed.next_step != item.next_step:
            start = len(list_records.NEXT_STEP_SECTION)
            body = body[:start] + changed.next_step + body[start + len(item.next_step):]
        extra = changed.log[len(item.log):]
        if extra:
            body += ("\n" if item.log and not body.endswith("\n") else "") + moved_log_lines(extra)
        # The stop backs up the item. The new file stamp invalidates the projection and the handoff index.
        store.write(identity, stored.fields, body)


@dataclass(frozen=True)
class MovedInvestigations:
    reports: tuple[ListReport, ...]
    details: dict[str, investigation.MovedInvestigationDetails]
    exchanges: tuple[list_exchange.FiledExchange, ...]

    unread: tuple[list_exchange.FiledExchange, ...] = ()

    def merged(self, item: ListItem) -> ListItem:
        for report in self.reports:
            item = list_records.with_report(item, report)
        saved = item.filed_exchanges
        if self.unread:
            # This filing changes only the log. The model selects states of question items.
            item = _with_filed_exchanges(item, self.unread, QuestionFiling.INVESTIGATION_MOVE, model=list_settings.Model.OLD)
        return replace(item, record_details={**item.record_details, **self.details},
                       filed_exchanges=(*saved, *self.exchanges))


INVESTIGATION_FIELDS = frozenset(("report", "later_reports", "record_details", "filed_exchanges"))


def append_answer_log(body: str, entries: Sequence[ItemChange]) -> str:
    """Keep the original log spelling and append the new replies."""
    if not entries:
        return body
    separator = "" if body.endswith("\n") else "\n"
    return body + separator + moved_log_lines(entries)


def save_moved_investigations(keeper: staff.StaffId, identity: str, moved: MovedInvestigations) -> None:
    """Publish only the new history fields. Keep the spelling of every unrelated field."""
    store = item_store(keeper)
    with store.locked():
        stored = store.read(identity)
        item = list_records.read_item(store, identity, stored.fields, stored.body)
        changed = moved.merged(item)
        encoded = _item_record(changed).fields
        for name in (*INVESTIGATION_FIELDS, "updated", "unread_since"):
            if getattr(item, name) != getattr(changed, name):
                stored.fields[name] = encoded[name]
        # The new file stamp invalidates the projection and the handoff index.
        store.write(identity, stored.fields, append_answer_log(stored.body, changed.log[len(item.log):]))


def save_moved_history(keeper: staff.StaffId, identity: str, moved: MovedQuestion) -> None:
    """Add the history of an old record to its item. Each other field of the item stays as it is."""
    store = item_store(keeper)
    registration = moved.registration
    lock = (_question_owner_lock(identity, registration.record.owner) if registration
            else _item_question_lock(store, identity, finish_answers=False))
    with lock, store.locked():
        stored = store.read(identity)
        item = list_records.read_item(store, identity, stored.fields, stored.body)
        changed = replace(item, filed_exchanges=moved.merged(item))
        if registration is not None:
            link = update_registration.question_link(registration.record)
            if not link.name.startswith("Q") or record_store.saved_path_exists(link):
                raise ListError(f"{identity}: the question has no free number for its link.")
            changed = replace(changed, conversation=registration.conversation,
                              question_registration=update_registration.question_metadata(registration.record))
        # Keep the original format of older fields and log entries.
        stored = _moved_text(stored, _item_record(changed).fields,
                             ("filed_exchanges", "conversation", "question_registration"))
        # The stop backs up the item. The new file stamp invalidates the projection and the handoff index.
        store.write(identity, stored.fields, stored.body)
        if registration is not None:
            write_text_atomic(update_registration.question_link(registration.record), f"{keeper}/{identity}.md\n",
                              new_file_mode=0o600)
        destination = list_destination.ListDestination(keeper, item.number)
        for key in {entry.source_key for entry in moved.exchanges}:
            receipt = _exchange_path(key).with_suffix(".saved")
            if receipt.is_file():
                lines = receipt.read_text().splitlines()
                current = {entry.exchange_id: entry for entry in changed.filed_exchanges if entry.source_key == key}
                replacements = {_exchange_receipt_line(destination, old): _exchange_receipt_line(destination, current[old.exchange_id])
                                for old in item.filed_exchanges if old.source_key == key}
                updated = [replacements.get(line, line) for line in lines]
                if updated != lines:
                    write_text_atomic(receipt, "\n".join(updated) + "\n", new_file_mode=0o600)


def save_question_registration(record: update_registration.QuestionRecord) -> None:
    keeper = staff.StaffId(record.path.parent.parent.name)
    with (_question_owner_lock(record.path.stem, record.owner),
          _LockedListStore.hold(keeper, store=list_records.question_store(record.path)) as locked):
        store = locked.records()
        item = list_records.load_question_item(record.path)
        if not item.question_registration or item.conversation is None:
            raise ListError(f"{item.id} has no question registration.")
        if record.check_owner is not None:
            record.check_owner(item.owner)
        if record.guard_action is not None and (reason := _staff_question_followup_refusal(item, keeper, record)):
            raise update_registration.RegistrationFailure(record.guard_action, reason)
        if record.status == "closed":
            _check_found_claims(keeper, item)
        pending = record.item.get("followup")
        if record.answer_words:
            saved = save_message(keeper, item.id, sender=list_exchange.Nate.USER,
                                 action=list_exchange.ConversationAction.ANSWER, words=record.answer_words,
                                 reply_to=item.conversation.first, request=f"answer/{item.id}",
                                 locked_store=locked, answer_author=_answer_author(record))
            if saved is None:
                raise ListError("Cannot save the answer.")
            item = saved.item
        if record.status == "closed" and item.state is not ItemState.CLOSED:
            with _question_locks(record.path, open_question_ids(item), wait=False):
                closed = _move_question(_close_conversation(item), QuestionMove.FILE, ItemState.CLOSED, now(), PAGE_SOURCE)
                closed = (_close_changes(store, item, closed, _answer_author(record))
                          if record.closing_action == "answer" else _close_answered_changes(store, item, closed))
                _save(store, replace(closed, question_registration=update_registration.question_metadata(record)))
            return
        elif pending is not None and item.conversation is not None and (record.supersedes or not any(
                message.recipient is not None and message.words == pending["text"]
                and message.id not in item.conversation.replies() and message.id not in item.conversation.cancelled
                for message in item.conversation.messages)):
            saved = save_message(keeper, item.id, sender=list_exchange.Nate.USER,
                                 action=list_exchange.ConversationAction.ASK, words=pending["text"],
                                 request=secrets.token_hex(24), recipient=pending.get("recipient", record.asker),
                                 source_slot=record.delivery_id,
                                 supersedes=frozenset({record.supersedes}) if record.supersedes else None,
                                 locked_store=locked)
            if saved is None:
                raise ListError("Cannot save the follow-up.")
            item = saved.item
        _save(store, replace(item, question_registration=update_registration.question_metadata(record)))


def create_question(record: update_registration.QuestionRecord, members: staff.StaffSnapshot,
                    exchange: list_exchange.FiledExchange, *, source_name: str, assigned: staff.StaffId | None = None,
                    planned: ReportRoute | None = None, evidence: str = "") -> None:
    store = list_records.question_store(record.path)
    if isinstance(store, list_records.UnallocatedQuestions):
        link = update_registration.question_link(record)
        with store.locked(), record_store.keep_file_on_error(link):
            if record_store.saved_path_exists(record.path):
                raise ListError("This question already exists.")
            write_text_atomic(link, f"{record.owner}/{record.path.name}\n", new_file_mode=0o600)
            keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
            model_keeper = planned.keeper if planned else keeper.id if keeper else record.owner
            _ = _save_new_exchanges(store, int(record.path.stem[1:]), record.item["text"], record.owner,
                                    ReportRoute(model_keeper, record.owner, ""), (exchange,), QuestionFiling.LIVE,
                                    members, source_name=source_name, closing_source="Review",
                                    registration=update_registration.question_metadata(record))
        return
    route = planned or report_route(record.asker, members)
    store = item_store(route.keeper)
    number = int(record.path.stem[1:])
    destination = list_destination.ListDestination(route.keeper, number)
    if record.path != store.path(record.path.stem):
        raise ListError("The List producer changed.")
    with lock_exchange_source(exchange.source_key) as source, store.locked():
        reserved = _exchange_reservation(source.reservation)
        retry = (record.assigned_id == record.path.stem and "review_submission" in record.item
                 and reserved == ExchangeDestination(destination, True))
        if record.path.exists() or isinstance(reserved, ExchangeDestination) and not retry:
            raise ListError("The question already has a List item.")
        link = update_registration.question_link(record)
        receipt = source.reservation.with_suffix(".saved")
        with (record_store.keep_file_on_error(link), record_store.keep_file_on_error(source.reservation),
              record_store.keep_file_on_error(receipt)):
            _save_exchange_reservation(source.reservation, destination, "new")
            write_text_atomic(link, f"{route.keeper}/{record.path.name}\n", new_file_mode=0o600)
            _ = _save_new_exchanges(store, number, record.item["text"], assigned or record.asker, route,
                                    (exchange,), QuestionFiling.LIVE, members, closing_source="the List",
                                    registration=update_registration.question_metadata(record), evidence=evidence,
                                    source_name=source_name,
                                    reviews=(update_registration.staff_question_source_key(record),)
                                    if planned is not None else ())
        write_text_atomic(receipt, _exchange_receipt_line(destination, exchange) + "\n", new_file_mode=0o600)


def _merge_private_question(public: ListItem, private: ListItem, model: list_settings.Model) -> ListItem:
    """Retain public edits after an interrupted link write."""
    current, pending = public.conversation, private.conversation
    if current is None or pending is None or current.first != pending.first or current.origin != pending.origin:
        raise ListError("The saved conversations have different origins.")
    messages = {message.id: message for message in current.messages}
    for message in pending.messages:
        if message.id in messages:
            previous = messages[message.id]
            if replace(message, intent=previous.intent) != previous:
                raise ListError(f"The two copies disagree on message {message.id}.")
            continue
        if message.action in (list_exchange.ConversationAction.REPLY, list_exchange.ConversationAction.ANSWER):
            if message.reply_to in current.replies() or message.reply_to in current.cancelled:
                raise ListError(f"The public question {message.reply_to} already has a different result.")
        if current.turn is list_exchange.ConversationTurn.CLOSED:
            raise ListError("The public question closed before the private messages arrived.")
        current = current.append(message)
    if current is public.conversation and pending.cancelled <= current.cancelled:
        return public
    if pending.cancelled.intersection(current.replies()):
        raise ListError("A private cancellation conflicts with a public reply.")
    current = replace(current, cancelled=current.cancelled | pending.cancelled)
    current = replace(current, turn=current.next_turn(end=pending.turn is list_exchange.ConversationTurn.CLOSED))
    log = (*public.log, *(entry for entry in private.log if entry not in public.log))
    merged = list_records.project_conversation_questions(replace(public, conversation=current, log=log,
        updated=now(), unread_since=private.unread_since if isinstance(private.unread_since, datetime) else public.unread_since))
    if current.turn is list_exchange.ConversationTurn.CLOSED:
        return _move_question(merged, QuestionMove.FILE, ItemState.CLOSED, now(), PAGE_SOURCE)
    if (current.turn is list_exchange.ConversationTurn.NATE and merged.state is ItemState.WORKING
            and not (model is list_settings.Model.NEW and waits_for_nate_answer(public))):
        return _move_question(merged, QuestionMove.REPLY, ItemState.ANSWERED, now(), PAGE_SOURCE)
    if current.turn is not list_exchange.ConversationTurn.NATE and merged.state in (
            ItemState.NEW, ItemState.ANSWERED):
        return _move_question(merged, QuestionMove.FOLLOW_UP, ItemState.WORKING, now(), PAGE_SOURCE)
    return merged


def allocate_saved_question(record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> None:
    """Publish a private conversation once. Keep its Q number and its original message IDs."""
    private = list_records.question_store(record.path)
    if not isinstance(private, list_records.UnallocatedQuestions):
        return
    with update_registration.wrap_question_locks(record.owner), private.locked():
        if not record.path.exists():
            return
        item = list_records.load_question_item(record.path)
        origin = item.native_question
        if not isinstance(origin, NativeQuestionItem) or not item.question_registration:
            raise ListError(f"Cannot verify the question at {record.path}.")
        route = report_route(record.asker, members)
        store = item_store(route.keeper)
        with lock_exchange_source(origin.source_key) as source:
            reserved = _reserve_exchange_number(store, source.reservation)
            destination = reserved.destination
            if destination.keeper != route.keeper or not reserved.reserved_new_item:
                raise ListError("The reserved question destination changed.")
            identity = f"L{destination.number}"
            path = store.path(identity)
            link = update_registration.question_link(record)
            with store.locked():
                existing = list_records.load(store.owner, identity) if path.exists() else None
                if existing is not None and existing.native_question != origin:
                    raise ListError("Another question owns the reserved List number.")
                target = link.read_text().strip()
                if target == f"{private.owner}/{record.path.name}":
                    model = list_settings.read_model(store.folder())
                    public = (_merge_private_question(existing, item, model) if existing is not None else
                              replace(item, number=destination.number, producer=route.producer, unit=route.unit))
                    public = project_question_migration(public, model=model)
                    _require_active_producers((public.producer,), staff.authority_snapshot())
                    receipt = source.reservation.with_suffix(".saved")
                    ids = open_question_ids(existing) if existing is not None and public != existing else frozenset[str]()
                    with (_question_locks(path, ids, wait=False), _keep_list_projection_on_error(store, path),
                          record_store.keep_file_on_error(receipt)):
                        if public is not existing:
                            if existing is not None:
                                public = _work_change(store, existing, public, now(), PAGE_SOURCE)
                                public = _close_answered_changes(store, existing, public)
                            _save(store, public)
                        lines = [_exchange_receipt_line(destination, entry) for entry in public.filed_exchanges]
                        write_text_atomic(receipt, "\n".join(lines) + "\n", new_file_mode=0o600)
                        write_text_atomic(link, f"{store.owner}/{path.name}\n", new_file_mode=0o600)
                elif existing is None or target != f"{store.owner}/{path.name}":
                    raise ListError("The saved question link changed.")
                record.path.unlink()
                sync_folder(record.path.parent)


def repair_question_receipt(record: update_registration.QuestionRecord) -> None:
    key = update_registration.staff_question_source_key(record)
    with lock_exchange_source(key) as source:
        linked = refusal_studio_item(record, require_receipt=False)
        if linked is None:
            raise ListError("Cannot verify the saved refusal.")
        destination, item = linked
        receipt = source.reservation.with_suffix(".saved")
        lines = [_exchange_receipt_line(destination, entry) for entry in item.filed_exchanges if entry.source_key == key]
        write_text_atomic(receipt, "\n".join(lines) + "\n", new_file_mode=0o600)


def _save_new_exchanges(store: record_store.NumberedRecords, number: int, title: str, owner: staff.StaffId,
                        route: ReportRoute, exchanges: tuple[list_exchange.FiledExchange, ...], filing: QuestionFiling,
                        members: staff.StaffSnapshot, *, source_name: str,
                        closing_source: str, registration: str = "", reviews: tuple[str, ...] = (),
                        evidence: str = "") -> ListItem:
    first = exchanges[0]
    kind = native_question_kind(first)
    requested_by: ListRequester = RequestedBy.NATE
    if kind is QuestionItemKind.TO_NATE and (asker := _native_prompt(exchanges).asker) is not list_exchange.Nate.USER:
        requested_by = filing_requester(asker, members)
    changes: ItemChanges = {"producer": route.producer, "unit": route.unit}
    if evidence:
        changes.update(evidence=evidence, latest_status=first.question, item_type=ItemType.QUESTION)
    item = _new_item(number, title, owner, store.owner, source_name, changes, requested_by=requested_by, reviews=reviews)
    if not isinstance(store, list_records.UnallocatedQuestions):
        _require_active_producers((item.producer,), staff.authority_snapshot())
    origin = NativeQuestionItem(kind, first.source_key) if isinstance(kind, QuestionItemKind) else kind
    item = _with_filed_exchanges(replace(item, unread_since=NoTimestamp.UNSET), exchanges, filing, origin,
                                 model=list_settings.read_model(folder(route.keeper)), closing_source=closing_source)
    if registration:
        opening = message_conversation(item, store.owner, source=exchanges)
        if opening is None or len(opening.messages) != 1:
            raise ListError("The question needs one opening message.")
        empty = replace(opening, first="", messages=())
        item = _append_message(replace(item, question_registration=registration), empty, opening.messages[0], now())
    with _keep_list_projection_on_error(store, store.path(item.id)):
        if list_settings.read_model(store.folder()) is list_settings.Model.NEW:
            item = step_events.created(item)
        _save(store, item)
    return item


def convert_legacy_question_source(keeper: staff.StaffId, identity: str,
                                   resolve: Callable[[KeylessQuestionItem], NativeQuestionItem | NoQuestionItem]) -> bool:
    """Save the resolved source and read marks under the List lock."""
    store = item_store(keeper)
    with _item_question_lock(store, identity), store.locked():
        fields, body = store.read(identity)
        if "question_kind" not in fields or "question_source_key" in fields:
            return True
        row = read_keyless_question(store, identity, fields, body)
        origin = resolve(row)
        if not isinstance(origin, NativeQuestionItem):
            return False
        fields["question_source_key"] = origin.source_key
        if marks := _acknowledged_replies(row.item):
            fields["legacy_read_replies"] = _write_legacy_reply_marks(marks)
        _ = read_item(store, identity, fields, body)
        with _keep_list_projection_on_error(store, store.path(identity)):
            _write_projected_list_item(store, identity, fields, body)
        return True


def migrate_question_item(keeper: staff.StaffId, identity: str, origin: NativeQuestionItem | NoQuestionItem) -> None:
    store = item_store(keeper)
    with _item_question_lock(store, identity), store.locked():
        item = list_records.load(keeper, identity)
        changed = project_question_migration(item, model=list_settings.read_model(store.folder()), submission_question=origin)
        if changed != item:
            with _keep_list_projection_on_error(store, store.path(identity)):
                _save(store, _close_answered_changes(store, item, changed))


def investigation_report_kind(record: investigation.Investigation) -> ReportKind | NoListReport:
    match record.purpose:
        case investigation.InvestigationPurpose.BUG_REPORT | investigation.InvestigationPurpose.MOVING_LEGACY_BUG:
            return ReportKind.BUG
        case investigation.InvestigationPurpose.ENHANCEMENT:
            return ReportKind.ENHANCEMENT
        case investigation.InvestigationPurpose.FEATURE:
            return ReportKind.FEATURE
        case investigation.InvestigationPurpose.TASK:
            return ReportKind.TASK
        case investigation.InvestigationPurpose.LIST_INVESTIGATION:
            return ReportKind.INVESTIGATION
        case investigation.InvestigationPurpose.INVESTIGATE:
            return NoListReport.ABSENT


def report_from_investigation(record: investigation.Investigation, kind: ReportKind, key: str) -> ListReport:
    words = (record.question.removeprefix(f"{kind.value}: ") if kind in (ReportKind.ENHANCEMENT, ReportKind.FEATURE)
             else record.question)
    return ListReport(kind, key, words, record.submission_scope or NoReportScope.NATIVE_RECORD)


def reserve_record_path(keeper: staff.StaffId, reservation: Path) -> tuple[list_destination.ListDestination, Path]:
    destination = reserve_record_number(keeper, reservation)
    return destination, item_store(destination.keeper).path(f"L{destination.number}")


def file_new_investigation(filing: investigation.NewInvestigation) -> investigation.Investigation:
    from scripts.review_links import review_submissions

    members = staff.snapshot()
    owner, route = filing.owner, filing.route
    if isinstance(filing.submission, new_item_dialog.ReviewSubmission):
        reservation = review_submissions.list_filing_reservation(filing.submission)
        source = "nate via New item"
    else:
        reservation = new_records.command_reservation(owner, filing.title, filing.words, filing.reason)
        member = members.by_id(owner)
        source = f"{member.name if member else owner} via investigation file"
    with record_store.list_destination_lock():
        keeper = route["keeper"] if isinstance(route, dict) else report_route(owner, members).keeper
        destination, path = reserve_record_path(keeper, reservation)
        identity = path.stem
        if record_store.saved_path_exists(path):
            filing.before_write(identity, path)
            return investigation.read_review_record(path)
        record = investigation.Investigation(
            identity, owner, filing.title, investigation.InvestigationState.OPEN, "", "", "", filing.words, "",
            waiting_why=filing.reason, kind=filing.kind, submission=filing.submission, purpose=filing.purpose)
        kind = investigation_report_kind(record)
        if isinstance(kind, NoListReport):
            kind = ReportKind.BUG if filing.kind is investigation.InvestigationKind.BUG else ReportKind.INVESTIGATION
        with filing.publication(destination, investigation.investigation_record_key(record), path) as reserved:
            _ = file_investigation_report(record, kind, members, route=route, reservation=reserved, source=source)
        return investigation.read_review_record(path)


def reserve_record_number(keeper: staff.StaffId, reservation: Path) -> list_destination.ListDestination:
    """Reserve the List number before the writer makes the record key."""
    store = item_store(keeper)
    with _list_allocation(store):
        current = review_reservation(reservation)
        if isinstance(current, list_destination.ListDestination):
            return current
        number = store.next_number()
        _reserve_number(store, number)
        reservation.parent.mkdir(parents=True, exist_ok=True)
        return _save_review_reservation(reservation, list_destination.ListDestination(keeper, number))


def file_investigation_report(
    record: investigation.Investigation, report_kind: ReportKind, members: staff.StaffSnapshot, *,
    route: review_submissions.ListFilingRoute | review_submissions.NoListFiling,
    reservation: Path | NextNumber | new_records.ReservedRecord, source: str,
) -> list_destination.ListDestination:
    if isinstance(route, dict):
        keeper, owner, producer, unit = route['keeper'], route['owner'], route['producer'], route['unit']
        source = route['source']
        requested_by = filing_requester(route["author"], members) if "author" in route else RequestedBy.NATE
    else:
        requested_by = (filing_requester(record.owner, members)
                        if record.purpose is investigation.InvestigationPurpose.LIST_INVESTIGATION
                        and isinstance(record.submission, new_item_dialog.NoReviewSubmission) else RequestedBy.NATE)
        owner = record.owner
        pending = record.list_move
        previous = pending.destination if isinstance(pending, investigation.PendingListMove) else investigation.NoListDestination.ABSENT
        report_recipients = report_route(owner, members, destination=previous)
        keeper, producer, unit = report_recipients.keeper, report_recipients.producer, report_recipients.unit
    report = report_from_investigation(record, report_kind, investigation.investigation_record_key(record))
    if isinstance(record.list_move, investigation.PendingListMove):
        return file_report(keeper, report, record.title, owner=owner, producer=producer, unit=unit,
                           source=source, reservation=record.list_move, requested_by=requested_by,
                           before_write=partial(investigation.reserve_move_destination, record))
    return file_report(keeper, report, record.title, owner=owner, producer=producer,
                       unit=unit, source=source, reservation=reservation, requested_by=requested_by)


def verify_investigation_move(record: investigation.Investigation, destination: list_destination.ListDestination) -> None:
    kind = ReportKind.BUG if record.kind is investigation.InvestigationKind.BUG else ReportKind.INVESTIGATION
    verify_report_destination(destination, report_from_investigation(record, kind,
                              f"investigation/{record.owner}/{record.id}"))


@dataclass(frozen=True)
class ReportRoute:
    keeper: staff.StaffId
    producer: staff.StaffId
    unit: str


def report_route(owner: staff.StaffId, members: staff.StaffSnapshot, *,
                 destination: list_destination.ListDestination | investigation.NoListDestination =
                 investigation.NoListDestination.ABSENT) -> ReportRoute:
    """Find the keeper, producer and unit for a report without a saved route."""
    from scripts.production import producer_map

    keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
    if isinstance(destination, list_destination.ListDestination):
        keeper_id = destination.keeper
    elif keeper is not None:
        keeper_id = keeper.id
    else:
        raise ListError("The List has no active producer.")
    member = members.by_id(owner)
    unit = member.name if member is not None and base_kind(member.kind) == "unit" else ""
    mapped = producer_map.producer_for(owner, members)
    producer = mapped.producer.id if isinstance(mapped, producer_map.MappedProducer) else keeper_id
    return ReportRoute(keeper_id, producer, unit)


@contextmanager
def file_cli_investigation(owner: staff.StaffId, title: str, words: str, reason: str,
                           members: staff.StaffSnapshot) -> Generator[str]:
    """File the List report and retain its native ID until the CLI prints it."""
    _ = report_route(owner, members)
    with investigation.cli_filing(owner, title, words, reason, check_title=require_title_limit) as (path, report):
        finish_cli_investigation(path, members)
        if list_settings.is_moved(list_settings.Family.INVESTIGATIONS) and isinstance(report.list_destination, list_destination.ListDestination):
            yield f"L{report.list_destination.number}"
        else:
            yield report.id


def finish_cli_investigation(path: Path, members: staff.StaffSnapshot) -> None:
    from scripts.review_links import review_submissions

    owner = investigation.review_owner(path)
    member = members.by_id(owner)
    name = member.name if member is not None else owner
    _ = investigation.file_on_list(path, lambda current: file_investigation_report(
        current, ReportKind.INVESTIGATION, members, route=review_submissions.NoListFiling(),
        reservation=NextNumber.AVAILABLE, source=f"{name} via investigation file"))


def move_review_bugs(members: staff.StaffSnapshot) -> list[list_destination.ListDestination]:
    """Move every open Review Bug once and retain its native evidence."""
    from scripts.review_links import review_submissions

    moved: list[list_destination.ListDestination] = []
    owners = record_store.store_owners(record_store.RecordKind.INVESTIGATION, strict=True)
    for owner in sorted(owners):
        for path in investigation.review_record_paths(owner, strict=True):
            fields = frozenset(('kind', 'state', 'list_destination', 'purpose', 'list_move', 'review_presence'))
            header = record_store.read_header(path, keys=fields, strict=True)
            pending = header.get('list_move')
            if (header.get('kind') != [investigation.InvestigationKind.BUG]
                    or header.get('review_presence') == [investigation.InvestigationReviewPresence.REMOVED]):
                continue
            if pending:
                if pending != [investigation.ListFilingMode.MOVE_BUG.value]:
                    continue
            elif (header.get('state') == [investigation.InvestigationState.READ] or header.get('list_destination')
                  or header.get('purpose', []) not in ([], [investigation.InvestigationPurpose.MOVING_LEGACY_BUG])):
                continue

            def file_moved(current: investigation.Investigation) -> list_destination.ListDestination:
                destination = file_investigation_report(
                    current, ReportKind.BUG, members, route=review_submissions.NoListFiling(),
                    reservation=NextNumber.AVAILABLE, source="moved from Review")
                moved.append(destination)
                return destination

            _ = investigation.file_on_list(path, file_moved, mode=investigation.ListFilingMode.MOVE_BUG, resume_move=True)
    return moved


def move_review_waits(root: Path, members: staff.StaffSnapshot) -> list[list_destination.ListDestination]:
    """File open Review waits and leave a destination in each source log."""
    from scripts.review_links import review_items

    move_wait = cast(Callable[[Path, review_items.ReviewItem, staff.StaffSnapshot, bool],
                             list_destination.ListDestination | investigation.NoListDestination],
                     import_module('scripts.review_links.review_actions').move_wait_to_list)
    moved: list[list_destination.ListDestination] = []
    for item in review_items.read(root, members=members):
        if (review_items.can_move_wait(item)
                or review_items.pending_list_move(item) is investigation.ListFilingMode.MOVE_WAIT):
            destination = move_wait(root, item, members, True)
            if isinstance(destination, list_destination.ListDestination):
                moved.append(destination)
    return moved


@dataclass(frozen=True)
class TypedRecord(new_records.ReservedRecord):
    item_type: ItemType


class NewReportItem(Enum):
    ALLOCATE = "allocate a report without selecting a linked item"


def _report_destination(rows: tuple[ScannedListRow, ...], evidence_key: str,
                        scope: str | NoReportScope = NoReportScope.NATIVE_RECORD, *, requires_closed_link: bool = False
                        ) -> ScannedListRow | investigation.NoListDestination:
    candidates = [row for row in rows if isinstance(list_records.report_with_key(row.item, evidence_key, scope), ListReport)]
    if requires_closed_link:
        candidates = [row for row in candidates if row.item.state is not ItemState.CLOSED or evidence_key in row.item.reviews]
    if len(candidates) > 1 and any(report.original_evidence_key for row in candidates
                                  for report in list_records.item_reports(row.item)
                                  if report.evidence_key == evidence_key or scope and report.submission_scope == scope):
        # A join can keep two reports for the same change. Prefer the review link holder.
        holders = [row for row in candidates if evidence_key in row.item.reviews]
        if chosen := _change_key_holder(holders or candidates, evidence_key):
            return chosen
    if not candidates:
        candidates = [row for row in rows if evidence_key in row.item.reviews
                      and row.item.state != ItemState.CLOSED and not question_reports(row.item)]
    if len(candidates) > 1:
        raise ListError("The report has two List destinations.")
    return candidates[0] if candidates else investigation.NoListDestination.ABSENT


def _filing_destination(rows: tuple[ScannedListRow, ...], report: ListReport, *, requires_closed_link: bool = False
                        ) -> ScannedListRow | investigation.NoListDestination:
    key = report.evidence_key
    if not _changes_moved():
        return _report_destination(rows, key, report.submission_scope, requires_closed_link=requires_closed_link)
    if report.kind is ReportKind.VALIDATION:
        rows = tuple(row for row in rows if row.item.state is not ItemState.CLOSED)
    if report.kind in (ReportKind.CHANGE, ReportKind.VALIDATION):
        linked = [row for row in rows if key in row.item.reviews and (
            row.item.state is not ItemState.CLOSED or key in row.item.record_details)]
        if holder := _change_key_holder(linked, key):
            return holder
        candidates = (row for row in rows if has_report(row.item, report.kind, key)
                      and (not requires_closed_link or row.item.state is not ItemState.CLOSED))
        return _change_key_holder(candidates, key) or investigation.NoListDestination.ABSENT
    matches = tuple(row for row in rows if _holds_report(row.item, report))
    if not matches:
        matches = tuple(row for row in rows if key in row.item.reviews and not question_reports(row.item))
    return _report_destination(matches, key, report.submission_scope, requires_closed_link=requires_closed_link)


def _holds_report(item: ListItem, incoming: ListReport) -> bool:
    if incoming.kind in (ReportKind.CHANGE, ReportKind.VALIDATION) and _changes_moved():
        return has_report(item, incoming.kind, incoming.evidence_key)
    return any(saved.kind is incoming.kind and (saved.evidence_key == incoming.evidence_key
               or incoming.submission_scope and saved.submission_scope == incoming.submission_scope)
               for saved in list_records.item_reports(item))


def _report_rows(evidence_key: str, scope: str | NoReportScope) -> tuple[ScannedListRow, ...]:
    """Read only the rows that can hold this report or a link to it."""
    return list_records.scan_list_records(naming=tuple(key for key in (evidence_key, scope) if key))


def verify_report_destination(destination: list_destination.ListDestination, report: ListReport) -> None:
    with record_store.list_destination_lock():
        row = _filing_destination(_report_rows(report.evidence_key, report.submission_scope), report)
        if (not isinstance(row, ScannedListRow) or not same_destination(row.destination, destination)
                or not _holds_report(row.item, report)):
            raise ListError(f"Cannot confirm the report source for L{destination.number}.")


def has_legacy_bug_report(evidence_key: str, scope: str) -> bool:
    """Check whether the List write of a legacy Bug move already succeeded."""
    return any(report.kind is ReportKind.BUG
               and (report.evidence_key == evidence_key or scope and report.submission_scope == scope)
               for entry in _report_rows(evidence_key, scope) for report in list_records.item_reports(entry.item))


def moved_report_candidate(keeper: staff.StaffId, evidence_key: str) -> list_destination.ListDestination:
    """Select a marker number without reserving it before the source check."""
    store = item_store(keeper)
    with record_store.list_destination_lock():
        rows = _report_rows(evidence_key, NoReportScope.NATIVE_RECORD)
        if _moved_change_key(evidence_key):
            existing = _change_key_holder((row for row in rows if evidence_key in row.item.reviews
                                           or has_report(row.item, ReportKind.CHANGE, evidence_key)), evidence_key)
        else:
            existing = _report_destination(rows, evidence_key)
        if isinstance(existing, ScannedListRow):
            return existing.destination
        with store.locked(check=store.require_list_keeper):
            number = store.next_number()
        return list_destination.ListDestination(keeper, number)


def _with_change_verdict(item: ListItem, key: str, words: str) -> ListItem:
    previous = next((saved for entry in reversed(item.log) if isinstance(saved := entry.what, ChangeVerdict)
                     and saved.evidence_key == key), None)
    if previous is not None and picture_links.same_words(previous.words, words):
        return item
    moment = now()
    return replace(item, log=(*item.log, ItemChange(moment, ChangeVerdict(key, words), CHANGE_VERDICT_SOURCE)),
                   updated=moment)


def change_holder(rows: Collection[ScannedListRow], key: str) -> ScannedListRow:
    """Use the same holder as an old review link during an interrupted transfer."""
    linked = [row for row in rows if key in row.item.reviews]
    return item_links.select_old_item(frozenset({key}), linked or rows)


def _change_key_holder(rows: Iterable[ScannedListRow], key: str) -> ScannedListRow | None:
    """Prefer the current link after the move. Keep the original report order on the source route."""
    if _changes_moved():
        candidates = tuple(rows)
        copies = [row for row in candidates if has_report(row.item, ReportKind.CHANGE, key)]
        return change_holder(copies or candidates, key) if candidates else None

    def priority(row: ScannedListRow) -> tuple[bool, bool, bool, int]:
        reports = list_records.item_reports(row.item)
        return (not any(report.evidence_key == key for report in reports),
                row.item.state is ItemState.CLOSED, bool(reports), row.item.number)

    return min(rows, key=priority, default=None)


@dataclass(frozen=True)
class _ChangeVerdictFiling:
    """Keep the selected item and the scan taken under the List destination lock."""

    target: ScannedListRow
    words: str
    rows: tuple[ScannedListRow, ...]
    keyed_verdict: bool


def file_change_verdict_report(saved_identity: str, key: str, words: str, *, title: str, keyed_verdict: bool = False
                               ) -> list_destination.ListDestination | investigation.NoListDestination:
    """File a failed verdict on the link holder or the saved open item."""
    report = ListReport(ReportKind.CHANGE, key, words if words.strip() else title)
    with record_store.list_destination_lock():
        rows = list_records.scan_list_records()
        row = _change_key_holder((row for row in rows if key in row.item.reviews), key)
        if row is None:
            if not saved_identity:
                return investigation.NoListDestination.ABSENT
            matches = [row for row in rows if row.item.id == saved_identity]
            if len(matches) != 1:
                raise ListError(f"{saved_identity}: expected one item for the change review row")
            row, = matches
            if row.item.state is ItemState.CLOSED:
                return investigation.NoListDestination.ABSENT
        return file_report(row.keeper, report, title, owner=row.item.owner, producer=row.item.producer,
                           unit=row.item.unit, source=CHANGE_VERDICT_SOURCE, retry=ReportRetry.UPDATE,
                           reservation=_ChangeVerdictFiling(row, words, rows, keyed_verdict))


def _report_elsewhere(rows: Iterable[ScannedListRow], keeper: staff.StaffId, identity: str, key: str) -> bool:
    return any(isinstance(list_records.report_with_key(row.item, key), ListReport)
               and not _same_list_item(row.keeper, row.item.id, keeper, identity) for row in rows)


def _changes_after_verdict(item: ListItem, key: str, attempt: str) -> tuple[bool, bool]:
    """Use log order because the two writes can have the same time."""
    from scripts.production import change_review

    request = change_review.LIST_VERDICT_MARK + attempt
    if not _changes_moved():
        if item.state is not ItemState.CLOSED:
            return False, False
        from scripts.review_links import review_events
        owner, _, row = key.rpartition("/")
        rows = change_review.review_rows(change_review.list_file(owner))
        closed = any(isinstance(item.closed, datetime) and item.closed > event.time
                     for cells in rows if cells["#"] == row
                     for event in review_events.decode(cells.get("Review log", "")) if event.feedback_request_id == request)
        return closed, False
    closed = step_changed = False
    for entry in reversed(item.log):
        if ("request", request) in entry.extra_keys and ("change", key) in entry.extra_keys:
            return closed, step_changed
        if isinstance(entry.what, FieldChange):
            closed |= entry.what.action == "Closed"
            step_changed |= "next_step" in entry.what.fields
    return False, False


CHANGE_FEEDBACK_STEP = "The team answers your feedback."
CHANGE_REPAIR_STEP = "The team repairs the change."


def _return_change_to_team(item: ListItem, moment: datetime, *, next_step: str) -> ListItem:
    changed = item
    if item.state is ItemState.CLOSED:
        changed = replace(_reopened_item(item), log=(*item.log, ItemChange(moment, Reopened(), PAGE_SOURCE)))
        conversation = changed.conversation
        if (conversation is not None and conversation.origin is list_exchange.ConversationOrigin.TO_NATE
                and conversation.turn is list_exchange.ConversationTurn.NATE):
            changed = replace(changed, conversation=replace(conversation, turn=list_exchange.ConversationTurn.CLOSED))
    fields: LogFields = {}
    if ItemMark.NEEDS_ME in item.marks:
        # A Blocked mark with a next step in the same entry means a person blocked the item.
        changed = _record_marks(changed, item.marks - {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
    elif item.state is not ItemState.WORKING:
        changed = _with_working_eta(replace(changed, state=ItemState.WORKING))
        fields["state"] = changed.state
    if item.next_step != next_step:
        changed = replace(changed, next_step=next_step)
        fields["next_step"] = next_step
    if fields:
        entry = ItemChange(moment, FieldChange("Updated", fields), PAGE_SOURCE)
        changed = replace(changed, log=(*changed.log, entry))
    return changed


def save_change_feedback(keeper: staff.StaffId, item: ListItem, key: str, tag: str, words: str,
                         moment: datetime) -> None:
    """Save the change and the return to Working under the item write lock."""
    store = item_store(keeper)
    receipt = PageRequest("change-feedback:" + tag, "change-feedback", words, key)
    if previous_page_request(item, receipt) is not NoPageRequest.ABSENT:
        sync_folder(store.folder())
        return
    changed = _return_change_to_team(item, moment, next_step=CHANGE_FEEDBACK_STEP)
    if changed.state is not ItemState.WORKING:
        changed = _start_working(changed, moment, PAGE_SOURCE)
    changed = replace(changed, eta=EtaStatus.NO_ETA_YET, retired_eta=NoRetiredEta.ABSENT, updated=moment,
                      log=(*changed.log, ItemChange(moment, receipt, PAGE_SOURCE)))
    _save(store, _work_change(store, item, changed, moment, PAGE_SOURCE))


def pending_change_feedback(item: ListItem, *, needs_eta: bool = False) -> Iterator[tuple[datetime, PageRequest]]:
    """Read the latest presses first. A delivery or closure ends all earlier presses."""
    if item.state in (ItemState.DELIVERED, ItemState.CLOSED):
        return
    for entry in reversed(item.log):
        event = entry.what
        if isinstance(event, FieldChange):
            if event.action == "Closed" or event.fields.get("state") in (ItemState.DELIVERED, ItemState.CLOSED):
                return
            if needs_eta and isinstance(event.fields.get("eta"), (date, EtaRange)):
                return
        elif isinstance(event, PageRequest) and event.action == "change-feedback":
            yield entry.time, event


def feedback_with_team(receipt: PageRequest, row: Mapping[str, str]) -> bool:
    """Only a verdict or withdrawal after this press ends the feedback."""
    from scripts.production import change_review
    from scripts.review_links import review_events
    tag = receipt.request.removeprefix("change-feedback:")
    events = review_events.decode(row.get("Review log", ""))
    for index, event in enumerate(events):
        if event.feedback_request_id == tag:
            # Reopening a change can copy an older verdict into the log after this press.
            copied = change_review.LIST_VERDICT_MARK + "standalone-dated-"
            later = tuple(e for e in events[index + 1:] if not e.feedback_request_id.startswith(copied))
            if any(e.words.startswith(change_review.WITHDRAWAL_PREFIX) for e in later):
                return False
            if row.get("Verdict") == change_review.WITHDRAWN:
                return False
            return not change_review.current_verdict({"Review log": review_events.encode(later)}).words
    return False


def apply_linked_change_fault(keeper: staff.StaffId, identity: str, key: str, attempt: str, words: str) -> None:
    """Record the verdict words and return the linked item to Working once."""
    store = item_store(keeper)
    receipt = PageRequest('change-verdict:' + attempt, ReportVerdict.NOT_FIXED, '')
    with record_store.list_destination_lock(), store.locked():
        item = list_records.load(keeper, identity)
        if previous_page_request(item, receipt) is not NoPageRequest.ABSENT:
            sync_folder(store.folder())
            return
        if key not in item.reviews or item.state is ItemState.SCHEDULED:
            raise ActionChanged(f'{identity}: The change no longer belongs to an active item.')
        moment = now()
        closed, step_changed = _changes_after_verdict(item, key, attempt)
        if item.state is ItemState.CLOSED and closed:
            _save(store, replace(item, log=(*item.log, ItemChange(moment, receipt, PAGE_SOURCE))))
            return
        step = item.next_step if step_changed else CHANGE_REPAIR_STEP
        changed = _return_change_to_team(item, moment, next_step=step)
        log = (*changed.log, ItemChange(moment, receipt, PAGE_SOURCE))
        if words.strip():
            log += (ItemChange(moment, ChangeVerdict(key, words), CHANGE_VERDICT_SOURCE),)
            if not _changes_moved() and isinstance(item.report, ListReport) and item.report.evidence_key != key:
                saved = list_records.report_with_key(item, key)
                if isinstance(saved, ListReport):
                    changed = list_records.with_report(changed, replace(saved, words=words))
                elif not _report_elsewhere(_scan_change_links((key,), include_report_and_log=True), keeper, identity, key):
                    changed = list_records.with_report(changed, ListReport(ReportKind.CHANGE, key, words))
        changed = replace(changed, updated=moment, log=log)
        _save(store, _work_change(store, item, changed, moment, PAGE_SOURCE))


def file_report(keeper: staff.StaffId, report: ListReport, title: str, *, owner: ItemOwner,
                producer: staff.StaffId, unit: str | ReviewListUnit, source: str,
                reservation: Path | NextNumber | list_destination.ListDestination |
                             investigation.PendingListMove | new_records.ReservedRecord | NewReportItem | _ChangeVerdictFiling = NextNumber.AVAILABLE,
                state: ItemState = ItemState.NEW,
                retry: ReportRetry = ReportRetry.KEEP,
                before_write: Callable[[list_destination.ListDestination], None] | None = None,
                requires_closed_link: bool = False,
                requested_by: ListRequester = RequestedBy.NATE) -> list_destination.ListDestination:
    """File a report without moving an existing review link."""
    with record_store.list_destination_lock(), ExitStack() as locks:
        verdict = reservation if isinstance(reservation, _ChangeVerdictFiling) else None
        if verdict is not None:
            rows = verdict.rows
            existing = verdict.target
            reserved = verdict.target.destination
        else:
            rows = _report_rows(report.evidence_key, report.submission_scope)
            existing = _filing_destination(rows, report, requires_closed_link=requires_closed_link)
            reserved = NextNumber.AVAILABLE
        if isinstance(reservation, Path):
            links = tuple(row.destination for row in rows if report.evidence_key in row.item.reviews)
            verified = ((existing.destination,) if isinstance(existing, ScannedListRow)
                        and _holds_report(existing.item, report)
                        else ())
            reserved = review_reservation(reservation, source_destinations=verified, current_links=links)
            if isinstance(reserved, NextNumber) and not verified and isinstance(existing, ScannedListRow) and (
                    list_folder_identity(existing.keeper) != list_folder_identity(keeper)):
                raise ListError("The report link conflicts with the saved List route.")
        elif isinstance(reservation, new_records.ReservedRecord):
            reserved = reservation.destination
        elif isinstance(reservation, investigation.PendingListMove):
            reserved = (reservation.destination if isinstance(reservation.destination, list_destination.ListDestination)
                        else NextNumber.AVAILABLE)
        elif isinstance(reservation, (NextNumber, list_destination.ListDestination)):
            reserved = reservation
        if isinstance(reserved, list_destination.ListDestination):
            if isinstance(existing, ScannedListRow) and not same_destination(existing.destination, reserved):
                raise ListError("The selected List destination conflicts with the saved report.")
            keeper = reserved.keeper
            identity = f"L{reserved.number}"
            may_create = isinstance(reservation, (Path, investigation.PendingListMove, new_records.ReservedRecord))
            candidates = ((list_records.load(keeper, identity),) if not may_create
                          or record_store.saved_path_exists(item_store(keeper).path(identity)) else ())
        elif isinstance(existing, ScannedListRow):
            if not isinstance(reservation, Path) or list_records.item_reports(existing.item):
                keeper = existing.keeper
            candidates = (existing.item,)
        else:
            candidates = ()
        store = item_store(keeper)
        if isinstance(reserved, NextNumber) and not candidates:
            _ = locks.enter_context(_list_allocation(store))
        else:
            _ = locks.enter_context(store.locked())
            candidates = tuple(list_records.load(keeper, candidate.id) for candidate in candidates)
        previous = next(iter(candidates), None)
        if ((requires_closed_link or verdict is not None) and previous is not None
                and previous.state is ItemState.CLOSED and report.evidence_key not in previous.reviews):
            raise ActionChanged(f"{previous.id} closed before the verdict saved. Try again.")
        reports = list_records.item_reports(previous) if previous is not None else ()
        saved = next((entry for entry in reports
                      if entry.kind is report.kind and entry.evidence_key == report.evidence_key), NoListReport.ABSENT)
        # A published change does not count as a report of the item.
        asked = previous is not None and isinstance(list_records.ask_report(previous), ListReport)
        moved = _changes_moved()
        if previous is not None and verdict is None and isinstance(saved, NoListReport):
            if not moved:
                saved = list_records.report_with_key(previous, report.evidence_key, report.submission_scope)
            elif report.kind not in (ReportKind.CHANGE, ReportKind.VALIDATION) and report.submission_scope:
                saved = next((entry for entry in reports if entry.kind is report.kind
                              and entry.submission_scope == report.submission_scope), NoListReport.ABSENT)
        report_elsewhere = verdict is not None and not moved and _report_elsewhere(
            rows, verdict.target.keeper, verdict.target.item.id, report.evidence_key)
        matching = isinstance(saved, ListReport)
        moment = now()
        if previous is not None and moved and report.kind is ReportKind.CHANGE:
            # The publication owns the report words. A failed check has its own log entry.
            item = previous
            if verdict is None and retry is ReportRetry.UPDATE and not requires_closed_link:
                from scripts.production import change_review, item_changes
                cells = item_changes.cells(item, report.evidence_key)
                if change_review.current_verdict(cells).kind is change_review.ChangeVerdictKind.NOT_WORKS:
                    item = _with_change_verdict(item, report.evidence_key, report.words)
        elif previous is not None and isinstance(saved, ListReport):
            item = previous
            if (not report_elsewhere and retry is ReportRetry.UPDATE and saved.kind is report.kind
                    and saved.evidence_key == report.evidence_key):
                words = saved.words if picture_links.same_words(saved.words, report.words) else report.words
                updated_report = replace(saved, words=words, validation_log=report.validation_log)
                if updated_report != saved:
                    item = replace(list_records.with_report(item, updated_report), updated=moment)
        elif (previous is not None and moved and report.evidence_key in previous.reviews
              and (asked or reports and previous.state is ItemState.CLOSED)):
            item = replace(list_records.with_report(previous, report), updated=moment)
        elif previous is not None and verdict is not None and asked:
            item = previous if report_elsewhere else list_records.with_report(previous, report)
        elif (previous is not None and not asked and not report_elsewhere
              and (verdict is not None
                   or previous.state is not ItemState.CLOSED and report.evidence_key in previous.reviews)):
            reviews = (previous.reviews if not report.evidence_key.startswith('investigation/')
                       else tuple(key for key in previous.reviews if key != report.evidence_key))
            changes: ItemChanges = {}
            if report.kind is ReportKind.VALIDATION and previous.owner != owner:
                changes['owner'] = owner
            if previous.state not in (ItemState.NEW, ItemState.QUEUED, ItemState.WORKING, ItemState.CLOSED):
                changes['state'] = ItemState.WORKING
                eta = working_eta(previous.eta)
                if eta != previous.eta:
                    changes['eta'] = eta
            item = replace(list_records.with_report(previous, report), reviews=reviews, **changes)
            if changes:
                updated_fields: LogFields = {**changes}
                if item.owner != previous.owner:
                    item = list_design.owner_changed(item)
                    if item.design != previous.design:
                        updated_fields["design"] = item.design
                change = ItemChange(moment, FieldChange('Updated', updated_fields), source)
                item = replace(item, updated=moment, log=(*previous.log, change))
        elif isinstance(reserved, list_destination.ListDestination) and previous is not None:
            if verdict is None:
                raise ListError(f"L{reserved.number}: the report reservation names a different item")
            item = previous
        else:
            chosen = store.next_number() if isinstance(reserved, NextNumber) else reserved.number
            linked = any(report.evidence_key in row.item.reviews for row in rows)
            reviews = () if linked or report.evidence_key.startswith('investigation/') else (report.evidence_key,)
            members = staff.authority_snapshot()
            unit_name = _review_unit_name(unit, members) if isinstance(unit, ReviewListUnit) else unit
            new_fields: ItemChanges = {"producer": producer, "unit": unit_name, "state": state}
            if isinstance(reservation, TypedRecord):
                new_fields["item_type"] = reservation.item_type
            if isinstance(reservation, new_records.ReservedRecord) and report.kind is ReportKind.EFFICIENCY:
                new_fields["tags"] = (EFFICIENCY_TAG,)
            if list_records.TYPE_BY_REPORT[report.kind] is ItemType.TASK and _new_model(keeper):
                new_fields = _task_start(keeper, ItemType.TASK, owner, {"producer": producer, "unit": unit_name})
            elif state is ItemState.WORKING:
                new_fields["eta"] = EtaStatus.NO_ETA_YET
            item = replace(_new_item(chosen, title, owner, keeper, source, new_fields,
                                     reviews=reviews, requested_by=requested_by), report=report)
            if isinstance(reservation, new_records.ReservedRecord):
                item = replace(item, record_details=reservation.details)
            if isinstance(reservation, TypedRecord) and state is ItemState.WORKING:
                item = _first_step(item, f"create:{report.evidence_key}", list_records.WorkStep.WRITING, source)
            if report.kind in (ReportKind.BUG, ReportKind.ENHANCEMENT, ReportKind.FEATURE):
                item = _initial_design(store, item, _mockup_choice(report.words))
            _require_active_producers((item.producer,), members)
            if isinstance(reserved, NextNumber):
                _reserve_number(store, chosen)
        if verdict is not None:
            reviews = tuple(dict.fromkeys((*item.reviews, report.evidence_key)))
            item = replace(item, reviews=reviews)
            if not (moved and verdict.keyed_verdict and report.evidence_key in item.record_details):
                item = _with_change_verdict(item, report.evidence_key, verdict.words)
        destination = list_destination.ListDestination(keeper, item.number)
        if isinstance(reservation, Path):
            destination = _save_review_reservation(reservation, destination)
        if before_write is not None:
            before_write(destination)
        if item != previous:
            if _new_model(keeper):
                item = step_events.created(item) if previous is None else _work_change(store, previous, item, moment, source)
            _save(store, item)
        if matching or item == previous:
            sync_folder(store.folder())
    # A writer takes the queue lock before the List lock.
    if previous is not None and item.owner != previous.owner and _new_model(keeper):
        _save_queue_order(keeper, previous, item)
    return destination


class _ReviewLookup(Enum):
    SCAN = "Read the current review links"


class LockedReviewLinks:
    """Track the holders of selected keys during one destination lock."""

    def __init__(self, keys: Collection[str]) -> None:
        self._keys: frozenset[str] = frozenset(keys)
        self._holders: dict[str, list[ScannedListRow]] = {}
        self._owner: threading.Thread | None = None

    @staticmethod
    @contextmanager
    def hold(keys: Collection[str]) -> Generator[LockedReviewLinks]:
        with record_store.list_destination_lock():
            links = LockedReviewLinks(keys)
            links._owner = threading.current_thread()
            try:
                yield links
            finally:
                links._owner = None

    def _check_lock(self) -> None:
        if self._owner is not threading.current_thread():
            raise RuntimeError("The review links need their original List destination lock.")

    def initial_rows(self) -> tuple[ScannedListRow, ...]:
        """Share the first scan with the writer of the recovery file."""
        self._check_lock()
        if self._holders:
            raise RuntimeError("The review links are already loaded.")
        rows = list_records.scan_list_records(require_root=True)
        self._holders = {key: [] for key in self._keys}
        for row in rows:
            for key in self._keys.intersection(row.item.reviews):
                self._holders[key].append(row)
        return rows

    def holders(self, keys: tuple[str, ...]) -> tuple[ScannedListRow, ...]:
        self._check_lock()
        if not self._holders:
            _ = self.initial_rows()
        return tuple(row for key in keys for row in self._holders[key])

    def reserve(self, keeper: staff.StaffId, item: ListItem, keys: tuple[str, ...]) -> None:
        self._check_lock()
        for key in keys:
            self._holders[key] = [ScannedListRow(keeper, item)]


def _change(keeper: staff.StaffId, identity: str, edit: Callable[[ListItem, datetime], ListItem],
            what: ListEvent | Callable[[ListItem], ListEvent], source: str, *,
            unread: bool | Callable[[ListItem], bool] = True, keep_unread: bool = False,
            page_action: PageItemNotice | PageRequest | NoPageRequest = NoPageRequest.ABSENT,
            assigned_to: staff.StaffId | AllItems | ListOwnerUpdateCaller = AllItems.INCLUDED,
            question_move: QuestionMove = QuestionMove.OTHER,
            action_words: str = "",
            follow: Callable[[ListItem, ListItem, datetime], tuple[ItemChange, ...]] | None = None,
            review_keys: tuple[str, ...] = (), review_links: LockedReviewLinks | _ReviewLookup = _ReviewLookup.SCAN,
            reply_cutoff: Callable[[], Timestamp] | None = None,
            read_recipient: staff.StaffId | ReadCurrentRecipient = ReadCurrentRecipient.CURRENT,
            refusal: update_registration.QuestionRecord | None = None, sets_sentence: bool = False,
            closer: str = "", keep_changes_open: bool = False) -> ListEdit:
    """Save one edit and its log entry under the write lock, then start the items that waited only on it.

    `follow` gives the entries that come after the edit's own entry, from the item before and after the edit.
    `closer` names the staff member that closes the item. Its source can be a sentence.
    `keep_changes_open` closes the item without a verdict for its linked changes.
    """
    save = partial(_change_locked, keeper, identity, edit, what, source, unread=unread, page_action=page_action,
                   assigned_to=assigned_to, question_move=question_move, action_words=action_words,
                   follow=follow, review_keys=review_keys, review_links=review_links, reply_cutoff=reply_cutoff,
                   read_recipient=read_recipient, refusal=refusal, keep_unread=keep_unread, sets_sentence=sets_sentence,
                   closer=closer, keep_changes_open=keep_changes_open)
    result = save_with_answer_recovery(save)
    if isinstance(result, SavedEdit):
        _after_item_write(keeper, result.before, result.item, follower=isinstance(what, _FollowerStart))
    if before_done(result.item) and (
            isinstance(result, SavedEdit) and not before_done(result.before)
            or isinstance(result, UnchangedEdit) and _new_model(keeper) and not isinstance(what, _FollowerStart)):
        _start_followers(keeper, result.item)
    return result


class _LockedListStore:
    """Give access to the store only while its write lock is held."""

    item_store: record_store.NumberedRecords | None = None
    guarded_source: Path | None = None
    guarded_questions: frozenset[str] = frozenset()

    def __new__(cls) -> _LockedListStore:
        raise TypeError("Acquire the List write lock to make a locked store.")

    @staticmethod
    @contextmanager
    def hold(keeper: staff.StaffId, *, store: record_store.NumberedRecords | None = None) -> Generator[_LockedListStore]:
        store = store or item_store(keeper)
        with store.locked():
            locked = object.__new__(_LockedListStore)
            locked.item_store = store
            try:
                yield locked
            finally:
                locked.item_store = None

    def records(self) -> record_store.NumberedRecords:
        if self.item_store is None:
            raise RuntimeError("The List write lock is not held.")
        return self.item_store


@contextmanager
def lock_work_questions(keeper: staff.StaffId, identity: str, ids: frozenset[str]) -> Generator[_LockedListStore]:
    store = item_store(keeper)
    path = store.path(identity)
    with (_question_locks(path, ids), _item_question_lock(store, identity, finish_answers=False),
          _LockedListStore.hold(keeper, store=store) as locked):
        locked.guarded_source = path
        locked.guarded_questions = ids
        yield locked


def locked_store(keeper: staff.StaffId) -> AbstractContextManager[_LockedListStore]:
    return _LockedListStore.hold(keeper)


def _change_locked(keeper: staff.StaffId, identity: str, edit: Callable[[ListItem, datetime], ListItem],
                   what: ListEvent | Callable[[ListItem], ListEvent], source: str, *,
                   unread: bool | Callable[[ListItem], bool],
                   page_action: PageItemNotice | PageRequest | NoPageRequest,
                   assigned_to: staff.StaffId | AllItems | ListOwnerUpdateCaller,
                   question_move: QuestionMove,
                   action_words: str,
                   follow: Callable[[ListItem, ListItem, datetime], tuple[ItemChange, ...]] | None,
                   review_keys: tuple[str, ...], review_links: LockedReviewLinks | _ReviewLookup = _ReviewLookup.SCAN,
                   reply_cutoff: Callable[[], Timestamp] | None = None,
                   locked_store: _LockedListStore | None = None, keep_unread: bool = False,
                   read_recipient: staff.StaffId | ReadCurrentRecipient = ReadCurrentRecipient.CURRENT,
                   refusal: update_registration.QuestionRecord | None = None, sets_sentence: bool = False,
                   closer: str = "", keep_changes_open: bool = False) -> ListEdit:
    store = item_store(keeper) if locked_store is None else locked_store.records()
    if store.owner != keeper:
        raise RuntimeError("The List write lock is for another keeper.")
    _ = store.path(identity)
    allocate = isinstance(page_action, _AllocateFoundWork)
    with (_item_question_lock(store, identity, finish_answers=locked_store is None and not allocate),
          _list_allocation(store) if allocate
          else store.locked() if locked_store is None else nullcontext()):
        if assigned_to is AllItems.INCLUDED:
            item = list_records.load(keeper, identity)
        else:
            fields, body = store.read(identity)
            if isinstance(assigned_to, ListOwnerUpdateCaller):
                if fields.get("owner") != assigned_to.member.id:
                    raise ListError(f"{identity} belongs to another owner. An owner can change only its own items.")
            elif not producer_update_allowed(staff_id(fields.get("producer", keeper), "producer"), assigned_to):
                raise ListError(f"{identity} is assigned to another producer. "
                                + "A producer can change only its own items.")
            item = read_item(store, identity, fields, body)
        request = page_action
        if isinstance(page_action, _AllocateFoundWork):
            request = PageRequest(page_action.request, page_action.action, page_action.words)
        if isinstance(page_action, PageItemNotice):
            if page_action.action != ReportVerdict.NOT_FIXED and not page_action.words.strip():
                raise ListError("an item notice needs words")
            request = PageRequest(page_action.request, page_action.action, page_action.words, page_action.form_words,
                                  page_action.parked_until)
        if isinstance(request, PageRequest) and previous_page_request(item, request) is not NoPageRequest.ABSENT:
            return UnchangedEdit(item)
        if isinstance(what, list_records.QueueDone) and queue_row_ended(item, what.row):
            return UnchangedEdit(item)
        moment = now()
        changed = edit(item, moment)
        # The child inherits the owner and producer. A Sequence edit leaves the claim intact.
        if not allocate and (changed.state is ItemState.CLOSED or changed.agent_questions != item.agent_questions
                             or changed.owner != item.owner or changed.producer != item.producer):
            _check_found_claims(keeper, item)
        direct = isinstance(what, _FollowerStart)
        removed = item.blocked_by != changed.blocked_by and followers.removed_link(item, changed)
        if removed:
            changed = followers.clear_last_delay(item, changed)
        ended = False
        if (direct or removed) and _new_model(keeper):
            numbers = {link.number for link in (*item.blocked_by, *changed.blocked_by)}
            befores = wait_befores(keeper, numbers)
            if isinstance(what, _FollowerStart):
                ended = what.due(item, befores)
            else:
                ended = followers.removal_ends_wait(item, changed, befores)
            if ended:
                changed = followers.finish(item, changed, moment, _start_task)
            elif direct:
                return UnchangedEdit(item)
        if changed.owner != item.owner:
            changed = list_design.owner_changed(changed)
        if isinstance(what, list_records.QueueDone):
            done = ItemChange(moment, what, source)
            if changed == item:
                # Only the row ends. Keep the read mark and the time of the last update.
                changed = replace(item, log=(*item.log, done))
                validate_item(changed)
                _save(store, changed, previous_producer=item.producer)
                return SavedEdit(item, changed)
            follow = lambda _before, _after, _time: (done,)
            what = (FieldChange("Closed", {"closing_words": changed.closing_words})
                    if changed.state is ItemState.CLOSED else WORKING_CHANGE)
        if item.state is ItemState.CLOSED and review_keys and isinstance(what, ReviewLinksChanged):
            # List 2304. Only the link and its log entry change. Keep the time of the last work.
            _require_available_reviews(keeper, identity, review_keys, review_links)
            if changed == item:
                return UnchangedEdit(item)
            changed = replace(changed, log=(*item.log, ItemChange(moment, what, source)))
            validate_item(changed)
            if isinstance(review_links, LockedReviewLinks):
                review_links.reserve(keeper, changed, review_keys)
            _save(store, changed, previous_producer=item.producer)
            return SavedEdit(item, changed)
        if isinstance(what, MarkedRead) and changed.state is not item.state:
            question_move = QuestionMove.READ
        conversation = changed.conversation
        closing = changed.state is ItemState.CLOSED and (
            item.state is not ItemState.CLOSED or conversation is None or not waiting_work_questions(conversation, changed.closed))
        if (closing
                or (question_move is QuestionMove.READ and changed != item and conversation is not None
                    and conversation.origin is list_exchange.ConversationOrigin.FROM_NATE
                    and conversation.turn is list_exchange.ConversationTurn.NATE
                    and not list_questions.open_questions(changed))):
            changed = _close_conversation(changed)
        _require_question_move(item, question_move, changed.state,
                               working_prompt=changed.state is ItemState.CLOSED and working_question_to_nate(keeper, item))
        if changed.state is not item.state:
            changed = _with_working_eta(_settle_run_confirmations(changed, moment))
        if changed.agent_questions:
            changed = list_questions.settle(changed, moment, source)
        entries: list[ItemChange] = []
        kept_unread_since: Timestamp = NoTimestamp.UNSET
        schedule_changed = schedule_fields(item.schedule) != schedule_fields(changed.schedule)
        reads_question = question_move is QuestionMove.READ and isinstance(item.question_kind, QuestionItemKind)
        cutoff = reply_cutoff() if reply_cutoff is not None else NoTimestamp.UNSET
        asks_again = sets_sentence and bool(changed.needs_me_sentence) and not _open_sentence(item)
        if changed != item or schedule_changed or reads_question or isinstance(cutoff, datetime) or refusal is not None or asks_again:
            tags_changed = changed.tags != item.tags
            tags_only = (tags_changed and not asks_again and not schedule_changed and not reads_question
                         and replace(changed, tags=item.tags) == item)
            # A new type sorts the item and is no news for nate, as a tag is not.
            type_only = (changed.item_type != item.item_type and not schedule_changed and not reads_question
                         and replace(changed, item_type=item.item_type) == item)
            event = TagsChanged(changed.tags) if tags_only else what(changed) if callable(what) else what
            if (isinstance(event, FieldChange) and event.action == "Updated" and "blocked_by" in event.fields
                    and changed.blocked_by == item.blocked_by and _new_model(keeper)):
                logged = event.fields.copy()
                del logged["blocked_by"]
                event = replace(event, fields=logged)
            if isinstance(event, MarkedReadKeepingUpdates):
                kept_unread_since = item.log[event.first_unseen].time
            mark_fields = _mark_log_fields(item, changed)
            if ended or removed:
                mark_fields.update(followers.changed_fields(item, changed))
                if direct:
                    event = FieldChange("Updated", {})
            if (changed.state != item.state and isinstance(event, FieldChange) and event.action == "Updated"
                    and (item_type(changed) is ItemType.TASK or "blocked_by" in event.fields) and _new_model(keeper)):
                mark_fields.update(followers.changed_fields(item, changed))
                if changed.eta != item.eta:
                    mark_fields["eta"] = changed.eta
            if item.design != changed.design:
                mark_fields["design"] = changed.design
            if isinstance(event, FieldChange) and (schedule_changed or mark_fields):
                log_fields: LogFields = {**event.fields, **mark_fields}
                if event.action == "Updated" and _left_paused(item, changed) and item.eta != changed.eta:
                    log_fields["eta"] = changed.eta
                if schedule_changed:
                    log_fields["schedule"] = changed.schedule
                    if event.action != "Closed" and item.state != changed.state:
                        log_fields["state"] = changed.state
                    if event.action != "Closed" and item.parked_until != changed.parked_until:
                        log_fields["parked_until"] = changed.parked_until
                event = replace(event, fields=log_fields)
            elif mark_fields:
                entries.append(ItemChange(moment, FieldChange("Updated", mark_fields), source))
            # The log keeps the time of the read; a page read also keeps the last reply time it showed.
            if isinstance(event, MarkedRead) and isinstance(cutoff, datetime) and cutoff != moment:
                event = replace(event, through=cutoff)
            entries.append(ItemChange(moment, event, source))
            if tags_changed and not tags_only:
                entries.append(ItemChange(moment, TagsChanged(changed.tags), source))
            if follow is not None:
                entries.extend(follow(item, changed, moment))
            stays_unread = unread(changed) if callable(unread) else unread
            # A question made a work item drops its unread mark with its question kind.
            keep_reply_update = (not reads_question and question_move not in (QuestionMove.MAKE_WORK_ITEM, QuestionMove.TURN_INTO)
                                 and isinstance(item.question_kind, QuestionItemKind)
                                 and bool(unread_answer_ids(item)))
            unpauses_in_studio = isinstance(request, PageRequest) and request.action == "unpause"
            keep_link_unread = isinstance(event, ReviewLinksChanged) and (
                item.state is ItemState.CLOSED or source == _PUBLICATION_ROLLBACK_SOURCE)
            design_only = changed.design != item.design and replace(changed, design=item.design) == item
            preserve_unread = (isinstance(event, (list_records.AgentQuestionWithdrawn, list_records.AgentQuestionAnswered))
                               or question_move is QuestionMove.TURN_INTO
                               or design_only or tags_only or type_only or unpauses_in_studio or keep_link_unread
                               or (is_question_type(changed) and staff_field_update(event, source))
                               or keep_reply_update and not stays_unread)
            unread_since = (changed.unread_since if isinstance(cutoff, datetime)
                            else item.unread_since if keep_unread or preserve_unread
                            else moment if stays_unread else NoTimestamp.UNSET)
            changed = replace(changed, updated=moment, unread_since=unread_since)
            if (isinstance(event, FieldChange) and event.action == "Updated"
                    and event.fields.get("state") == ItemState.DELIVERED
                    and changed.parked_until is ParkUntilDelivered.DELIVERED):
                changed = replace(changed, parked_until=NoTimestamp.UNSET)
                entries.append(ItemChange(moment, UnparkedForDelivery(ItemDelivered.RECORDED), source))
        if isinstance(request, PageRequest):
            notice: PageFeedback | NoPageRequest = NoPageRequest.ABSENT
            if isinstance(page_action, PageItemNotice) and (
                    entries or page_action.action is ReportVerdict.NOT_FIXED
                    or page_action.action == "park" and page_action.origin is PageNoticeOrigin.STUDIO):
                notice = PageFeedback(page_action.request, page_action.words, action=page_action.action,
                                       form_words=request.form_words, parked_until=request.parked_until,
                                       recipient=page_action.recipient, origin=page_action.origin)
                if page_action.action == ReportVerdict.NOT_FIXED:
                    owner = item.owner
                    additional = () if isinstance(owner, UnassignedOwner) else (owner,)
                    notice = replace(notice, recipient=item.producer, additional_recipients=additional)
            elif request.action == "read" and item.question_kind is not NoQuestionItem.ORDINARY:
                if request.words:
                    recipient = (ListQuestionRouting(staff.snapshot()).item_followup_receiver(keeper, item).identity
                                 if read_recipient is ReadCurrentRecipient.CURRENT else read_recipient)
                    notice = PageFeedback(request.request, request.words, action="read", form_words=request.words,
                                          recipient=recipient,
                                          origin=PageNoticeOrigin.STUDIO)
                    action_words = ""
                else:
                    entries.insert(0, ItemChange(moment, request, PAGE_SOURCE))
            elif request.action == "read" and _cleared_needs_me(item, changed):
                notice = _next_step_notice(keeper, request.request, "nate read", changed, form_words=request.words)
            elif request.action == "unpark":
                reason = (UnparkNoChangeReason.EXPIRED if isinstance(item.parked_until, datetime)
                          else UnparkNoChangeReason.NO_ACTIVE_PARKING)
                entries.insert(0, ItemChange(moment, UnparkNoChangeReceipt(request, reason), PAGE_SOURCE))
            else:
                entries.insert(0, ItemChange(moment, request, PAGE_SOURCE))
            if isinstance(notice, PageFeedback):
                if action_words and notice.recipient_id(keeper) == item.producer:
                    notice = replace(notice, words=new_item_dialog.append_feedback(notice.words, action_words),
                                     carries_action_words=True)
                    action_words = ""
                if notice.action == "read" and changed.conversation is not None:
                    conversation = changed.conversation
                    message = list_exchange.Message(f"read/{notice.request}", list_exchange.Nate.USER, notice.words,
                                                   moment, conversation.messages[-1].id, f"read/{notice.request}",
                                                   list_exchange.ConversationAction.MARK_READ,
                                                   list_exchange.SendIntent(notice.recipient_id(keeper), notice.request))
                    changed = replace(changed, conversation=conversation.append(message))
                entries.append(ItemChange(moment, notice, PAGE_SOURCE))
            if action_words and not any(isinstance(entry.what, PageFeedback) and entry.what.carries_action_words
                                        for entry in entries):
                entries.append(ItemChange(moment, _action_words_feedback(item, request.request, item.producer, action_words),
                                          PAGE_SOURCE))
        read_closes = question_move is QuestionMove.READ and item.state is not ItemState.CLOSED and changed.state is ItemState.CLOSED
        ids = open_question_ids(item) if read_closes else frozenset[str]()
        holders = review_links.holders(review_keys) if isinstance(review_links, LockedReviewLinks) else None
        with (_question_locks(store.path(identity), ids, wait=False),
              _assign_review_keys(store, identity, review_keys, holders) if review_keys else nullcontext()):
            notify_owner = followers.needs_notice(changed) if ended else direct
            if not entries and not (ended and notify_owner):
                return UnchangedEdit(item)
            if isinstance(item.question_kind, QuestionItemKind):
                new_log = tuple(entries)
                ask_or_park = [index for index in range(len(new_log)) if ask_or_park_change(new_log, index)]
                if ask_or_park:
                    seen_update = unread_update(item)
                    for index in ask_or_park:
                        entry = entries[index]
                        entries[index] = QuestionAskOrParkChange(entry.time, entry.what, entry.source, seen_update)
            if isinstance(request, PageRequest) and request.action != "work-on-now":
                for index, entry in enumerate(entries):
                    if isinstance(entry.what, PageFeedback):
                        entries[index] = replace(entry, what=save_words_recipients(changed, entry.what))
            changed = replace(changed, log=(*changed.log, *entries),
                              unread_since=kept_unread_since if isinstance(kept_unread_since, datetime)
                              else changed.unread_since)
            if notify_owner and not isinstance(changed.owner, UnassignedOwner):
                notice = PageFeedback(f"list-follower:{keeper}:{identity}:{secrets.token_hex(16)}",
                                      _start_words(keeper, changed, item.blocked_by),
                                      action="follower-start", recipient=changed.owner)
                saved_notice = ItemChange(moment, notice, PAGE_SOURCE)
                # Keep the new start as the last event while its notice waits for delivery.
                changed = replace(changed, log=(*changed.log[:-1], saved_notice, changed.log[-1]) if entries
                                  else (*changed.log, saved_notice))
            changed = _record_cleared_question_updates(item, changed, moment)
            if _new_model(keeper):
                changed = step_events.transition(item, changed, moment, source)
            if not keep_changes_open:
                changed = _close_changes(store, item, changed, closer)
            validate_item(changed)
            if changed.producer != item.producer or item.state == ItemState.CLOSED and changed.state != ItemState.CLOSED:
                _require_active_producers((changed.producer,), staff.authority_snapshot())
            if refusal is not None and _refusal_prompt(item) != (
                    update_registration.staff_question_source_key(refusal),
                    update_registration.staff_question_exchange_id(refusal.item)):
                raise ActionChanged("The refusal question changed. Open the item again.")
            try:
                with (update_registration.save_studio_refusal_end(refusal, moment, source) if refusal is not None
                      else nullcontext()):
                    if isinstance(request, PageRequest):
                        changed = _save_page_request(store, keeper, changed, request)
                    else:
                        if isinstance(review_links, LockedReviewLinks):
                            # A handoff can fail after the item already holds the keys.
                            review_links.reserve(keeper, changed, review_keys)
                        _save_ask_changes(store, item, changed)
            except update_registration.RegistrationFailure as error:
                if refusal is None:
                    raise
                raise ListError(str(error)) from error
            saved = SavedEdit(item, changed)
    return saved


def _open(item: ListItem) -> None:
    if item.state == ItemState.CLOSED:
        raise ActionChanged(f"{item.id}: reopen the Closed item before changing it")


class RepairCheckRefused(ListError):
    """The List rejected this request before saving its verdict."""

    def __init__(self, request: str, reason: str) -> None:
        super().__init__(reason)
        self.request: str = request


# Use the same edge whitespace in Python and the List form.
REPORT_WORD_WHITESPACE = ("\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
                          "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000")


# Works on a Delivered report closes it (item 941).
WORKS_CLOSING_WORDS = "Works"


def check_report(keeper: staff.StaffId, identity: str, verdict: ReportVerdict, words: str, *,
                 request: str, revision: RepairRevision | NoRepairRevision) -> ListItem:
    """Save nate's verdict and any pending message in one List write."""
    verdict_label = "Works" if verdict is ReportVerdict.WORKS else "Not fixed"
    if verdict is ReportVerdict.NOT_FIXED:
        words = words.strip(REPORT_WORD_WHITESPACE)

    guarded = open_question_ids(list_records.load(keeper, identity)) if verdict is ReportVerdict.WORKS else frozenset[str]()

    def check(item: ListItem, moment: datetime) -> ListItem:
        if verdict is ReportVerdict.WORKS and not open_question_ids(item) <= guarded:
            raise ActionChanged("The open question changed. Check the item again.")
        if not isinstance(revision, RepairRevision) or revision != item.repair_revision:
            raise ActionChanged("The repair changed. Open the item and check it again.")
        bug = item_type(item) is ItemType.BUG
        if not bug and (words or verdict is ReportVerdict.NOT_FIXED) and isinstance(item.owner, UnassignedOwner):
            raise RepairCheckRefused(request, f"Assign an owner before sending {verdict_label}.")
        if verdict is ReportVerdict.NOT_FIXED:
            if item.state is not ItemState.DELIVERED:
                return item
            return replace(item, state=ItemState.WORKING, next_step="")
        status = item.latest_status
        if item.state is ItemState.DELIVERED:
            repaired = item.state_entered
            facts = DeliveryFacts(item.next_step or item.title, "",
                                  f"nate pressed Works on {shown_time(moment, labeled=True)}")
            live = repaired if isinstance(repaired, datetime) else moment
            status = delivery_status(facts, f"Live since {shown_time(live, labeled=True)}")
        schedule = NoSchedule.UNSET if bug else item.schedule
        if bug:
            item = _archive_unanswered_questions(item, moment, PAGE_SOURCE)
        elif item.conversation is not None:
            # A question outside the conversation stays open for an answer after a reopen.
            asked = {message.local_question for message in item.conversation.messages}
            outside = tuple(question for question in item.questions
                            if question.answer is None and question.question_id not in asked)
            item = _archive_unanswered_questions(
                replace(item, questions=tuple(q for q in item.questions if q not in outside)), moment, PAGE_SOURCE)
            item = replace(item, questions=(*item.questions, *outside))
        return replace(item, state=ItemState.CLOSED, closed=moment, closing_words=WORKS_CLOSING_WORDS, closed_by=PAGE_SOURCE,
                       latest_status=status, next_step=NOTHING_OPEN, parked_until=NoTimestamp.UNSET, schedule=schedule)

    def event(item: ListItem) -> FieldChange:
        if verdict is ReportVerdict.NOT_FIXED:
            return FieldChange("Updated", {"state": item.state, "next_step": item.next_step, "eta": item.eta})
        return FieldChange("Closed", {"closing_words": item.closing_words, "latest_status": item.latest_status,
                                      "next_step": item.next_step})

    def works_words(before: ListItem, _: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        if verdict is ReportVerdict.NOT_FIXED or not words:
            return ()
        recipient = before.producer if isinstance(before.owner, UnassignedOwner) else before.owner
        notice = _action_words_feedback(before, request, recipient, words, label="Works")
        return (ItemChange(moment, notice, PAGE_SOURCE),)

    action = (PageItemNotice(request, words, ReportVerdict.NOT_FIXED, origin=PageNoticeOrigin.STUDIO)
              if verdict is ReportVerdict.NOT_FIXED else PageRequest(request, ReportVerdict.WORKS, words))
    with _question_locks(item_store(keeper).path(identity), guarded):
        result = _change(keeper, identity, check, event, PAGE_SOURCE, unread=False, page_action=action, follow=works_words)
    return result.item


def make_top_priority(keeper: staff.StaffId, identity: str, *,
                      assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
                      page_request: str | NoPageRequest = NoPageRequest.ABSENT) -> ListItem:
    """Make an open item the top priority item of its producer. A producer names only its own items."""
    with item_store(keeper).locked() if page_request is not NoPageRequest.ABSENT else nullcontext():
        item = list_records.load(keeper, identity)
        if page_request is not NoPageRequest.ABSENT and isinstance(action_words_notice(item, page_request), PageFeedback):
            raise ListError("this request already has different words")
        if item.state == ItemState.CLOSED:
            raise ActionChanged(f"{item.id} is Closed. Only an open item can be the top priority item.")
        if assigned_to is not AllItems.INCLUDED and item.producer != assigned_to:
            raise ListError(f"{item.id} is assigned to another producer")
        try:
            _ = staff.set_producer_top_item(item.producer, staff.TopItem(item.number))
        except (staff.StaffRefused, staff.StaffNotFound) as error:
            raise ListError(f"{item.id}: {error}") from error
        return item


@dataclass(frozen=True)
class ObservedTopPriority:
    producer: staff.StaffId
    revision: staff.PriorityRevision | staff.LegacyTopPriority


class ReadCurrentPriority(Enum):
    AT_COMMAND = "read the current priority for a List command"


def clear_top_priority(keeper: staff.StaffId, identity: str, *,
                       assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
                       observed: ObservedTopPriority | ReadCurrentPriority = ReadCurrentPriority.AT_COMMAND,
                       user_words: str | None = None) -> ListItem:
    """Clear the observed priority while the List assignment stays locked."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        if assigned_to is not AllItems.INCLUDED and item.producer != assigned_to:
            raise ListError(f"{item.id} is assigned to another producer")
        if isinstance(observed, ObservedTopPriority):
            if observed.producer != item.producer:
                raise ActionChanged(f"{item.id}: The producer changed. Open the item again.")
            expected = staff.TopItem(item.number, observed.revision)
        else:
            producer = staff.authority_snapshot().by_id(item.producer)
            current = producer.top_item if producer is not None else staff.NoTopItem()
            if user_words is not None and isinstance(current, staff.TopItem) and current.number != item.number:
                assert producer is not None
                raise ActionChanged(f"{item.id}: {producer.name} has a different top priority item")
            revision = current.revision if isinstance(current, staff.TopItem) else staff.LegacyTopPriority.UNVERSIONED
            expected = staff.TopItem(item.number, revision)
        if user_words is not None:
            notice = _action_words_feedback(item, secrets.token_hex(16), item.producer, user_words,
                                            label="clear top priority", origin=PageNoticeOrigin.CLI)
            item = _publish_priority_words(store, item, notice, NoPageRequest.ABSENT)
        try:
            _ = staff.clear_producer_top_item(item.producer, expected)
        except (staff.StaffRefused, staff.StaffNotFound) as error:
            raise ListError(f"{item.id}: {error}") from error
        return item


def _without_evidence_block(evidence: str, start: int, end: int) -> str:
    before = re.sub(r"(?:\r?\n[ \t]*)+\Z", "", evidence[:start])
    if not before.strip():
        before = ""
    after = re.sub(r"\A(?:[ \t]*\r?\n)+", "", evidence[end:])
    return before + (("\n\n" if before else "") + after if after.strip() else "")


def _without_checkins_copy(evidence: str) -> str:
    marker = re.search(r"(?m)^Source checkins\.json item:\r?\n", evidence)
    if marker is None:
        return evidence
    tail = evidence[marker.end():]
    copied_text = tail.lstrip()
    try:
        copied, end = cast(tuple[object, int], json.JSONDecoder().raw_decode(copied_text))
    except ValueError:
        return evidence
    if not isinstance(copied, dict) or re.match(r"[ \t]*(?:\r?\n|\Z)", copied_text[end:]) is None:
        return evidence
    return _without_evidence_block(evidence, marker.start(), marker.end() + len(tail) - len(copied_text) + end)


def _without_row_copy(evidence: str, number: int) -> str:
    heading = (rf"(?m)^## {number}\. [^\r\n]+\r?\n(?:[ \t]*\r?\n)+"
               + r"\*\*List state:\*\*[^\r\n]*\r?\n(?:[ \t]*\r?\n)+(?=- \*\*[^*\r\n]+:\*\*)")
    for match in reversed(list(re.finditer(heading, evidence))):
        end = match.end()
        for line in evidence[end:].splitlines(keepends=True):
            if line.strip() and re.match(r"(?:- \*\*[^*\r\n]+:\*\*|(?: {2,}|\t)[ \t]*\S)", line) is None:
                break
            end += len(line)
        evidence = _without_evidence_block(evidence, match.start(), end)
    return evidence


def clean_evidence(keeper: staff.StaffId, *, source: str) -> tuple[int, int]:
    """Remove migration copies from each record's Evidence section."""
    validate_log_line(source, "source")
    store = item_store(keeper)
    changed = unchanged = 0
    with store.locked():
        for item in read_records_for_write(keeper):
            evidence = _without_checkins_copy(item.evidence)
            cleaned = _without_row_copy(evidence, item.number)
            if cleaned == item.evidence:
                unchanged += 1
                continue
            moment = now()
            entries: list[ItemChange] = []
            if evidence != item.evidence:
                entries.append(ItemChange(moment, EvidenceCopyRemoved("checkins.json"), source))
            if cleaned != evidence:
                entries.append(ItemChange(moment, EvidenceCopyRemoved("the List row"), source))
            _save(store, replace(item, evidence=cleaned, updated=moment, log=(*item.log, *entries)))
            changed += 1
    return changed, unchanged


@dataclass(frozen=True)
class ListPictureLinksChanged:
    keeper: staff.StaffId
    item: str
    deleted_pictures: tuple[str, ...]


@dataclass(frozen=True)
class PictureLinkCleanupFailure:
    keeper: staff.StaffId
    item: str
    reason: str

    def message(self) -> str:
        return f"{self.item} ({self.keeper}): {self.reason}"


@dataclass(frozen=True)
class PictureLinkCleanup:
    changes: tuple[ListPictureLinksChanged, ...] = ()
    failures: tuple[PictureLinkCleanupFailure, ...] = ()


_LOG_LINK_REFERENCES = frozenset(("source_key", "exchange_id", "request", "go_id", "keys", "delivered_change"))


def _map_legacy_log_text(content: LegacyFieldChange, transform: Callable[[str], str]) -> str:
    if content.action in ("Added", "Updated"):
        return picture_links.map_quoted_text(content.note, transform)
    return transform(content.note)


def _map_log_text(value: object, transform: Callable[[str], str]) -> object:
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, dict):
        return {key: text if key in _LOG_LINK_REFERENCES else _map_log_text(text, transform)
                for key, text in cast(dict[str, object], value).items()}
    if isinstance(value, tuple):
        return tuple(_map_log_text(text, transform) for text in cast(tuple[object, ...], value))
    if isinstance(value, list):
        return [_map_log_text(text, transform) for text in cast(list[object], value)]
    return value


def _rewrite_item_picture_links(item: ListItem, rewrite: Callable[[str], picture_links.RewrittenPictureLinks]
                                ) -> tuple[ListItem, tuple[str, ...]]:
    pictures: list[str] = []

    def clean(text: str) -> str:
        change = rewrite(text)
        pictures.extend(change.deleted_pictures)
        return change.text

    def read_schedule(raw: object) -> Schedule:
        return decode_schedule(raw, lambda: item.schedule.run_allowance if isinstance(item.schedule, ScheduledSeries)
                              else series_run_limit())

    def clean_request_words(text: str) -> str:
        return picture_links.map_request_words(text, clean)

    def clean_log(entry: ItemChange) -> ItemChange:
        event = entry.what
        if isinstance(event, list_records.FormatEvent):
            return entry
        if isinstance(event, LegacyFieldChange):
            note = _map_legacy_log_text(event, clean)
            if note == event.note:
                return entry
            saved = {"note": note}
        elif isinstance(event, ChangeVerdict):
            words = clean(event.words)
            return replace(entry, what=ChangeVerdict(event.evidence_key, words)) if words != event.words else entry
        elif isinstance(event, TagsChanged):
            tags = tuple(dict.fromkeys(Tag(clean(tag.text)) for tag in event.tags))
            return replace(entry, what=TagsChanged(tags)) if tags != event.tags else entry
        elif isinstance(event, str):
            text = clean(event)
            if text != event and not isinstance(entry, ImageAnswerChange):
                validate_log_line(text, "log text")
            return replace(entry, what=text) if text != event else entry
        else:
            fields = _log_content(event)
            transform = clean_request_words if isinstance(event, PageActivity) else clean
            if isinstance(event, FieldChange):
                values = cast(dict[str, object], fields["fields"])
                saved = {**fields, "fields": {
                    key: _map_log_text(value, transform) if key in list_records.DISPLAY_LOG_FIELDS
                    and key not in _LOG_LINK_REFERENCES else value for key, value in values.items()}}
            else:
                saved = cast(dict[str, object], _map_log_text(fields, transform))
            if saved == fields:
                return entry
        line = "- " + json.dumps({"time": entry.time.isoformat(), "source": entry.source, **saved}, ensure_ascii=False)
        changed = list_records.read_log_line(line, item.number, read_schedule)
        if type(changed.what) is not type(event):
            raise ListError("picture link cleanup changed the Log entry type")
        return replace(entry, what=changed.what)

    item = list_records.map_reports(item, lambda report: replace(report, words=clean(report.words)))
    changed = replace(item, title=clean(item.title), next_step=clean(item.next_step),
                      latest_status=clean(item.latest_status), evidence=clean(item.evidence),
                      done_when=clean(item.done_when), needs_me_sentence=clean(item.needs_me_sentence),
                      closing_words=clean(item.closing_words), description=clean(item.description),
                      log=tuple(clean_log(entry) for entry in item.log))
    return changed, tuple(pictures)


def _save_picture_link_cleanup(store: record_store.NumberedRecords, item: ListItem) -> None:
    validate_item_text(item)
    # The handoff keys stay the same. A later index read can refresh the folder stamp.
    _publish_item(store, item, _item_text(item))


def clean_picture_links(candidate: Callable[[bytes], bool], rewrite: Callable[[str], picture_links.RewrittenPictureLinks],
                        *, write: bool) -> PictureLinkCleanup:
    """Find and clean picture links in every List folder."""
    root = record_store.state_root()
    if not record_store.saved_path_exists(root):
        return PictureLinkCleanup()
    changes: list[ListPictureLinksChanged] = []
    failures: list[PictureLinkCleanupFailure] = []
    seen: set[Path] = set()
    with record_store.list_destination_lock() if write else nullcontext():
        for owner in sorted(root.iterdir()):
            if owner.is_symlink() or not owner.is_dir():
                continue
            store = item_store(staff.StaffId(owner.name))
            folder = store.folder()
            if not folder.is_dir() or (physical := record_store.folder_identity(folder)) in seen:
                continue
            seen.add(physical)
            with store.locked() if write else nullcontext():
                with os.scandir(folder) as scan:
                    entries = sorted(scan, key=lambda entry: entry.name)
                for entry in entries:
                    identity = entry.name.removesuffix(".md")
                    if identity == entry.name or not store.valid_id(identity):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        with open(entry.path, "rb") as stream:
                            text = stream.read()
                        if not candidate(text):
                            continue
                        fields, body = store.parse_text(identity, text.decode())
                        item = read_item(store, identity, fields, body)
                        changed, pictures = _rewrite_item_picture_links(item, rewrite)
                        if not pictures:
                            continue
                        if write:
                            _save_picture_link_cleanup(store, changed)
                        changes.append(ListPictureLinksChanged(store.owner, identity, pictures))
                    except (OSError, ValueError, KeyError, TypeError, RecursionError, staff.StaffRefused) as error:
                        reason = " ".join(str(error).removeprefix(f"{identity}: ").splitlines())
                        failures.append(PictureLinkCleanupFailure(store.owner, identity, reason))
    return PictureLinkCleanup(tuple(sorted(changes, key=lambda row: (row.keeper, int(row.item[1:])))),
                              tuple(sorted(failures, key=lambda row: (row.keeper, int(row.item[1:])))))


def _require_schedule_selection(
        schedule: Schedule, scope: ScheduleScope,
        expected: ScheduleExpectation | UseCurrentSchedule = UseCurrentSchedule.AT_WRITE, *,
        uses_selected_start: bool = False) -> None:
    if isinstance(expected, ScheduleExpectation):
        if expected.revision and expected.revision != schedule_revision(schedule):
            if isinstance(schedule, ScheduledSeries) and (uses_selected_start or scope in (ScheduleScope.THIS, ScheduleScope.FOLLOWING)):
                _require_expected_run(schedule.next_run(), expected)
            raise ScheduleSelectionChanged("The schedule changed. Open the item again.")
        if scope in (ScheduleScope.THIS, ScheduleScope.FOLLOWING) and not isinstance(schedule, ScheduledSeries):
            raise ScheduleSelectionChanged("The series changed. Open the item again.")
    if isinstance(schedule, ScheduledSeries):
        if scope is ScheduleScope.UNSPECIFIED:
            raise ListError("use --scope this, following, or all for a repeated item")
    elif scope is not ScheduleScope.UNSPECIFIED:
        raise ListError("--scope needs a repeated item")


def _require_expected_run(selected: SeriesRun | repeat_rule.NoNextRun,
                          expected: ScheduleExpectation | UseCurrentSchedule) -> None:
    if isinstance(expected, ScheduleExpectation):
        number = selected.number if isinstance(selected, SeriesRun) else selected
        if number != expected.run_number:
            raise ScheduleSelectionChanged("The next run changed. Open the item again.")


def _pending_series_run(series: ScheduledSeries,
                        expected: ScheduleExpectation | UseCurrentSchedule) -> SeriesRun:
    selected = series.next_run()
    _require_expected_run(selected, expected)
    if not isinstance(selected, SeriesRun):
        raise ListError("the series has no next run. Use --scope all")
    return selected


def _require_following_run(series: ScheduledSeries) -> None:
    if not series.finished_runs:
        raise ListError("--scope following is available from the second run. Use --scope all until a run occurs")


def _replace_series_run(series: ScheduledSeries, number: int, run: ScheduledRun | SkippedRun) -> ScheduledSeries:
    exceptions = tuple(entry for entry in series.exceptions if entry.number != number)
    return replace(series, exceptions=(*exceptions, RunException(number, run)))


def _edit_all_runs(series: ScheduledSeries, run: ScheduledRun,
                   rule: repeat_rule.RepeatRule, *, change_words: bool) -> ScheduledSeries:
    same_pattern = replace(rule, end=series.rule.end) == series.rule
    same_start = schedule_time_text(run.start) == schedule_time_text(series.first.start)
    exceptions = tuple(
        replace(entry, run=replace(entry.run, words=run.words))
        if change_words and isinstance(entry.run, ScheduledRun) and entry.number not in series.finished_runs
        else entry
        for entry in series.exceptions
        if isinstance(entry.run, SkippedRun) or (same_pattern and same_start)
    )
    following_runs = UseRuleEnd.RULE if rule != series.rule else series.following_runs
    return replace(series, first=run, rule=rule, exceptions=exceptions, following_runs=following_runs)


def _split_series(series: ScheduledSeries, selected: SeriesRun, pending: ScheduledRun, edits: ScheduleChanges,
                  rule: repeat_rule.RepeatRule, moment: datetime, *, compact_completed_prefix: bool) -> ScheduledSeries:
    instant = validate_schedule_time(pending.start)
    if instant < moment.astimezone(UTC):
        raise ListError("choose a time on or after now for this and following runs")
    reanchors = (instant != selected.run.start.astimezone(UTC)
                 or pending.start.tzinfo != series.first.start.tzinfo
                 or replace(rule, end=series.rule.end) != series.rule)
    if not reanchors:
        first = replace(series.first, words=edits.get("words", series.first.words))
        changed = _edit_all_runs(series, first, rule, change_words="words" in edits)
        if "words" in edits:
            earlier = tuple(RunException(run.number, run.run) for run in series.runs()
                            if run.number < selected.number and run.run.words != first.words)
            earlier_numbers = {entry.number for entry in earlier}
            changed = replace(changed, exceptions=(
                *(entry for entry in changed.exceptions if entry.number not in earlier_numbers), *earlier))
        if (compact_completed_prefix and edits.keys() == {"words"} and changed != series
                and series.following_runs is UseRuleEnd.RULE
                and len(series.finished_runs) == selected.number - 1
                and max(series.finished_runs, default=0) < selected.number
                and schedule_time_text(pending.start) == schedule_time_text(selected.original)):
            # Keep the same cadence and allowance after a completed prefix.
            end = rule.end
            if isinstance(end, repeat_rule.RunCount):
                rule = replace(rule, end=repeat_rule.RunCount(series.pending_count(end)))
            return replace(changed, first=pending, rule=rule, run_number_offset=selected.number - 1,
                           exceptions=tuple(entry for entry in changed.exceptions if entry.number > selected.number))
        end = rule.end
        different_end = end != series.rule.end
        if "repeat" not in edits or (not different_end and isinstance(end, repeat_rule.RepeatUntilLimit)):
            return changed
        # COUNT in a following edit measures pending runs from the selected run.
        changes_count = isinstance(end, repeat_rule.RunCount) and end.count != series.pending_count(end)
        run_allowance = series_run_limit() if different_end or changes_count else series.run_allowance
        retained = series.select_following_runs(selected, rule, run_allowance)
        return replace(changed, run_allowance=run_allowance, following_runs=retained)

    first = ScheduledRun(pending.start, edits.get("words", series.first.words))
    settled = series.finished_runs | series.skipped_runs
    run_number_offset = max(selected.number - 1, max(settled, default=0))
    exceptions = tuple(entry for entry in series.exceptions if isinstance(entry.run, SkippedRun))
    if "repeat" not in edits and isinstance(rule.end, repeat_rule.RunCount):
        rule = replace(rule, end=repeat_rule.RunCount(series.pending_count(rule.end)))
    following = replace(series, first=first, rule=rule, run_number_offset=run_number_offset, exceptions=exceptions,
                        run_allowance=series_run_limit(), following_runs=UseRuleEnd.RULE)
    if schedule_fields(pending) != schedule_fields(first):
        following = _replace_series_run(following, run_number_offset + 1, pending)
    return following


def _schedule_edit(schedule: Schedule, edits: ScheduleChanges, scope: ScheduleScope, moment: datetime, *,
                   repeat_zone: ZoneInfo | RepeatInSelectedRunZone,
                   expected: ScheduleExpectation | UseCurrentSchedule = UseCurrentSchedule.AT_WRITE) -> Schedule:
    uses_selected_start = "repeat" in edits and "start" not in edits
    _require_schedule_selection(schedule, scope, expected, uses_selected_start=uses_selected_start)

    def edited_run(run: ScheduledRun, rule: repeat_rule.RepeatRule | RemoveRepeat) -> ScheduledRun:
        start = edits.get("start", run.start)
        if isinstance(rule, repeat_rule.RepeatRule):
            if "repeat" in edits:
                zone = repeat_zone if isinstance(repeat_zone, ZoneInfo) else run.start.tzinfo
            else:
                assert isinstance(schedule, ScheduledSeries)
                zone = schedule.first.start.tzinfo
            assert zone is not None
            start = start.astimezone(zone)
        return ScheduledRun(start, edits.get("words", run.words), edits.get("start_feedback", run.start_feedback))

    if isinstance(schedule, NoSchedule):
        if "start" not in edits or "words" not in edits:
            raise ListError("use --start and --do for a new schedule")
        schedule = ScheduledRun(edits["start"], edits["words"])
    if isinstance(schedule, ScheduledRun):
        rule = edits.get("repeat", RemoveRepeat.KEEP_ONE_RUN)
        run = edited_run(schedule, rule)
        return ScheduledSeries(run, rule, series_run_limit()) if isinstance(rule, repeat_rule.RepeatRule) else run

    if scope is ScheduleScope.THIS:
        if "repeat" in edits:
            raise ListError("change a repeat rule with --scope following or all")
        selected = _pending_series_run(schedule, expected)
        run = edited_run(selected.run, RemoveRepeat.KEEP_ONE_RUN)
        if schedule_fields(run) == schedule_fields(selected.run):
            return schedule
        if validate_schedule_time(run.start) < moment.astimezone(UTC):
            raise ListError("choose a time on or after now for this run")
        return _replace_series_run(schedule, selected.number, run)

    rule = edits.get("repeat", schedule.rule)
    if scope is ScheduleScope.FOLLOWING:
        selected = _pending_series_run(schedule, expected)
        _require_following_run(schedule)
        if isinstance(rule, repeat_rule.RepeatRule):
            return _split_series(schedule, selected, edited_run(selected.run, rule), edits, rule, moment,
                                 compact_completed_prefix=isinstance(expected, ScheduleExpectation))
        base = selected.run
    else:
        base = schedule.first
        if rule is RemoveRepeat.KEEP_ONE_RUN or (
                uses_selected_start and isinstance(expected, ScheduleExpectation)):
            selected = schedule.next_run()
            _require_expected_run(selected, expected)
            if isinstance(selected, SeriesRun):
                base = selected.run if rule is RemoveRepeat.KEEP_ONE_RUN else replace(base, start=selected.run.start)
            elif rule is RemoveRepeat.KEEP_ONE_RUN and "start" not in edits:
                raise ListError("the series has no next run. Use --scope all with a new start")

    run = edited_run(base, rule)
    if rule is RemoveRepeat.KEEP_ONE_RUN:
        if validate_schedule_time(run.start) < moment.astimezone(UTC):
            raise ListError("choose a time on or after now for the one scheduled run")
        return run
    changed = _edit_all_runs(schedule, run, rule, change_words="words" in edits)
    if changed.rule != schedule.rule or schedule_time_text(changed.first.start) != schedule_time_text(schedule.first.start):
        return replace(changed, run_allowance=series_run_limit())
    return changed


def _remove_schedule(schedule: Schedule, scope: ScheduleScope,
                     expected: ScheduleExpectation | UseCurrentSchedule = UseCurrentSchedule.AT_WRITE, *,
                     words: str = "") -> Schedule:
    _require_schedule_selection(schedule, scope, expected)
    if not isinstance(schedule, ScheduledSeries) or scope is ScheduleScope.ALL:
        return NoSchedule.UNSET
    selected = _pending_series_run(schedule, expected)
    if scope is ScheduleScope.FOLLOWING:
        _require_following_run(schedule)
        return NoSchedule.UNSET
    series = _replace_series_run(schedule, selected.number, SkippedRun(words))
    series = replace(series, runs_used=series.runs_used + 1)
    return series if isinstance(series.next_run(), SeriesRun) else NoSchedule.UNSET


def _confirmation_wait() -> timedelta:
    settings = conf.read("the_list")
    wait = settings.origin("confirm_wait_minutes", conf.positive_whole)
    if not isinstance(wait, conf.UsableLiveValue):
        raise ListError(f"a scheduled run needs a valid confirm_wait_minutes in {settings.source}")
    try:
        return timedelta(minutes=wait.value)
    except OverflowError:
        raise ListError("confirm_wait_minutes is too large") from None


def _with_run_delivery(item: ListItem, delivery: RunDelivery, moment: datetime, *,
                       model: list_settings.Model = list_settings.Model.OLD,
                       uncertain: UncertainNotice | DeliveryUncertainty = DeliveryUncertainty.NONE) -> ListItem:
    log = list(item.log)
    if delivery.log_index == len(log):
        log.append(ItemChange(moment, delivery.log_text(), "the List"))
    else:
        log[delivery.log_index] = replace(log[delivery.log_index], what=delivery.log_text())
    if isinstance(uncertain, UncertainNotice):
        due = schedule_time_text(delivery.run.start)
        log.append(ItemChange(moment, f"Scheduled run due {due}. Delivery uncertain for {uncertain.kind}.", "the List"))
    if delivery.log_index == len(item.log):
        deliveries = (*item.run_deliveries, delivery)
    else:
        deliveries = tuple(delivery if other.key == delivery.key else other for other in item.run_deliveries)
    active = tuple(run for run in deliveries
                   if not isinstance(run.confirmation, RunResult) or any(notice.needs_check() for notice in run.notices))
    state = item.state
    if (not active and state is ItemState.WORKING and item.schedule is not NoSchedule.UNSET
            and delivery.confirmation is not RunResult.MANUALLY_SETTLED
            and not (model is list_settings.Model.NEW and item_type(item) in (ItemType.SCHEDULED, ItemType.TASK))):
        state = ItemState.SCHEDULED
    changed = replace(item, log=tuple(log), run_deliveries=active, state=state)
    if changed.log != item.log or state != item.state:
        changed = replace(changed, updated=moment, unread_since=moment)
    return changed


def _settle_run_confirmations(item: ListItem, moment: datetime) -> ListItem:
    for delivery in item.run_deliveries:
        # A close during the send settles the run, so the later save of the result changes nothing.
        closed_in_send = (item.state is ItemState.CLOSED
                          and ScheduledNotice(RunNotice.OWNER_START, NoticeState.SENDING) in delivery.notices)
        if closed_in_send or isinstance(delivery.confirmation, (AwaitingArrival, AwaitingConfirmation)):
            sent = delivery if isinstance(delivery.confirmation, AwaitingConfirmation) else delivery.end_hold()
            settled = replace(sent, confirmation=RunResult.MANUALLY_SETTLED)
            item = _with_run_delivery(item, settled, moment)
    return item


def _due_schedule(schedule: Schedule, moment: datetime, normal_window: timedelta) -> DueRuns | NoDueRun:
    instant = moment.astimezone(UTC)
    if isinstance(schedule, ScheduledRun) and schedule.start.astimezone(UTC) <= instant:
        return DueRuns((schedule,), NoSchedule.UNSET)
    if not isinstance(schedule, ScheduledSeries):
        return NoDueRun.YET
    due: list[SeriesRun] = []
    for run in schedule.runs():
        if run.run.start.astimezone(UTC) > instant:
            break
        due.append(run)
    if not due:
        return NoDueRun.YET
    remaining = schedule.finish_runs(run.number for run in due)
    following = remaining.next_run()
    cutoff = instant - normal_window
    missed = min(len(due) - 1, sum(run.run.start.astimezone(UTC) < cutoff for run in due))
    return DueRuns(tuple(run.run for run in due[missed:]),
                   remaining if isinstance(following, SeriesRun) else NoSchedule.UNSET,
                   tuple(run.run for run in due[:missed]))


def _prepare_scheduled_runs(item: ListItem, moment: datetime, normal_window: timedelta,
                            model: list_settings.Model) -> ListItem:
    if model is list_settings.Model.NEW and item_type(item) is ItemType.TASK and item.state is ItemState.QUEUED:
        return item
    for delivery in item.run_deliveries:
        confirmation = delivery.confirmation
        if isinstance(confirmation, AwaitingConfirmation) and moment >= confirmation.deadline:
            notices = (*delivery.notices, *(ScheduledNotice(kind) for kind in list_records.TIMEOUT_NOTICES))
            expired = replace(delivery, confirmation=RunResult.NOT_CONFIRMED, notices=notices)
            item = _with_run_delivery(item, expired, moment, model=model)
        elif (isinstance(confirmation, AwaitingArrival) and moment >= confirmation.report_at
              and delivery.owner != delivery.producer
              and all(notice.kind is not RunNotice.PRODUCER_HELD for notice in delivery.notices)):
            late = replace(delivery, notices=(*delivery.notices, ScheduledNotice(RunNotice.PRODUCER_HELD)))
            item = _with_run_delivery(item, late, moment, model=model)
    due = _due_schedule(item.schedule, moment, normal_window)
    if isinstance(due, NoDueRun):
        return item
    owner = item.owner
    if isinstance(owner, UnassignedOwner):
        print(f"the_list: {item.id}: assign a showrunner owner before this scheduled run starts", file=sys.stderr)
        return item
    missed = tuple(ItemChange(moment, f"Scheduled run due {schedule_time_text(run.start)}. Missed.", "the List")
                   for run in due.missed)
    before = item
    item = _with_working_eta(replace(item, state=ItemState.WORKING, schedule=due.remaining, log=(*item.log, *missed)))
    for run in due.starts:
        delivery = RunDelivery(secrets.token_hex(16), run, item.title, owner, item.producer, len(item.log),
                               AwaitingInstruction.OWNER, tuple(
                                   ScheduledNotice(kind) for kind in list_records.run_start_notices(owner, item.producer)))
        item = _with_run_delivery(item, delivery, moment, model=model)
    if model is list_settings.Model.NEW:
        item = step_events.transition(before, item, moment, "the List")
    return item


def confirm_scheduled(keeper: staff.StaffId, identity: str, caller: staff.StaffRow, *, run_key: str = "") -> None:
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        delivery = next((run for run in reversed(item.run_deliveries) if not run_key or run_key == run.key), None)
        if delivery is None:
            raise ListError("there is no matching scheduled run to confirm")
        if caller.id not in (delivery.owner, keeper):
            raise ListError("only the owner or the List producer can confirm a scheduled run")
        confirmation = delivery.confirmation
        moment = now()
        if confirmation is RunResult.CONFIRMED:
            return
        if confirmation is RunResult.MANUALLY_SETTLED:
            raise ListError("a manual state change settled the scheduled run")
        if isinstance(confirmation, (AwaitingInstruction, AwaitingArrival)):
            # Only the instruction gives the run key, so the key proves the arrival before the List saves it.
            if run_key != delivery.key or ScheduledNotice(RunNotice.OWNER_START, NoticeState.READY) in delivery.notices:
                raise ListError("the scheduled run is waiting for its owner instruction")
            delivery = delivery.end_hold()
        elif not isinstance(confirmation, AwaitingConfirmation) or moment >= confirmation.deadline:
            raise ListError("the confirmation time has passed")
        _save(store, _with_run_delivery(item, replace(delivery, confirmation=RunResult.CONFIRMED), moment,
                                        model=list_settings.read_model(store.folder())))


def _scheduled_notice_key(identity: str, delivery: RunDelivery, notice: RunNotice) -> str:
    return f"list-run:{identity}:{delivery.key}:{notice.name.lower()}"


class CopyRecord(Enum):
    """What the sender's records on this machine prove about the copy of a notice."""
    MAY_WAIT = auto()
    RECIPIENT_CLAIMED = auto()
    NO_PROOF = auto()


# The sender uses this address for its queue to the other machine. It does not name the recipient.
_PEER_QUEUE_PREFIX = "peer:"


def _copy_records() -> Callable[[str], CopyRecord]:
    """Give the copy record for a key. The first use reads the sender's records for all keys."""
    @cache
    def read_records() -> Callable[[str], CopyRecord]:
        from scripts.message import send

        try:
            states = send.read_key_states(require_readable=True)
        except (OSError, ValueError) as error:
            # A hold is the safe answer: a later check corrects it, and the producer hears of it at the report time.
            print(f"the_list: held instructions stay held, the sender's records are unreadable: {error}", file=sys.stderr)
            return lambda _: CopyRecord.MAY_WAIT

        def copy_record(key: str) -> CopyRecord:
            if send.copy_waits(states, key):
                return CopyRecord.MAY_WAIT
            state = states.get(key)
            # After a copy enters the queue to the other machine, only that machine knows if it arrived.
            if state is None or not state["last"] or any(slot.startswith(_PEER_QUEUE_PREFIX) for slot in state["last"]):
                return CopyRecord.NO_PROOF
            return CopyRecord.RECIPIENT_CLAIMED

        return copy_record

    return lambda key: read_records()(key)


def _scheduled_notice_command(identity: str, delivery: RunDelivery, notice: RunNotice) -> tuple[list[str], str]:
    """Return the sender command and the message for its stdin."""
    due = schedule_time_text(delivery.run.start)
    number = identity[1:]
    key = _scheduled_notice_key(identity, delivery, notice)
    repeat = ("--repeat-minutes", "52560000")
    if notice in START_NOTICES:
        heading = f"Scheduled List item {number} starts now: {delivery.title}"
        message = (f"{heading}\nDo this: {delivery.run.words}\nDue: {due}.\n"
                   f"Confirm with `{_LAUNCHER} confirm --id {identity} --run {delivery.key}`.")
        message = new_item_dialog.append_feedback(message, delivery.run.start_feedback)
    else:
        problem = ("did not reach its owner yet" if notice is RunNotice.PRODUCER_HELD else "has no confirmation")
        message = f"Scheduled List item {number} {problem}. {delivery.title} was due at {due}."
    recipient = delivery.owner if notice is RunNotice.OWNER_START else delivery.producer
    # The owner acts at the start time, so the instruction does not wait for a message group.
    return session_send.send_argv("--from", "the List", "--key", key, *repeat, "--to", f"staff:{recipient}",
                                  urgent=notice is RunNotice.OWNER_START), message


# Adopt and reap children that remain in the sender group after the sender exits.
_WAIT_FOR_SENDER_GROUP = r"""import os
import signal
import subprocess
import sys

sys.path.insert(0, sys.argv.pop(1))
from scripts.lib.descendants import adopt_descendants

if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN or not adopt_descendants():
    sys.exit("cannot reap the sender group")
report = int(sys.argv[1])
status = subprocess.call(sys.argv[2:])
os.write(report, f"{status} {os.fstat(1).st_size} {os.fstat(2).st_size}\n".encode())
os.close(report)
while True:
    try:
        os.waitpid(0, 0)
    except ChildProcessError:
        break
"""


@dataclass(frozen=True)
class ScheduledNoticeCapture:
    report: IO[bytes]
    output: IO[bytes]
    errors: IO[bytes]


def _scheduled_send_seconds() -> float:
    """Give each notice the full send.py budget. A session send takes about 6 s and can take 40 s."""
    return send_budget.seconds()


def _scheduled_send_budget_is_short(budget: float) -> bool:
    return budget < _scheduled_send_seconds()


def _send_scheduled_notice(identity: str, delivery: RunDelivery, notice: RunNotice,
                           capture: ScheduledNoticeCapture, on_started: Callable[[], None], *,
                           require_full_budget: bool) -> NoticeState:
    """Return the notice state after the send. READY means that the sender did not start."""
    # Keep the sender output available even if a child keeps its descriptors open.
    report, output, errors = capture.report, capture.output, capture.errors
    try:
        sender, message = _scheduled_notice_command(identity, delivery, notice)
        report_fd = report.fileno()
        command = [sys.executable, "-I", "-c", _WAIT_FOR_SENDER_GROUP,
                   str(Path(__file__).resolve().parents[2]), str(report_fd), *sender]
        environment = {**os.environ, "SEND_REPEAT_NOTICE_JOB": "1"}
        inherited_deadline = worker_lifecycle.effective_deadline()
        launch_time = monotonic()
        time_left = inherited_deadline - launch_time
        send_seconds = _scheduled_send_seconds()
        if time_left <= 0 or (require_full_budget and time_left < send_seconds):
            return NoticeState.READY
        budget = min(time_left, send_seconds)
        deadline = min(inherited_deadline, launch_time + send_seconds)
        # A file as stdin holds a message of any length before the sender starts.
        with tempfile.TemporaryFile() as words:
            _ = words.write(message.encode(errors="replace"))
            _ = words.seek(0)
            child = subprocess.Popen(["timeout", "--signal=KILL", "--kill-after=1", str(budget), *command],
                                     stdin=words, stdout=output, stderr=errors, start_new_session=True,
                                     pass_fds=(report_fd,), env=environment)
    except TimeoutError:
        return NoticeState.READY
    timed_out = False
    with child:
        on_started()
        try:
            _ = child.wait(timeout=max(0, deadline - monotonic()))
        except BaseException as error:
            with suppress(ProcessLookupError):
                process_group.send_process_group(child.pid, signal.SIGKILL)
            if not isinstance(error, subprocess.TimeoutExpired):
                raise
            timed_out = True
    timed_out = timed_out or child.returncode in (124, -signal.SIGKILL, 128 + signal.SIGKILL)
    _ = report.seek(0)
    receipt = report.readline()
    _ = output.seek(0)
    _ = errors.seek(0)
    if not receipt.endswith(b"\n"):
        if timed_out:
            raise ListError("message delivery timed out")
        raise ListError(errors.read().decode("utf-8", "replace").strip() or "the sender did not report its result")
    status, output_size, error_size = map(int, receipt.split())
    stdout = output.read(output_size).decode("utf-8", "replace")
    stderr = errors.read(error_size).decode("utf-8", "replace")
    if timed_out:
        print(f"the_list: {identity}: {notice}: sender group timed out after the sender exited", file=sys.stderr)
    attempt = send_result.send_outcome(status, stdout)
    if (isinstance(attempt, send_result.ConfirmedSendOutcome)
            and attempt.header.outcome in {"sent", "queued", "kept", "skipped", "replaced"}):
        if notice is RunNotice.OWNER_START:
            if send_result.handoff_wait(attempt.header) is not None:
                return NoticeState.HELD
            if send_result.accepted_without_proof(attempt.header):
                return NoticeState.UNCERTAIN
        return NoticeState.ACCEPTED
    detail = (stderr or stdout).strip() or "message delivery failed"
    raise ListError(detail)


# Budgets in whole send budgets: an item can send its first notice in full, and a check can finish a few items.
_SCHEDULED_ITEM_SENDS = 1.5
_SCHEDULED_CHECK_SENDS = 4.0
SCHEDULED_JOB_UNIT = "the-list-scheduled"
_SCHEDULED_JOB_START_SECONDS = 5.0
# A test or an isolated run keeps its state folders in the job.
_SCHEDULED_JOB_ENVIRONMENT = ("PATH", "SHOWRUNNER_STATE_DIR", "STAFF_FILE")
_SCHEDULED_CHECK_READY = "ready"
_SCHEDULED_CHECK_IDLE = "idle"
_SCHEDULED_CHECK_FIELDS = frozenset({"scheduled_check", "schedule", "run_delivery"})


def _next_scheduled_run(schedule: Schedule) -> ScheduledRun | repeat_rule.NoNextRun:
    if isinstance(schedule, ScheduledSeries):
        pending = schedule.next_run()
        return pending.run if isinstance(pending, SeriesRun) else pending
    return schedule if isinstance(schedule, ScheduledRun) else repeat_rule.NoNextRun.REMAINING


def _schedule_due(fields: dict[str, list[str]], moment: datetime, read_field: Callable[[str], str]) -> bool:
    check = fields.get("scheduled_check")
    if check:
        return check == [_SCHEDULED_CHECK_READY] or check != [_SCHEDULED_CHECK_IDLE] and required_time(check[0]) <= moment
    legacy = fields.get("run_delivery")
    if legacy:
        stored = cast(object, json.loads(read_field("run_delivery")))
        if stored is not None:
            delivery = read_run_delivery(stored)
            if any(notice.needs_check() for notice in delivery.notices):
                return True
            confirmation = delivery.confirmation
            if isinstance(confirmation, AwaitingConfirmation) and confirmation.deadline <= moment:
                return True
    if not fields.get("schedule"):
        return False
    stored_schedule = cast(object, json.loads(read_field("schedule")))
    next_run = _next_scheduled_run(decode_schedule(stored_schedule, series_run_limit))
    return isinstance(next_run, ScheduledRun) and next_run.start.astimezone(UTC) <= moment.astimezone(UTC)


def _scheduled_check(item: ListItem) -> ScheduledCheckState | ScheduledCheckAt:
    """Find the first time that the scheduler needs the record."""
    if any(notice.needs_check() for run in item.run_deliveries for notice in run.notices):
        return ScheduledCheckState.READY
    times = [run.confirmation.deadline for run in item.run_deliveries
             if isinstance(run.confirmation, AwaitingConfirmation)]
    due = not_before.pending(item)
    if isinstance(due, datetime):
        times.append(due)
    next_run = _next_scheduled_run(item.schedule)
    if isinstance(next_run, ScheduledRun):
        times.append(next_run.start)
    if times:
        return ScheduledCheckAt(min(times, key=lambda instant: instant.astimezone(UTC)))
    return ScheduledCheckState.IDLE


def _change_notice(delivery: RunDelivery, kind: RunNotice, state: NoticeState) -> RunDelivery:
    return replace(delivery, notices=tuple(replace(notice, state=state) if notice.kind is kind else notice
                                          for notice in delivery.notices))


def _settle_notice(store: record_store.NumberedRecords, item: ListItem, delivery: RunDelivery, kind: RunNotice,
                   state: NoticeState, wait: timedelta) -> None:
    moment = now()
    delivery = _change_notice(delivery, kind, state)
    if state is NoticeState.HELD:
        delivery = replace(delivery, confirmation=AwaitingArrival(moment + wait))
    elif kind is RunNotice.OWNER_START and isinstance(delivery.confirmation, (AwaitingInstruction, AwaitingArrival)):
        delivery = replace(delivery.end_hold(state), confirmation=AwaitingConfirmation(moment + wait))
    uncertain = UncertainNotice(kind) if state is NoticeState.UNCERTAIN else DeliveryUncertainty.NONE
    _save(store, _with_run_delivery(item, delivery, moment, uncertain=uncertain, model=list_settings.read_model(store.folder())))


def _deliver_scheduled_notice(store: record_store.NumberedRecords, identity: str, run_key: str,
                              kind: RunNotice, wait: timedelta, record: CopyRecord, *, require_full_budget: bool) -> bool:
    """Return whether the deadline prevented the sender from starting."""
    operation_deadline.check()
    with ExitStack() as capture_files, ExitStack() as preparing:
        if preparing.enter_context(exclusive(store.lock_path(), wait=False)) is LockResult.BUSY:
            return False
        item = list_records.load(store.owner, identity)
        delivery = next((run for run in item.run_deliveries if run.key == run_key), None)
        if delivery is None:
            return False
        notice = next((entry for entry in delivery.notices if entry.kind is kind), None)
        if notice is None:
            return False
        if notice.state is NoticeState.SENDING:
            # An earlier pass did not save the result of its send.
            held = kind is RunNotice.OWNER_START and record is CopyRecord.MAY_WAIT
            _settle_notice(store, item, delivery, kind, NoticeState.HELD if held else NoticeState.UNCERTAIN, wait)
            return False
        if notice.state not in (NoticeState.READY, NoticeState.HELD):
            return False
        capture = ScheduledNoticeCapture(capture_files.enter_context(TemporaryFile()),
                                         capture_files.enter_context(TemporaryFile()),
                                         capture_files.enter_context(TemporaryFile()))
        operation_deadline.check()
        # The same key gives the result of the earlier send. The sender adds no second copy.
        saved = NoticeState.HELD if notice.state is NoticeState.HELD else NoticeState.SENDING
        if saved is NoticeState.SENDING:
            _save(store, _with_run_delivery(item, _change_notice(delivery, kind, saved), now()))
        try:
            result = _send_scheduled_notice(identity, delivery, kind, capture, preparing.close,
                                             require_full_budget=require_full_budget)
        except (ListError, OSError, subprocess.SubprocessError) as error:
            print(f"the_list: {identity}: {kind}: {error}", file=sys.stderr)
            # The copy can wait on the owner's machine, so a failed call does not end a hold that has no proof here.
            result = (NoticeState.HELD if saved is NoticeState.HELD and record is CopyRecord.NO_PROOF
                      else NoticeState.UNCERTAIN)
        if result is NoticeState.READY:
            # A restore failure before replacement leaves SENDING, so the next pass records UNCERTAIN.
            if saved is NoticeState.SENDING:
                _save(store, item)
            return True
        if result is saved:
            return False
    with exclusive(store.lock_path(), wait=False) as lock:
        if lock is LockResult.BUSY:
            return False
        item = list_records.load(store.owner, identity)
        current = next((run for run in item.run_deliveries if run.key == run_key), None)
        if current is not None and ScheduledNotice(kind, saved) in current.notices:
            _settle_notice(store, item, current, kind, result, wait)
    return False


WORKFLOW_SCAN_SOURCE = "Workflow scan"
WORKFLOW_SCAN_TITLE = "Check List items against the workflow rules"


class FiringResult(Enum):
    COMPLETE = auto()
    DEFERRED = auto()
    WORKFLOW_SCAN = auto()


def _is_workflow_scan(item: ListItem) -> bool:
    """Read the first log entry. Without a repeat, the item is an ordinary Scheduled item."""
    return isinstance(item.schedule, ScheduledSeries) and any(
        entry.source == WORKFLOW_SCAN_SOURCE and isinstance(entry.what, FieldChange)
        and entry.what.fields.get("title") == WORKFLOW_SCAN_TITLE for entry in item.log[:1])


def _run_workflow_scan(keeper: staff.StaffId, identity: str) -> None:
    """Report each fault of the scan. The run stays due."""
    try:
        run_due = cast(Callable[[staff.StaffId, str, datetime], None],
                       import_module("scripts.production.workflow_scan_job").run_due)
        run_due(keeper, identity, now())
    except Exception as error:
        print(f"the_list: {identity}: {type(error).__name__}: {' '.join(str(error).splitlines())}", file=sys.stderr)


def _fire_scheduled_item(store: record_store.NumberedRecords, identity: str, moment: datetime,
                         normal_window: timedelta, copy_record: Callable[[str], CopyRecord]) -> FiringResult:
    """COMPLETE ends the work of this pass, not the run. A held instruction keeps its run open for the next pass."""
    with exclusive(store.lock_path(), wait=False) as lock:
        if lock is LockResult.BUSY:
            return FiringResult.COMPLETE
        item = list_records.load(store.owner, identity)
        model = list_settings.read_model(store.folder())
        if _is_workflow_scan(item):
            return FiringResult.COMPLETE if model is list_settings.Model.OLD else FiringResult.WORKFLOW_SCAN
        prepared = _prepare_scheduled_runs(item, moment, normal_window, model)
        if prepared != item:
            _save(store, prepared)
    if model is list_settings.Model.NEW:
        for pending in followers.pending_notices(prepared):
            operation_deadline.check()
            with operation_deadline.within(monotonic() + _scheduled_send_seconds()):
                deliver_start_notice(store.owner, identity, pending)
    if model is list_settings.Model.NEW and isinstance(prepared.not_before, datetime):
        try:
            with operation_deadline.within(monotonic() + _scheduled_send_seconds()):
                not_before.wake(store, prepared, moment, save=_save, clock=now,
                                send=lambda owner, words, key: _send_assignment_notice(owner, words, once_key=key))
        except (OSError, ValueError, ListError, staff.StaffRefused, subprocess.SubprocessError) as error:
            print(f"the_list: {identity}: {' '.join(str(error).splitlines())}", file=sys.stderr)
    if not any(notice.needs_check() for run in prepared.run_deliveries for notice in run.notices):
        return FiringResult.COMPLETE
    wait = _confirmation_wait()
    attempted = deferred = False
    try:
        with operation_deadline.within(monotonic() + _SCHEDULED_ITEM_SENDS * _scheduled_send_seconds()):
            checks = [(delivery, notice, CopyRecord.NO_PROOF if notice.state is NoticeState.READY
                       else copy_record(_scheduled_notice_key(identity, delivery, notice.kind)))
                      for delivery in prepared.run_deliveries for notice in delivery.notices if notice.needs_check()]
            # A hold with no proof here can use the full time on each pass, so it goes after the other notices.
            checks.sort(key=lambda check: check[1].state is NoticeState.HELD and check[2] is CopyRecord.NO_PROOF)
            for delivery, notice, record in checks:
                if notice.state is NoticeState.HELD and record is CopyRecord.MAY_WAIT:
                    continue
                if (attempted and notice.state is not NoticeState.SENDING
                        and _scheduled_send_budget_is_short(operation_deadline.remaining())):
                    deferred = True
                    continue
                if _deliver_scheduled_notice(store, identity, delivery.key, notice.kind, wait, record,
                                             require_full_budget=attempted):
                    deferred = True
                attempted = attempted or notice.state is not NoticeState.SENDING
    except TimeoutError:
        return FiringResult.DEFERRED
    return FiringResult.DEFERRED if deferred else FiringResult.COMPLETE


def fire_scheduled(interval: timedelta) -> None:
    """Process due List runs under the natedev upkeep job lock."""
    if remote.local_machine() != staff.OWNER_MACHINE:
        return
    deadline = monotonic() + operation_deadline.remaining(_SCHEDULED_CHECK_SENDS * _scheduled_send_seconds())
    with operation_deadline.within(deadline):
        keeper = list_producer_row(staff.snapshot()).id
        store = item_store(keeper)
        since = list_settings.read_since(store.folder())
        cursor = store.folder() / ".scheduled-scan"
        try:
            previous = cursor.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            previous = ""
        paths = sorted(store.folder().glob("L*.md"))
        offset = bisect_right(paths, previous, key=lambda path: path.name)
        ordered = (*paths[offset:], *paths[:offset])
        checks: dict[Path, dict[str, list[str]]] = {}
        candidates: dict[str, int] = {}
        if isinstance(since, datetime):
            scan = followers.WaitScan()
            memberships: dict[Path, _PlanMembership] = {}
            for path in ordered:
                try:
                    stamp = record_store.file_stamp(path)
                    memberships[path] = _PlanMembership(stamp, _UnreadableHeader.UNKNOWN_PLAN)
                    fields = _wait_header(path, _SCHEDULED_CHECK_FIELDS | followers.WAIT_FIELDS)
                    checks[path] = {key: fields[key] for key in _SCHEDULED_CHECK_FIELDS if key in fields}
                    memberships[path] = _membership(stamp, fields)
                    scan.collect(int(path.stem[1:]), fields)
                except (ValueError, OSError) as error:
                    print(f"the_list: {path.stem}: {error}", file=sys.stderr)
            with _membership_lock:
                _memberships[store.folder()] = memberships
            candidates = {f"L{number}": number for number in scan.candidates()}
        last_inspected = previous
        resume_after = previous
        deferred_after = ""
        workflow_scan = ""
        copy_record = _copy_records()
        for index, path in enumerate(ordered):
            try:
                operation_deadline.check()
                last_inspected = path.name
                if isinstance(since, datetime):
                    if path not in checks:
                        continue
                    fields = checks[path]
                    moment = now()
                    due = _schedule_due(fields, moment, lambda name: fields[name][0])
                else:
                    fields = record_store.read_header(path, keys=_SCHEDULED_CHECK_FIELDS)
                    moment = now()
                    due = _schedule_due(fields, moment, lambda name: store.field(path.stem, name))
                result = (_fire_scheduled_item(store, path.stem, moment, 2 * interval, copy_record) if due
                          else FiringResult.COMPLETE)
                if result is FiringResult.WORKFLOW_SCAN:
                    workflow_scan = path.stem
                if result is FiringResult.DEFERRED and index and not deferred_after:
                    deferred_after = ordered[index - 1].name
            except TimeoutError:
                resume_after = last_inspected
                break
            except (ValueError, OSError) as error:
                print(f"the_list: {path.stem}: {error}", file=sys.stderr)
            if isinstance(since, datetime) and path.stem in candidates:
                with operation_deadline.within(monotonic() + _scheduled_send_seconds()):
                    _start_follower(keeper, candidates[path.stem], since, new=True)
        resume_after = deferred_after or resume_after
        if resume_after != previous:
            write_text_atomic(cursor, resume_after + "\n")
        with suppress(TimeoutError):
            members = staff.snapshot()
            remind_unanswered_questions(store, members)
            remind_late_producers(store, members, now())
        if workflow_scan:
            # The scan comes last so that it cannot delay another item.
            _run_workflow_scan(keeper, workflow_scan)


def remind_late_producers(store: record_store.NumberedRecords, members: staff.StaffSnapshot, moment: datetime) -> None:
    """The single scheduled job retries unfinished sends on the next check."""
    local = moment.astimezone(user_zone())
    if local.time() < time.fromisoformat(conf.read("the_list").text("late_working_time")):
        return
    day = local.date().isoformat()
    receipts = store.folder() / ".late-working"
    complete = receipts / "complete"
    if complete.exists() and complete.read_text().strip() == day:
        return

    models: dict[staff.StaffId, list_settings.Model] = {}

    def reminder_row(keeper: staff.StaffId, item: ListItem, followup: bool) -> ListItem | tuple[ListItem, list_settings.Model]:
        if item.question_kind is not QuestionItemKind.TO_NATE or followup:
            return item
        if keeper not in models:
            models[keeper] = list_settings.read_model(folder(keeper))
        return item, models[keeper]

    rows = display_projected_list_records(
        lambda row: reminder_row(row.summary.keeper, row.studio.display, row.studio.facts["followup"]),
        lambda keeper, item, _projection: reminder_row(keeper, item, False))
    groups: dict[staff.StaffId, list[str]] = {}
    for row in rows:
        operation_deadline.check()
        item, model = row if isinstance(row, tuple) else (row, list_settings.Model.OLD)
        if reason := late_reason(item, moment, zone=local.tzinfo, model=model):
            groups.setdefault(item.producer, []).append(f"L{item.number} {item.title[:80]} — {reason}")
    receipts.mkdir(mode=0o700, exist_ok=True)
    finished = True
    for producer, lines in groups.items():
        receipt = receipts / producer
        if receipt.exists() and receipt.read_text().strip() == day:
            continue
        target = members.by_id(producer)
        if target is None:
            continue
        if _scheduled_send_budget_is_short(operation_deadline.remaining()):
            return
        try:
            text = f"Late Working items for {day} ({len(lines)})\n" + "\n".join(lines)
            _ = _send_assignment_notice(target, text, once_key=f"list-late:{day}:{producer}", accept_deferred=True)
            write_text_atomic(receipt, day + "\n", new_file_mode=0o600)
        except (ListError, ValueError, OSError, subprocess.SubprocessError) as error:
            finished = False
            print(f"the_list: {producer}: late Working items: {error}", file=sys.stderr)
    if finished:
        write_text_atomic(complete, day + "\n", new_file_mode=0o600)


class QuestionReminder(StrEnum):
    """The two orders for a question of nate with no answer (List 2495). A New item question uses QuestionHolders.

    The values are in the names of saved receipts, so they do not change.
    """
    FIRST = "owner"
    SECOND = "producer"


# A read of a record, of the staff or of a question registration can fail with each of these.
RECORD_FAULTS = (ValueError, OSError, staff.StaffRefused, update_registration.RegistrationFailure)
# The agents already had each report from before this time, so it gets no order and no Late mark (List 6378).
_REPORT_ROUTE_START = datetime(2026, 12, 25, 17, tzinfo=timezone(timedelta(hours=7)))
_ROUTED_REPORTS = frozenset({ReportKind.BUG, ReportKind.INVESTIGATION, ReportKind.PROPOSAL})
# The orders and the first message of a report on the List have this text.
_REPORT_ANSWER_GUIDE = ("Answer with the result or a decision. Send no receipt: nate sees the item number, the owner and the producer. "
                        + "The first answer ends the wait. To take the item, set it to Working or Queued.")
_QUESTION_WATCH_FIELDS = frozenset({"reviews", "eta", "parked_until", "questions", "conversation", "state", "closed", "question_registration",
                                    "report", "later_reports"})


@dataclass(frozen=True)
class NativeQuestion:
    """What nate sent from New item, and its answer. Each kind has one route and one answer command (List 6378).

    A question is only in the conversation of its item (List 5816). Its ID is the ID that Studio shows.
    A report is in its native record. Its message is its full key, and its ID names its newest wait.
    The owner is the assignee of the List item now, or else the asked agent.
    The asked agent is the assignee that nate chose, or else the owner of the record.
    The owner of the record is the agent that nate sent it to.
    """
    question: question_record.Question
    owner: staff.StaffId
    asked: staff.StaffId
    record_owner: staff.StaffId
    message: str
    reply: list_exchange.Message | review_submissions.SavedAnswer | None
    kind: ReportKind = ReportKind.QUESTION
    accepts_answer: bool = True
    wait: int = 1
    replaced_by: tuple[question_record.Question, ...] = ()
    record_key: str = ""

    @property
    def noun(self) -> str:
        return self.kind.value.lower()

    @property
    def order_id(self) -> str:
        """Return the ID in the name of the order record. The follow-ups of a report give no new order."""
        return self.question.question_id if self.kind is ReportKind.QUESTION else _report_id(self.message)


def _first_agent(item: ListItem, asked: staff.StaffId) -> staff.StaffId:
    """Return the agent that answers a New item first."""
    return asked if isinstance(item.owner, UnassignedOwner) else item.owner


def native_questions(item: ListItem) -> tuple[NativeQuestion, ...]:
    """Return the questions from New item, with their replies. item.questions and the changes hold the others."""
    conversation, origin = item.conversation, item.native_question
    if conversation is None or not item.question_registration or not (
            isinstance(origin, NativeQuestionItem) and origin.kind is QuestionItemKind.FROM_NATE):
        return ()
    asks = [message for message in conversation.messages
            if message.action is list_exchange.ConversationAction.ASK and message.sender == list_exchange.Nate.USER
            and not message.local_question
            and not (message.source_slot and message.id.rpartition("/")[0] in item.record_details)]
    record_owner, _, fields = update_registration.read_question_metadata(item.id, item.question_registration)
    submission = fields.get("review_submission")
    chosen = cast(dict[str, object], submission).get("assignee_id") if isinstance(submission, dict) else None
    asked = new_item_dialog.asked_agent(new_item_dialog.read_assignment(chosen), record_owner)
    owner = _first_agent(item, asked)
    shown, replies = str(fields.get("review_id", item.id)), conversation.replies()
    return tuple(NativeQuestion(
        question_record.Question(question_record.wait_id(shown, number),
                                 ask.time.isoformat() if isinstance(ask.time, datetime) else "", ask.words),
        owner, asked, record_owner, ask.id, replies.get(ask.id)) for number, ask in enumerate(asks, 1))


def waiting_native_questions(item: ListItem) -> tuple[NativeQuestion, ...]:
    """Return the questions from New item that have no reply and no cancel."""
    conversation = item.conversation
    if conversation is None or conversation.turn is list_exchange.ConversationTurn.CLOSED:
        return ()
    waiting = {message.id for message in conversation.waiting()}
    return tuple(native for native in native_questions(item) if native.message in waiting) if waiting else ()


def _sent_reports(item: ListItem) -> dict[str, ListReport]:
    """Return the reports from New item by full key. The conversation holds a question, so it is not here."""
    return {str(report.submission_scope): report for report in list_records.item_reports(item)
            if report.kind is not ReportKind.QUESTION
            and str(report.submission_scope).startswith(new_item_dialog.KEY_PREFIX)}


def has_answer_route(item: ListItem) -> bool:
    """Tell if nate sent an item of a kind that has a route: a question, a Bug, an Investigation or a Proposal."""
    return (item.question_kind is QuestionItemKind.FROM_NATE
            or any(report.kind in _ROUTED_REPORTS for report in _sent_reports(item).values()))


def _report_id(key: str) -> str:
    return new_item_dialog.read_submission_key(key).item_id


def _report_time(item: ListItem, filed: str, filed_day: str) -> str:
    """Return the time when nate sent a report. The record of a Proposal has only the day.

    A Proposal can be linked to an item from another day. Then the start of its own day is the time.
    """
    if filed or not filed_day:
        return filed or time_text(item.opened)
    zone = user_zone()
    day = datetime.combine(date.fromisoformat(filed_day), time(), zone)
    same_day = isinstance(item.opened, datetime) and day.date() == item.opened.astimezone(zone).date()
    return time_text(item.opened) if same_day else day.isoformat()


def _sent_time(item: ListItem, sent: review_submissions.SentItem) -> str:
    return _report_time(item, sent.filed, sent.filed_day)


def on_report_route(sent: object) -> bool:
    """Tell if this value is a time from the start of the route for the reports of nate."""
    return isinstance(sent, datetime) and sent >= _REPORT_ROUTE_START


def _nate_sent(item: ListItem) -> bool:
    return item.requested_by is RequestedBy.NATE and on_report_route(item.opened)


def routed_report_time(item: ListItem, report: ListReport, filed: str, filed_day: str) -> datetime | None:
    """Return the time of a report. Return None for another kind, or one from before the route.

    The report can be on an older item, so the time of the item does not count.
    """
    if report.kind not in _ROUTED_REPORTS:
        return None
    sent = _stored_moment(_report_time(item, filed, filed_day))
    return sent if on_report_route(sent) else None


def _read_sent_report(item: ListItem, key: str) -> NativeQuestion:
    """Read the newest wait of one report from its native record."""
    from scripts.review_links import review_submissions
    report, sent = _sent_reports(item)[key], review_submissions.sent_item(key)
    question = question_record.Question(question_record.wait_id(_report_id(key), sent.wait),
                                        _sent_time(item, sent), report.words)
    return NativeQuestion(question, _first_agent(item, sent.asked), sent.asked, sent.owner, key, sent.answer, report.kind,
                          sent.awaiting_reply, sent.wait,
                          list_exchange.work_questions(active_questions(item), item.conversation, sent.record_key), sent.record_key)


def _report_waits(native: NativeQuestion) -> tuple[str, ...]:
    """Return the ID of each wait of a New item in its native record. The last one is the newest."""
    return tuple(question_record.wait_id(_report_id(native.message), number) for number in range(1, native.wait + 1))


def _named_report(item: ListItem, question_id: str) -> NativeQuestion | None:
    """Find the report that has a wait with this ID."""
    for key in _sent_reports(item):
        first = _report_id(key)
        if question_id != first and not question_id.startswith(first + "-"):
            continue
        native = _read_sent_report(item, key)
        if question_id in _report_waits(native):
            return native
    return None


def _require_open_wait(native: NativeQuestion, wait: str) -> None:
    """Refuse a command from before the newest follow-up. Its words are not for that follow-up."""
    if wait != native.question.question_id:
        raise ListError(f"{wait} no longer waits for an answer. nate asked a follow-up.")


def _routed_reports(item: ListItem) -> tuple[str, ...]:
    """Return the keys of the reports of nate that can need an order.

    Each state other than New says that an agent took the item. An item from before the start of the route has none.
    """
    if item.state is not ItemState.NEW or not _nate_sent(item):
        return ()
    return tuple(key for key, report in _sent_reports(item).items() if report.kind in _ROUTED_REPORTS)


def waiting_new_item_ids(item: ListItem) -> tuple[str, ...]:
    """Return the IDs on the item that can be Late: its waiting questions, and its reports that no agent took."""
    return (*(native.question.question_id for native in waiting_native_questions(item)),
            *map(_report_id, _routed_reports(item)))


def question_answer_command(keeper: staff.StaffId | None, identity: str, question_id: str) -> str:
    return (f"~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py answer {identity} "
            + (f"--keeper {keeper} " if keeper else "") + f"--question {question_id} --text '<your answer>'")


def question_route(asked: staff.StaffId, members: staff.StaffSnapshot, keeper: staff.StaffId,
                   record_owner: staff.StaffId | None = None, owner: staff.StaffId | None = None) -> tuple[staff.StaffRow, ...]:
    """Return the agents that can answer a New item, in order, each one time.

    The present owner of the List item is first, then the agent that nate asked. They are usually the same agent.
    Then come the producer and the holder of the last resort duty.
    The producer is the owner of the native record when that is a different agent, else the producer of the asked agent.
    The List producer takes the last place while no one, or more than one agent, holds the duty.
    """
    from scripts.production import producer_map
    try:
        holder = staff.duty_holder(members, staff.Duty.MISSING_AGENT_QUESTIONS)
    except staff.StaffRefused as error:
        # Two holders are a fault of the staff record. The question must still have a route.
        print(f"the_list: question reminder: {error}", file=sys.stderr)
        holder = None
    last = holder.id if isinstance(holder, staff.StaffRow) and _at_work(holder.id, members) else keeper
    producer = (record_owner,) if record_owner is not None and record_owner != asked else ()
    if not producer and isinstance(mapped := producer_map.producer_for(asked, members), producer_map.MappedProducer):
        producer = (mapped.producer.id,)
    working = [identity for identity in (owner or asked, asked, *producer) if _at_work(identity, members)]
    return tuple(row for identity in dict.fromkeys((*working, last)) if (row := members.by_id(identity)) is not None)


def _native_route(native: NativeQuestion, members: staff.StaffSnapshot, keeper: staff.StaffId) -> tuple[staff.StaffRow, ...]:
    return question_route(native.asked, members, keeper, native.record_owner, native.owner)


def _sent_on_list(key: str) -> tuple[staff.StaffId, ListItem, NativeQuestion] | None:
    """Find the List item of a full New item key. A question gives its newest wait, or else its last question."""
    from scripts.review_links import review_submissions
    if (place := review_submissions.list_place(key)) is None:
        return None
    keeper, identity = place
    item = list_records.load(keeper, identity)
    if new_item_dialog.read_submission_key(key).kind is not new_item_dialog.SubmissionKind.QUESTION:
        return (keeper, item, _read_sent_report(item, key)) if key in _sent_reports(item) else None
    questions = waiting_native_questions(item) or native_questions(item)
    return (keeper, item, questions[-1]) if questions else None


def sent_item_reply(key: str) -> tuple[tuple[staff.StaffId, ...], str, str] | None:
    """Return the agents on the route, in order, the answer command and the answer guide of a New item on the List.

    The command is empty when no wait is open. Only the first wait of a report has a guide. Return None when the New item has no List item.
    """
    found = _sent_on_list(key)
    if found is None:
        return None
    keeper, item, native = found
    ended = native.kind is ReportKind.QUESTION and native not in waiting_native_questions(item)
    # A follow-up on a List item is a List question.
    if asked := [question for question in (active_questions(item) if ended else native.replaced_by) if question.answer is None]:
        return (asked[-1].recipient_id(keeper),), question_answer_command(keeper, item.id, asked[-1].question_id), ""
    route = _native_route(native, staff.snapshot(), keeper)
    # A question on the card of a report replaces the report, also after its answer.
    waits = not ended and native.accepts_answer and not native.replaced_by
    return (tuple(row.id for row in route) or (native.owner,),
            question_answer_command(keeper, item.id, native.question.question_id) if waits else "",
            _REPORT_ANSWER_GUIDE if waits and native.wait == 1 and native.kind in _ROUTED_REPORTS else "")


def _session_stopped(member: staff.StaffRow) -> bool:
    """Tell if the session of this member is proved stopped. A session that cannot be checked here counts as live."""
    from scripts.message import session_records
    machine = staff.member_machine(member)
    if (isinstance(member.resume_pending, staff.ResumePending)
            or isinstance(member.home, staff.SessionHome) and member.home.path.name.startswith(".codex")
            or machine and not staff.same_worktree_host(machine, remote.local_machine())):
        return False
    return isinstance(session_records.session_liveness(member.current_session), session_records.SessionNotLive)


def _question_receipts(keeper_folder: Path) -> Path:
    return keeper_folder / ".question-reminders"


def _question_receipt(receipts: Path, subject: str, question_id: str, reminder: QuestionReminder) -> Path:
    """The subject is the List item number, also for a question on a change that names an item."""
    return receipts / f"{subject}-{question_id}-{reminder.value}"


def _stored_moment(text: str) -> datetime | None:
    """Read a stored time. A time with no offset is UTC; a bad time gives None."""
    try:
        return _with_zone(datetime.fromisoformat(text.strip()))
    except ValueError:
        return None


def _with_zone(moment: datetime) -> datetime:
    """Read a time with no zone as UTC."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def question_wait_minutes() -> tuple[int, int]:
    """Return the owner wait and the producer wait of a question of nate, in minutes."""
    settings = conf.read("the_list")
    return settings.whole("question_answer.owner_minutes"), settings.whole("question_answer.producer_minutes")


def _question_order_sent(receipt: Path) -> datetime | None:
    """Return the time of the order, or None. An unreadable receipt gives its file time."""
    try:
        return _stored_moment(receipt.read_text()) or datetime.fromtimestamp(receipt.stat().st_mtime, UTC)
    except FileNotFoundError:
        return None


def _question_reminder_due(subject: str, question: question_record.Question, receipts: Path,
                           moment: datetime) -> QuestionReminder | None:
    """Return the next order that is due, or None.

    The second wait starts at the receipt of the first order, so the first agent always gets its full wait.
    """
    first_minutes, second_minutes = question_wait_minutes()
    first_sent = _question_order_sent(_question_receipt(receipts, subject, question.question_id, QuestionReminder.FIRST))
    if first_sent is None:
        start = _stored_moment(question.asked_at)
        if start is None or moment < start + timedelta(minutes=first_minutes):
            return None
        return QuestionReminder.FIRST
    if _question_receipt(receipts, subject, question.question_id, QuestionReminder.SECOND).exists():
        return None
    if moment < first_sent + timedelta(minutes=second_minutes):
        return None
    return QuestionReminder.SECOND


_LATE_QUESTION = "late"


@dataclass(frozen=True)
class QuestionHolders:
    """The agents that had one New item question, in order. The last one is its present agent since this time.

    The first save comes before the first order. While the order to the present agent is not delivered,
    order_reason has the words that say why this agent gets it. The delivery removes them.
    """
    agents: tuple[staff.StaffId, ...]
    since: datetime
    late: bool = False
    order_reason: str = ""


def _holders_path(receipts: Path, item_id: str, question_id: str) -> Path:
    return receipts / f"{item_id}-{question_id}-route"


def _read_holders(path: Path) -> QuestionHolders | None:
    try:
        state, _, order_reason = path.read_text(encoding="utf-8").partition("\n")
    except FileNotFoundError:
        return None
    time_word, mark, *agents = state.split()
    since = _stored_moment(time_word)
    if since is None or not agents:
        raise ValueError(f"Cannot read the agents of the question in {path}.")
    return QuestionHolders(tuple(staff.StaffId(agent) for agent in agents), since, mark == _LATE_QUESTION,
                           order_reason.strip())


@contextmanager
def _report_file_fault(path: Path) -> Generator[None]:
    """Report a fault in a file of a New item question, and go on. The order goes out, and its key stops a second copy."""
    try:
        yield
    except OSError as error:
        print(f"the_list: {path.name}: question reminder: {error}", file=sys.stderr)


def _save_holders(path: Path, holders: QuestionHolders) -> None:
    mark = _LATE_QUESTION if holders.late else "waiting"
    state = " ".join((holders.since.isoformat(), mark, *holders.agents))
    order_reason = f"{holders.order_reason}\n" if holders.order_reason else ""
    with _report_file_fault(path):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        write_text_atomic(path, f"{state}\n{order_reason}", new_file_mode=0o600)


def _native_question_late(path: Path, item: ListItem) -> bool:
    """Tell if the wait of the present agent ended. The mark does not count after a later question of an agent to nate."""
    try:
        state = path.read_text(encoding="utf-8", errors="replace").split()
    except OSError:
        return False
    since = _stored_moment(state[0]) if state else None
    return state[1:2] == [_LATE_QUESTION] and (since is None or not any(
        end is None or _with_zone(end) > since for end in _questions_to_nate(item, since)))


def _sent_moment(native: NativeQuestion) -> datetime:
    """Return the time when nate sent this question or report. One with no readable time is old."""
    return _stored_moment(native.question.asked_at) or datetime.min.replace(tzinfo=UTC)


def _questions_to_nate(item: ListItem, since: datetime) -> Iterator[datetime | None]:
    """Give the end time of each question that an agent asked nate on this item since a time. An open question has no end time.

    A choice is a question. Found work is other work, and a Go or an approval is a request.
    """
    for question in item.agent_questions:
        if not isinstance(question.subject, list_records.FoundWork) and _with_zone(question.opened) >= since:
            yield None if isinstance(question.status, list_records.AgentQuestionOpen) else question.status.time
    for ask in item.asks:
        if ask.kind is AskKind.CHOICE and _with_zone(ask.opened) >= since:
            yield None if isinstance(ask.status, list_records.AskOpen) else ask.status.closed
    # The record of a staff question has its time in whole minutes. One from the same minute counts.
    minute = since.replace(second=0, microsecond=0)
    for exchange in item.filed_exchanges:
        if (exchange.direction is list_exchange.Direction.QUESTION_TO_NATE and isinstance(exchange.asked_at, datetime)
                and _with_zone(exchange.asked_at) >= minute):
            if exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN:
                yield None
            elif isinstance(exchange.answer, list_exchange.ExchangeAnswer) and isinstance(exchange.answer.time, datetime):
                yield exchange.answer.time


def _nate_must_answer(item: ListItem, native: NativeQuestion) -> bool:
    """Tell if an agent waits for nate, so this question or report gives no order. An older question to nate is other work."""
    return None in _questions_to_nate(item, _sent_moment(native))


def _nate_answered(item: ListItem, native: NativeQuestion) -> datetime | None:
    """Return the time when the turn went back to the agent. The wait for an answer starts again at this time."""
    return max((_with_zone(moment) for moment in _questions_to_nate(item, _sent_moment(native)) if moment is not None),
               default=None)


def waiting_change_question_ids(item: ListItem) -> tuple[str, ...]:
    """Return the IDs of the open questions of nate on the changes of the item."""
    from scripts.production import item_changes
    return tuple(message.source_slot for _, message in item_changes.waiting_questions(item))


def question_late(item: ListItem, keeper: staff.StaffId) -> bool:
    """Tell if a question of nate waits too long.

    A question on the item or on one of its changes is Late after its second order (List 2495). A New item question is Late when it went on
    because of no answer, or when the wait of its present agent ended. It is not Late while an agent waits for nate.
    """
    if item.state is ItemState.CLOSED and not has_open_question(item):
        return False
    receipts = _question_receipts(folder(keeper))
    from_new_item = item.waiting_question_ids or waiting_new_item_ids(item)
    on_changes = item.waiting_change_question_ids or waiting_change_question_ids(item)
    return (any(_question_receipt(receipts, item.id, identity, QuestionReminder.SECOND).exists()
                for identity in (*open_question_ids(item), *on_changes))
            or any(_native_question_late(_holders_path(receipts, item.id, identity), item) for identity in from_new_item))


def _open_new_item_question(item: ListItem) -> NativeQuestion | None:
    """Return the newest open question from New item. A display-only item has only its ID, and its request ID names the producer."""
    if not item.display_only:
        return next(reversed(waiting_native_questions(item)), None)
    reports = {_report_id(key) for key in _sent_reports(item)}
    ids = [identity for identity in item.waiting_question_ids if identity not in reports]
    if not ids or not isinstance(origin := item.native_question, NativeQuestionItem):
        return None
    try:
        producer = new_item_dialog.request_recipient(new_item_dialog.SubmissionKind.QUESTION, origin.source_key.rpartition("/")[2])
    except record_store.SubmissionError:
        # An older request ID names no agent.
        if not (producer := item.producer):
            return None
    asked = item.asked_agent or producer
    return NativeQuestion(question_record.Question(ids[-1], "", ""), _first_agent(item, asked), asked, producer, "", None)


def new_item_question_agent(item: ListItem, keeper: staff.StaffId, members: staff.StaffSnapshot) -> staff.StaffId | None:
    """Return the agent that must answer the open question from New item now, or None when no such question is open.

    With an unreadable receipt, return the first agent of the route. With no readable route, return the owner.
    """
    native = _open_new_item_question(item)
    if native is None:
        return None
    try:
        return _present_agent(item, native, keeper, members)
    except RECORD_FAULTS as error:
        print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)
    try:
        route = [row.id for row in _native_route(native, members, keeper)]
    except RECORD_FAULTS:
        return native.owner
    return native.owner if native.owner in route else next(iter(route), None)


def new_item_report_agents(item: ListItem, keeper: staff.StaffId, members: staff.StaffSnapshot) -> dict[str, staff.StaffId]:
    """Return the agent that must answer each report that waits for a first answer, by the key of its native record.

    A report that can get no order has no entry. A report with an unreadable receipt also has none, and never stops the others.
    """
    agents: dict[str, staff.StaffId] = {}
    for native in _waiting_reports(keeper, item, save=False):
        try:
            agent = _present_agent(item, native, keeper, members)
        except RECORD_FAULTS as error:
            print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)
            continue
        if agent is not None:
            agents[native.record_key] = agent
    return agents


def _present_agent(item: ListItem, native: NativeQuestion, keeper: staff.StaffId, members: staff.StaffSnapshot
                   ) -> staff.StaffId | None:
    """Return the present agent of the orders. If that agent lost the question, return the agent that gets the next order.

    The time rule does not count here, because the question goes on only with an order. This read writes nothing.
    """
    route = _native_route(native, members, keeper)
    if not route:
        return None
    receipts, moment = _question_receipts(folder(keeper)), now()
    holders = _question_holders(item, native, route, receipts, moment, save=False) or QuestionHolders((native.owner,), moment)
    if _holds_question(native, holders, route):
        return holders.agents[-1]
    target = _next_agent(native, holders, route, partial(_available_for_question, receipts=receipts,
                                                         subject=f"{item.id}-{native.order_id}", save=False))
    return target.id if target is not None else holders.agents[-1]


def _question_agents(item: ListItem, question: question_record.Question, keeper: staff.StaffId
                     ) -> tuple[staff.StaffId, staff.StaffId]:
    """Return the agents of the first and the second order for a List question.

    The page names the first one. The second one is the producer of the item. If that is the first agent,
    the assignee of the item gets the second order.
    """
    first, second = question.recipient_id(keeper), item.producer or keeper
    if second == first and not isinstance(item.owner, UnassignedOwner):
        second = item.owner
    return first, second


class NoSecondAgent(StrEnum):
    """No other agent can get the second order. It is only a receipt, so the question shows Late and nobody gets a message."""
    RECEIPT_ONLY = "receipt only"


@dataclass(frozen=True)
class QuestionOrder:
    """One urgent order for a question of nate. The subject names its receipt."""
    subject: str
    place: str
    question: question_record.Question
    reminder: QuestionReminder
    first: staff.StaffId
    second: staff.StaffId | NoSecondAgent
    answer_command: str
    needs_eta: bool = False


def _question_order_text(place: str, question: question_record.Question, waited: str, answer_command: str,
                         kind: ReportKind = ReportKind.QUESTION) -> str:
    asked = _stored_moment(question.asked_at)
    asked_at = f" at {shown_time(asked, labeled=True)}" if asked is not None else ""
    noun, sent, guide = kind.value.lower(), "asked a question", ""
    if kind is not ReportKind.QUESTION:
        sent = f"sent {'an' if noun[0] in 'aeiou' else 'a'} {noun}"
        guide = _REPORT_ANSWER_GUIDE + "\n"
    return (f"URGENT: nate {sent} on {place}{asked_at}, and {waited}. Answer it now. Run this command:\n"
            f"{answer_command}\n{guide}"
            f"nate's {noun}: {question.words}")


def _send_question_order(order: QuestionOrder, receipts: Path, members: staff.StaffSnapshot) -> None:
    """Send the order, then save its receipt."""
    receipt = _question_receipt(receipts, order.subject, order.question.question_id, order.reminder)
    saved = now().isoformat()
    agent = order.first if order.reminder is QuestionReminder.FIRST else order.second
    if not isinstance(agent, NoSecondAgent):
        first, target = members.by_id(order.first), members.by_id(agent)
        if target is None:
            return
        waited = ("it has no answer" if order.reminder is QuestionReminder.FIRST
                  else f"it still has no answer from {first.name if first is not None else 'the first agent'}")
        if order.needs_eta:
            text = (f"nate sent feedback on a change of {order.subject} and the item has no finish time. "
                    f"Set one now.\n{order.question.words}")
        else:
            text = _question_order_text(order.place, order.question, waited, order.answer_command)
        # Two orders of one question can go to two agents. The key names the agent and the first agent.
        key = ":".join(("list-question-late", receipt.name, target.id, order.first))
        _ = _send_assignment_notice(target, text, urgent=True, once_key=key)
    receipts.mkdir(mode=0o700, exist_ok=True)
    write_text_atomic(receipt, saved + "\n", new_file_mode=0o600)


type QuestionHeaders = dict[str, dict[str, str]]


def question_headers(store: record_store.NumberedRecords) -> QuestionHeaders:
    """Read each item header one time, for the questions on items and on their changes."""
    found: QuestionHeaders = {}
    for path in sorted(store.folder().glob("L*.md")):
        operation_deadline.check()
        try:
            with path.open(encoding="utf-8", newline="\n") as stream:
                header = issues.read_numbered_header(stream)
            values = issues.encoded_numbered_header_values(header, _QUESTION_WATCH_FIELDS)
            found[path.stem] = {name: issues.decode_numbered_field(words[0]) for name, words in values.items()}
        except (ValueError, OSError) as error:
            print(f"the_list: {path.stem}: question reminder: {error}", file=sys.stderr)
    return found


def _timed_question(question: question_record.Question) -> question_record.Question:
    """A question with no readable time is old, so its first order is due now."""
    return (question if _stored_moment(question.asked_at) is not None
            else replace(question, asked_at=datetime.min.replace(tzinfo=UTC).isoformat()))


def due_question_reminders(store: record_store.NumberedRecords, moment: datetime, headers: QuestionHeaders | None = None
                           ) -> list[tuple[ListItem, question_record.Question, QuestionReminder]]:
    """Include questions that nate asked on a change after he closed the item."""
    receipts = _question_receipts(store.folder())
    due: list[tuple[ListItem, question_record.Question, QuestionReminder]] = []
    for identity, fields in (question_headers(store) if headers is None else headers).items():
        in_field, conversation_text = "null" in fields.get("questions", ""), fields.get("conversation", "")
        closed = fields.get("state") == ItemState.CLOSED
        if closed and '"request": "work/' not in conversation_text:
            continue
        if not (in_field or '"local_question": "Q' in conversation_text):
            continue
        operation_deadline.check()
        try:
            conversation = list_exchange.decode_conversation(conversation_text)
            if closed and (conversation is None or not waiting_work_questions(conversation, time_value(fields.get("closed", "")))):
                continue
            if not in_field and (conversation is None
                                 or not any(message.local_question for message in conversation.waiting())):
                continue
            item = list_records.load(store.owner, identity)
            if item.parked_until is not NoTimestamp.UNSET:
                continue
            due.extend((item, question, reminder) for question in active_questions(item)
                       if question.answer is None
                       for reminder in (_question_reminder_due(item.id, question, receipts, moment),)
                       if reminder is not None)
        except RECORD_FAULTS as error:
            print(f"the_list: {identity}: question reminder: {error}", file=sys.stderr)
    return due


def _available_for_question(member: staff.StaffRow, receipts: Path, subject: str, *, save: bool = True) -> bool:
    """A stopped session must show in two checks, because an account move stops a session for a short time.

    Only the order job saves a check. A page reads the last one.
    """
    seen = receipts / f"{subject}-stopped-{member.id}"
    stopped = _session_stopped(member)
    with _report_file_fault(seen):
        if stopped and seen.exists():
            return False
        if not save:
            return True
        if not stopped:
            seen.unlink(missing_ok=True)
        else:
            receipts.mkdir(mode=0o700, exist_ok=True)
            write_text_atomic(seen, now().isoformat() + "\n", new_file_mode=0o600)
    return True


def _holders_from_receipts(item: ListItem, native: NativeQuestion, route: tuple[staff.StaffRow, ...],
                           receipts: Path) -> QuestionHolders | None:
    """Make the record from receipts with one file for each order.

    The owner receipt is from the owner of the record. The next-agent receipt names its agent. The producer receipt
    does not, so this takes the next agent of the route with a live session now. That is a different agent if a session
    stopped or started after the order.
    """
    question_id = native.question.question_id
    # A List question with the same ID owns the owner receipt and the producer receipt.
    shared = any(question.question_id == question_id for question in item.questions)
    orders: dict[str, tuple[datetime, str]] = {}
    for order in ("next-agent",) if shared else ("next-agent", "owner", "producer"):
        receipt = receipts / f"{item.id}-{question_id}-{order}"
        with suppress(FileNotFoundError):
            time_word, _, agent = receipt.read_text(encoding="utf-8").strip().partition(" ")
            orders[order] = _stored_moment(time_word) or datetime.fromtimestamp(receipt.stat().st_mtime, UTC), agent
    if not orders:
        return None
    moved, second = orders.get("next-agent"), orders.get("producer")
    ids, agents = [row.id for row in route], [native.record_owner]
    if moved is not None:
        holder = staff.StaffId(moved[1])
        agents.extend(ids[:ids.index(holder) + 1] if holder in ids else (*ids[:-1], holder))
    if second is not None and (moved is None or second[0] >= moved[0]):
        held = ids.index(agents[-1]) if agents[-1] in ids else -1
        target = next((row.id for row in route[held + 1:] if row.id not in agents and not _session_stopped(row)), ids[-1])
        agents.extend(ids[:ids.index(target) + 1])
    return QuestionHolders(tuple(dict.fromkeys(agents)), max(sent for sent, _ in orders.values()), second is not None)


def _question_holders(item: ListItem, native: NativeQuestion, route: tuple[staff.StaffRow, ...], receipts: Path,
                      moment: datetime, *, save: bool) -> QuestionHolders | None:
    """Read the agents that had one question from New item. Use the old receipts when their record has a fault.

    After nate answers an agent, the wait of the present agent starts again. An order that was not delivered does not count.
    """
    path = _holders_path(receipts, item.id, native.order_id)
    try:
        saved = _read_holders(path)
        # One machine writes and reads this file, and an earlier run wrote it. So a later time is damage.
        if saved is not None and saved.since > moment:
            raise ValueError(f"The time in {path} is in the future.")
    except (ValueError, OSError) as error:
        # The route starts again. A second copy of an order is better than a question that stops.
        print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)
        saved = None
    current = saved or _holders_from_receipts(item, native, route, receipts)
    if current is not None and (answered := _nate_answered(item, native)) is not None and current.since < answered:
        agents = current.agents[:-1] if current.order_reason else current.agents
        current = QuestionHolders(agents, answered) if agents else None
    if current is not None and current != saved and save:
        _save_holders(path, current)
    return current


def _holds_question(native: NativeQuestion, holders: QuestionHolders, route: tuple[staff.StaffRow, ...]) -> bool:
    """Tell if the present agent still has the question. It must be on the route.

    A new owner takes the question from the asked agent, but not from an agent after that one.
    """
    present = holders.agents[-1]
    return any(row.id == present for row in route) and not (
        present == native.asked and native.owner not in holders.agents and any(row.id == native.owner for row in route))


def _next_agent(native: NativeQuestion, holders: QuestionHolders, route: tuple[staff.StaffRow, ...],
                available: Callable[[staff.StaffRow], bool]) -> staff.StaffRow | None:
    """Return the agent that gets the question after its present agent. An agent that lost the question has no place."""
    place = (next(number for number, row in enumerate(route, 1) if row.id == holders.agents[-1])
             if _holds_question(native, holders, route) else 0)
    following = [row for row in route[place:] if row.id not in holders.agents]
    return next((row for row in following if available(row)), following[-1] if following else None)


def _next_holders(native: NativeQuestion, saved: QuestionHolders | None, route: tuple[staff.StaffRow, ...],
                  members: staff.StaffSnapshot, moment: datetime, available: Callable[[staff.StaffRow], bool],
                  answered: datetime | None) -> QuestionHolders:
    """Return the state of one question from New item now. An order is due while this state has an order reason.

    The first agent gets one order after the owner wait. The question goes on to the next agent of its route
    after the producer wait with no answer, or at once when its present agent is gone. It never goes back.
    The wait starts at the first try of an order, and again at its delivery. So a failed send never stops the question.
    An answer of nate starts the wait again. A new owner that then has no order gets it after that wait.
    """
    owner_minutes, producer_minutes = question_wait_minutes()
    asked = _sent_moment(native)
    holders = saved or QuestionHolders((native.owner,), max(asked, answered or asked))
    waited = moment >= holders.since + timedelta(minutes=owner_minutes if saved is None else producer_minutes)
    present = holders.agents[-1]
    holds = _holds_question(native, holders, route)
    # An agent can lose the question to a new owner and stay on the route.
    taken = not holds and any(row.id == present for row in route)
    after_answer = taken and holders.since == answered
    if after_answer and not waited:
        return holders
    unanswered = saved is not None and waited and not after_answer
    holders = replace(holders, late=holders.late or unanswered)
    gone = not holds or not available(next(row for row in route if row.id == present))
    if (gone or unanswered) and (target := _next_agent(native, holders, route, available)) is not None:
        member = members.by_id(present)
        name = member.name if member is not None else "the agent before you"
        reason = ("the item has a new owner" if taken else f"{name} is no longer its agent" if not holds
                  else f"{name} is not available" if gone
                  else f"it still has no answer from {name}")
        return QuestionHolders((*holders.agents, target.id), moment, holders.late, reason)
    if saved is None and waited:
        return replace(holders, since=moment, order_reason="it has no answer")
    return holders


def _send_native_question(item: ListItem, native: NativeQuestion, keeper: staff.StaffId, receipts: Path,
                          members: staff.StaffSnapshot, moment: datetime) -> None:
    """Save the present agent of one question from New item, then send the order that is due."""
    question_id = native.question.question_id
    route = _native_route(native, members, keeper)
    if not route:
        raise ListError("No agent can answer the question.")
    path = _holders_path(receipts, item.id, question_id)
    saved = _question_holders(item, native, route, receipts, moment, save=True)
    holders = _next_holders(native, saved, route, members, moment,
                            partial(_available_for_question, receipts=receipts, subject=f"{item.id}-{question_id}"),
                            _nate_answered(item, native))
    if saved is None and not holders.order_reason:
        return
    if holders != saved:
        # The wait and the Late mark must not depend on the result of the send.
        _save_holders(path, holders)
    if not holders.order_reason:
        return
    target = members.by_id(holders.agents[-1])
    if target is None:
        raise ListError(f"The agent {holders.agents[-1]} has no staff row.")
    text = _question_order_text(f"List item {item.number}", native.question, holders.order_reason,
                                question_answer_command(keeper, item.id, question_id), native.kind)
    since = now()
    # The key stops a second copy when the job ends between the send and the save.
    _ = _send_assignment_notice(target, text, urgent=True, once_key=f"list-question-late:{path.name}:{target.id}")
    _save_holders(path, replace(holders, since=since, order_reason=""))


def _end_late(keeper: staff.StaffId, item: ListItem, native: NativeQuestion) -> None:
    """Remove the Late mark of what nate sent, because no agent must answer it now. Its item can stay New."""
    path = _holders_path(_question_receipts(folder(keeper)), item.id, native.order_id)
    with _report_file_fault(path), suppress(ValueError):
        if (holders := _read_holders(path)) is not None and holders.late:
            _save_holders(path, replace(holders, late=False))


def _waiting_reports(keeper: staff.StaffId, item: ListItem, *, save: bool) -> Iterator[NativeQuestion]:
    """Read the reports that wait for a first answer. A report with an unreadable record never stops the others.

    When nate asks a question on the card of a report, the List question has the next orders.
    A save removes the Late mark of each report that waits no more. A page saves nothing.
    """
    for key in _routed_reports(item):
        try:
            native = _read_sent_report(item, key)
        except RECORD_FAULTS as error:
            print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)
            continue
        if not native.accepts_answer or native.reply is not None or native.wait > 1 or native.replaced_by:
            if save:
                _end_late(keeper, item, native)
        elif on_report_route(_stored_moment(native.question.asked_at)):
            yield native


def _open_native_questions(store: record_store.NumberedRecords, headers: QuestionHeaders
                           ) -> Iterator[tuple[ListItem, NativeQuestion]]:
    """Read what waits from New item. A Closed or Parked item gives none.

    A question or a report gives none while an agent waits for nate with a later question. Its Late mark ends,
    because an order can go out in the same run in which the agent asks nate.
    """
    for identity, fields in headers.items():
        reported = (fields.get("state") == ItemState.NEW and new_item_dialog.KEY_PREFIX in
                    fields.get("report", "") + fields.get("later_reports", ""))
        if fields.get("state") == ItemState.CLOSED or not (fields.get("question_registration") or reported):
            continue
        operation_deadline.check()
        try:
            item = list_records.load(store.owner, identity)
            waiting = ((*waiting_native_questions(item), *_waiting_reports(store.owner, item, save=True))
                       if item.parked_until is NoTimestamp.UNSET else ())
        except RECORD_FAULTS as error:
            print(f"the_list: {identity}: question reminder: {error}", file=sys.stderr)
            continue
        for native in waiting:
            if _nate_must_answer(item, native):
                _end_late(store.owner, item, native)
            else:
                yield item, native


def _send_native_questions(store: record_store.NumberedRecords, members: staff.StaffSnapshot, moment: datetime,
                           headers: QuestionHeaders) -> None:
    for item, native in _open_native_questions(store, headers):
        try:
            _send_native_question(item, native, store.owner, _question_receipts(store.folder()), members, moment)
        except (*RECORD_FAULTS, subprocess.SubprocessError) as error:
            print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)


def _at_work(identity: staff.StaffId, members: staff.StaffSnapshot) -> bool:
    """Tell if this member is in the current staff and has no exit request."""
    member = members.by_id(identity)
    return member is not None and not isinstance(member.exited, staff.Exited) and member in staff.active(members, member.kind)


def _change_of_question(item: ListItem, question_id: str) -> str | None:
    """Return the key of the change that holds this waiting question."""
    from scripts.production import item_changes
    if any(question.question_id == question_id for question in _reply_questions(item)):
        return None
    return next((key for key, question in item_changes.open_questions(item) if question.question_id == question_id), None)


def _answer_refusal(item: ListItem, question_id: str, reason: str) -> str:
    """Name the ID of each question that waits on the item."""
    waits = _open_waits(item)
    if any(question.question_id == question_id for question in _reply_questions(item)) or waits.keys() <= open_question_ids(item):
        return reason
    return "Unknown question. Use " + " or ".join(f"--question {identity}" for identity in waits) + "."


def _open_waits(item: ListItem) -> dict[str, None]:
    """Return the ID of each question and each report that waits on an item in any state, in order."""
    from scripts.production import item_changes
    waits = [*sorted(open_question_ids(item)), *(question.question_id for _, question in item_changes.open_questions(item)),
             *(native.question.question_id for native in waiting_native_questions(item))]
    for key in _sent_reports(item):
        # One unreadable record must not hide the other waits.
        with suppress(*RECORD_FAULTS):
            native = _read_sent_report(item, key)
            if native.accepts_answer and not native.replaced_by:
                waits.append(native.question.question_id)
    return dict.fromkeys(waits)


def _answer_commands(keeper: staff.StaffId, item: ListItem, question_id: str) -> tuple[str, ...]:
    """Return the commands that can save the words of a refused answer.

    An open wait keeps its command. An ended wait of a report gives the open wait of the same report, or none.
    Another ID gives each open wait of the item. Each follow-up of a question is a wait of its item.
    """
    waits = tuple(_open_waits(item))
    if question_id in waits or any(q.question_id == question_id and q.answer is None for q in _reply_questions(item)):
        waits = (question_id,)
    elif (report := _named_report(item, question_id)) is not None:
        related = {report.question.question_id, *(question.question_id for question in report.replaced_by)}
        waits = tuple(identity for identity in waits if identity in related)
    return tuple(question_answer_command(keeper, item.id, identity) for identity in waits)


def sent_answer_commands(key: str) -> tuple[str, ...] | None:
    """Return the commands that can answer a New item on the List now. Return None when it has no List item."""
    if (found := _sent_on_list(key)) is None:
        return None
    keeper, item, native = found
    return _answer_commands(keeper, item, native.question.question_id)


def _question_answerers(keeper: staff.StaffId, item: ListItem, native: NativeQuestion,
                        members: staff.StaffSnapshot) -> tuple[staff.StaffRow, ...]:
    """Return the agents on the route of a New item, then the agents that had it before the route changed."""
    route = _native_route(native, members, keeper)
    holders: QuestionHolders | None = None
    # An unreadable record must not stop an answer.
    with suppress(ValueError, OSError):
        holders = _read_holders(_holders_path(_question_receipts(folder(keeper)), item.id, native.order_id))
    identities = dict.fromkeys((*(row.id for row in route), *(holders.agents if holders is not None else ())))
    return tuple(row for identity in identities if (row := members.by_id(identity)) is not None)


def _repeats_native_answer(keeper: staff.StaffId, item: ListItem, native: NativeQuestion, words: str,
                           answerer: staff.StaffRow) -> bool:
    """Tell if this agent already saved these words as the answer of a New item question."""
    key = console_text.key_for_identity("reply", f"list/{keeper}/{item.id}/{native.question.question_id}")
    return (native.reply is not None and native.reply.sender == answerer.id
            and native.reply.words == console_text.saved_form(words, key))


def _require_answerer(answerers: tuple[staff.StaffRow, ...], answerer: staff.StaffRow, noun: str) -> None:
    if answerer.id not in (row.id for row in answerers):
        raise list_records.NotAnAnswerer(f"Only {' or '.join(row.name for row in answerers)} can answer this {noun}.")


def _first_answer_stays(native: NativeQuestion, reply: list_exchange.Message | review_submissions.SavedAnswer,
                        members: staff.StaffSnapshot) -> ListError:
    sender = members.by_id(staff.StaffId(str(reply.sender)))
    return ListError(f"{sender.name if sender is not None else reply.sender} already answered this {native.noun}. "
                     + "The first answer stays.")


def _save_in_native_record(native: NativeQuestion, words: str, answerer: staff.StaffRow,
                           members: staff.StaffSnapshot) -> bool:
    """Save the answer with its real author. A repeat by the same agent saves nothing."""
    from scripts.review_links import review_submissions
    if native.reply is not None and not native.accepts_answer and native.reply.sender != answerer.id:
        raise _first_answer_stays(native, native.reply, members)
    try:
        return review_submissions.answer(native.message, words, answerer.id, members=members, wait=native.wait)
    except review_submissions.SubmissionError as error:
        saved = review_submissions.sent_item(native.message)
        if saved.answer is not None and not saved.awaiting_reply:
            raise _first_answer_stays(native, saved.answer, members) from error
        raise ListError(str(error)) from error


def _named_wait(waits: tuple[str, ...], named: str, sent: review_submissions.SentItem) -> str:
    """Return the ID of the wait that a command names.

    An old command has a reply code. The code only tells which wait the command is for, and gives no permission.
    A command with no ID, or with the code of an ended wait, is for the first wait.
    """
    if named in waits:
        return named
    newest = named and reply_tokens.matches(reply_tokens.SavedReplyHash(sent.reply_hash), reply_tokens.RawReplyToken(named))
    # A follow-up that is a List question has its own ID, so it is not in these waits.
    return waits[min(sent.wait, len(waits)) - 1] if newest else waits[0]


def answer_sent_item(key: str, words: str, answerer: staff.StaffRow, members: staff.StaffSnapshot, named: str = "") -> bool:
    """Save an answer for a full New item key. With no List item, the same agents can answer."""
    from scripts.review_links import review_submissions
    sent = review_submissions.sent_item(key)
    if (found := _sent_on_list(key)) is not None:
        keeper, item, native = found
        if native.kind is ReportKind.QUESTION:
            questions = {question.question.question_id: question for question in native_questions(item)}
            native = questions[_named_wait(tuple(questions), named, sent)]
        else:
            _require_open_wait(native, _named_wait(_report_waits(native), named, sent))
        return answer_native_question(keeper, item, native, words, answerer, members)
    kind = new_item_dialog.read_submission_key(key).kind
    native = NativeQuestion(question_record.Question(question_record.wait_id(_report_id(key), sent.wait), sent.filed, ""),
                            sent.asked, sent.asked, sent.owner, key, sent.answer, ReportKind(kind.value.capitalize()), sent.awaiting_reply, sent.wait)
    _require_open_wait(native, _named_wait(_report_waits(native), named, sent))
    _require_answerer(_native_route(native, members, sent.owner), answerer, native.noun)
    return _save_in_native_record(native, words, answerer, members)


def answer_native_question(keeper: staff.StaffId, item: ListItem, native: NativeQuestion, words: str,
                           answerer: staff.StaffRow, members: staff.StaffSnapshot) -> bool:
    """Save the answer of an agent that has or had a New item. The first saved answer stays. Return False for a repeat."""
    question_id, question = native.question.question_id, native.kind is ReportKind.QUESTION
    if question and _repeats_native_answer(keeper, item, native, words, answerer):
        return False
    _require_answerer(_question_answerers(keeper, item, native, members), answerer, native.noun)
    if not question:
        saved_now = _save_in_native_record(native, words, answerer, members)
        _end_late(keeper, item, native)
        return saved_now
    key = console_text.key_for_identity("reply", f"list/{keeper}/{item.id}/{question_id}")

    def repeated(current: ListItem) -> bool:
        found = next((found for found in native_questions(current) if found.message == native.message), None)
        if found is None or (reply := found.reply) is None:
            return False
        if _repeats_native_answer(keeper, current, found, words, answerer):
            return True
        raise _first_answer_stays(found, reply, members)

    if repeated(item):
        return False
    settled = console_text.settle(words, "reply", key=key)
    try:
        # The old reply command uses the same request, so the two commands cannot save two answers.
        saved = save_message(keeper, item.id, sender=answerer.id, action=list_exchange.ConversationAction.REPLY,
                             words=settled.words, reply_to=native.message, request=f"source-reply/{native.message}",
                             log_source=answerer.name, review_unavailable=settled.unavailable or "")
    except ListError:
        if repeated(list_records.load(keeper, item.id)):
            return False
        raise
    if saved is None:
        raise ListError(f"Cannot save the answer to {item.id} {question_id}.")
    console_text.clear_refusal(key)
    return not saved.repeated


def _change_question_unit(row: Mapping[str, str], members: staff.StaffSnapshot) -> staff.StaffId | None:
    """Return the unit of the change. A retired or exited unit gives its place to its showrunner."""
    unit = staff.StaffId(row.get("Producer", ""))
    chain = (*investigation.owner_chain(unit, members), staff.StaffId(row.get("Production", "")))
    return next((identity for identity in chain if _at_work(identity, members)), None)


def _change_question_producer(item: ListItem | None, unit: staff.StaffId | None, members: staff.StaffSnapshot,
                              keeper: staff.StaffId) -> staff.StaffId:
    """Return the producer of the List item, else of the unit in the producer map, else the List producer.

    A producer that is not at work gives its place to the List producer.
    """
    from scripts.production import producer_map
    producer = item.producer if item is not None else ""
    if item is None and unit is not None:
        mapped = producer_map.producer_for(unit, members)
        producer = mapped.producer.id if isinstance(mapped, producer_map.MappedProducer) else ""
    return producer if producer and _at_work(producer, members) else keeper


def require_change_answerer(row: Mapping[str, str], asked: tuple[staff.StaffId, ...], answerer: staff.StaffRow,
                            members: staff.StaffSnapshot) -> None:
    """Let each agent that has the change, its List item or an order for its question answer. Refuse each other agent."""
    listed = record_store.list_keeper(conf.read_or_repository("console"), members)
    keeper = listed.id if listed is not None else staff.StaffId("")
    item: ListItem | None = None
    # An unreadable item must not stop an answer.
    with suppress(ListError, ValueError, OSError):
        item = list_records.load(keeper, row["Item"]) if keeper and row.get("Item") else None
    unit = staff.StaffId(row.get("Producer", ""))
    # An agent can repeat its answer command after the answer, so an answered question also counts.
    messages = item.conversation.messages if item is not None and item.conversation else ()
    recipients = [message.recipient for message in messages if message.source_slot and message.recipient]
    identities = dict.fromkeys((
        *asked, *recipients, *investigation.owner_chain(unit, members), staff.StaffId(row.get("Production", "")),
        *((item.owner, item.producer) if item is not None else ()),
        _change_question_producer(item, _change_question_unit(row, members), members, keeper), keeper))
    answerers = tuple(member for identity in identities if (member := members.by_id(staff.StaffId(identity))) is not None)
    _require_answerer(answerers, answerer, "change")


def change_question_order(store: record_store.NumberedRecords, key: str, item_id: str,
                          question: question_record.Question, unit: staff.StaffId | None, members: staff.StaffSnapshot,
                          moment: datetime) -> QuestionOrder | None:
    """Return the order that is due for one open question on a change, or None.

    The first order goes to the agent that the page names. The second order goes to the unit of the change.

    The receipt has the number of the List item of the change, so a move of the change sends no second order.
    A change with no item uses its own key. A missing or unreadable item never stops the order.
    With no unit at work, or with one agent for both orders, the second order has no agent.
    A new question always has its time. With no readable time the question is old, and its first order is due now.
    """
    item: ListItem | None = None
    if item_id:
        try:
            item = list_records.load(store.owner, item_id)
        except (ListError, ValueError, OSError) as error:
            print(f"the_list: {key}: question reminder: {item_id}: {error}", file=sys.stderr)
    if item is not None and item.parked_until is not NoTimestamp.UNSET:
        return None
    subject = item_id or key.replace("/", "-")
    receipts = _question_receipts(store.folder())
    reminder = _question_reminder_due(subject, _timed_question(question), receipts, moment)
    if reminder is None or _question_receipt(receipts, subject, question.question_id, QuestionReminder.SECOND).exists():
        return None
    producer = _change_question_producer(item, unit, members, store.owner)
    asked = question.recipient_id(producer)
    first = asked if _at_work(asked, members) else producer
    reply_command = cast(Callable[[str, str], str], import_module("scripts.review_links.change_page").reply_command)
    place = f"change {key}" + (f" (List item {item.number})" if item is not None else "")
    return QuestionOrder(subject, place, question, reminder, first,
                         NoSecondAgent.RECEIPT_ONLY if unit is None or unit == first else unit,
                         reply_command(key, question.question_id))


def _delivery_question_order(store: record_store.NumberedRecords, key: str, row: Mapping[str, str], delivery: Path,
                             members: staff.StaffSnapshot, moment: datetime) -> QuestionOrder | None:
    """Read the open question from the delivery file of a change."""
    from scripts.production import delivery_state
    from scripts.review_links import review_items
    fields = cast(object, json.loads(delivery.read_text(encoding="utf-8")))
    asked = review_items.decode_change_delivery(fields).question
    if not isinstance(asked, delivery_state.OpenQuestion) or isinstance(asked, review_items.OpenFeedback):
        return None
    handed_at = review_items.delivery_time(fields, "handed_at")
    question = question_record.Question(asked.question_id, handed_at.isoformat() if handed_at is not None else "", asked.text)
    return change_question_order(store, key, row.get("Item", ""), question, _change_question_unit(row, members),
                                 members, moment)


def _keep_change_receipts(receipts: Path, key: str, item_id: str, question: question_record.Question) -> None:
    """Copy the receipts that name the change to the name of its item. The old files stay."""
    for reminder in QuestionReminder:
        earlier = _question_receipt(receipts, key.replace("/", "-"), question.question_id, reminder)
        receipt = _question_receipt(receipts, item_id, question.question_id, reminder)
        if earlier.exists() and not receipt.exists():
            write_text_atomic(receipt, earlier.read_text(), new_file_mode=0o600)


def _moved_change_question_orders(store: record_store.NumberedRecords, members: staff.StaffSnapshot,
                                  moment: datetime, headers: QuestionHeaders) -> list[QuestionOrder]:
    """Read the open questions on changes from the conversations of their List items, also of a Closed item."""
    from scripts.production import item_changes
    due: list[QuestionOrder] = []
    for identity, fields in headers.items():
        if "source_slot" not in (words := fields.get("conversation", "")):
            continue
        operation_deadline.check()
        try:
            conversation = list_exchange.decode_conversation(words)
            if conversation is None or not any(message.source_slot for message in conversation.waiting()):
                continue
            item = list_records.load(store.owner, identity)
            for key, question in item_changes.open_questions(item):
                unit = _change_question_unit(item_changes.cells(item, key), members)
                _keep_change_receipts(_question_receipts(store.folder()), key, item.id, question)
                if order := change_question_order(store, key, item.id, question, unit, members, moment):
                    due.append(order)
        except (ListError, ValueError, OSError) as error:
            print(f"the_list: {identity}: question reminder: {error}", file=sys.stderr)
    return due


def due_change_question_orders(store: record_store.NumberedRecords, members: staff.StaffSnapshot,
                               moment: datetime, headers: QuestionHeaders | None = None) -> list[QuestionOrder]:
    """Return the due orders for the questions on open changes.

    A change with a verdict gets no order. After the move of the changes, the List items hold the questions.
    """
    from scripts.production import change_review, change_routing, list_settings
    folder = change_routing.lists_directory_if_configured()
    if list_settings.read_routes(store.folder())[list_settings.Family.CHANGES] is list_settings.Route.MOVED:
        return _moved_change_question_orders(store, members, moment, question_headers(store) if headers is None else headers)
    if folder is None:
        return []
    root = change_routing.review_root()
    deliveries = {path.name: path for path in root.glob(change_routing.DELIVERY_PREFIX + "*")}
    due: list[QuestionOrder] = []
    for path in sorted(folder.glob(change_review.PREFIX + "*.md")):
        operation_deadline.check()
        try:
            snapshot = change_review.review_snapshot(path, include_reviewed=False)
        except (change_review.ChangeReviewError, ValueError, OSError) as error:
            print(f"the_list: {path.name}: question reminder: {error}", file=sys.stderr)
            continue
        for row in (*snapshot.pending, *snapshot.reviewed):
            delivery = deliveries.get(change_routing.delivery_name(path.resolve(), row["#"]))
            if row.get("Verdict") or delivery is None:
                continue
            key = f"{path.stem.removeprefix(change_review.PREFIX)}/{row['#']}"
            try:
                order = _delivery_question_order(store, key, row, delivery, members, moment)
            except RECORD_FAULTS as error:
                print(f"the_list: {key}: question reminder: {error}", file=sys.stderr)
                continue
            if order is not None:
                due.append(order)
    return due


def _send_question_orders(orders: Iterable[QuestionOrder], receipts: Path, members: staff.StaffSnapshot) -> None:
    for order in orders:
        try:
            _send_question_order(order, receipts, members)
        except (*RECORD_FAULTS, subprocess.SubprocessError) as error:
            print(f"the_list: {order.subject}: question reminder: {error}", file=sys.stderr)


def _item_question_order(item: ListItem, waiting: question_record.Question, reminder: QuestionReminder,
                         keeper: staff.StaffId) -> QuestionOrder:
    first, second = _question_agents(item, waiting, keeper)
    return QuestionOrder(item.id, f"List item {item.number}", waiting, reminder, first, second,
                         question_answer_command(keeper, item.id, waiting.question_id))


def _feedback_orders(store: record_store.NumberedRecords, members: staff.StaffSnapshot,
                     moment: datetime, headers: QuestionHeaders) -> Iterator[QuestionOrder]:
    from scripts.production import change_review, item_changes
    source_rows: dict[str, dict[str, dict[str, str]]] = {}

    def still_with_team(item: ListItem, receipt: PageRequest) -> bool:
        key = receipt.form_words
        if item_changes.moved():
            return key in item.record_details and feedback_with_team(receipt, item_changes.cells(item, key))
        owner, _, number = key.rpartition("/")
        if owner not in source_rows:
            rows = change_review.review_rows(change_review.list_file(owner))
            source_rows[owner] = {row["#"]: row for row in rows}
        row = source_rows[owner].get(number)
        return row is not None and feedback_with_team(receipt, row)

    receipts = _question_receipts(store.folder())
    for identity, fields in headers.items():
        if (fields.get("state") in (ItemState.DELIVERED, ItemState.CLOSED) or fields.get("parked_until")
                or "/" not in fields.get("reviews", "") or fields.get("eta") != EtaStatus.NO_ETA_YET):
            continue
        operation_deadline.check()
        try:
            item = list_records.load(store.owner, identity)
            if item.parked_until is not NoTimestamp.UNSET or isinstance(item.eta, (date, EtaRange)):
                continue
            seen: set[str] = set()
            newer: list[PageRequest] = []
            for pressed, receipt in pending_change_feedback(item, needs_eta=True):
                key = receipt.form_words
                if key in seen or key not in item.reviews:
                    continue
                seen.add(key)
                request = "feedback-" + hashlib.sha256(receipt.request.encode()).hexdigest()
                recipient = (item.owner if not isinstance(item.owner, UnassignedOwner) and _at_work(item.owner, members)
                             else store.owner)
                question = question_record.Question(request, pressed.isoformat(), receipt.words, recipient=recipient)
                reminder = _question_reminder_due(identity, question, receipts, moment)
                if reminder is None:
                    newer.append(receipt)
                    continue
                # Defer row reads until an order is due. Newer feedback with the team blocks older orders.
                if any(still_with_team(item, press) for press in newer):
                    break
                newer.clear()
                if not still_with_team(item, receipt):
                    continue
                first, second = _question_agents(item, question, store.owner)
                yield QuestionOrder(identity, key, question, reminder, first,
                                    second if _at_work(second, members) else NoSecondAgent.RECEIPT_ONLY, "", needs_eta=True)
                break
        except (*RECORD_FAULTS, change_review.ChangeReviewError) as error:
            print(f"the_list: {identity}: feedback reminder: {error}", file=sys.stderr)


def remind_unanswered_questions(store: record_store.NumberedRecords, members: staff.StaffSnapshot) -> None:
    """Send the urgent orders for a question of nate with no answer, on a List item or on a change (List 2495).

    The agent that the page names gets an order after the first wait. The second agent gets one after the
    second wait, measured from the first order. A receipt file keeps each order to one send.
    What nate sent from New item goes along its route instead.
    A fault in the change read never stops the orders of the List items.
    """
    from scripts.production import change_review
    receipts = _question_receipts(store.folder())
    moment = now()
    headers = question_headers(store)
    for item, waiting, reminder in due_question_reminders(store, moment, headers):
        try:
            # A late reply is safe. A lock during the send can delay a new question.
            current = list_records.load(store.owner, item.id)
            if current.parked_until is not NoTimestamp.UNSET:
                continue
            question = next((q for q in active_questions(current)
                             if q.question_id == waiting.question_id and q.answer is None), None)
            if question is not None:
                _send_question_order(_item_question_order(current, question, reminder, store.owner), receipts, members)
        except (*RECORD_FAULTS, subprocess.SubprocessError) as error:
            print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)
    _send_question_orders(_feedback_orders(store, members, moment, headers), receipts, members)
    _send_native_questions(store, members, moment, headers)
    try:
        changes = due_change_question_orders(store, members, moment, headers)
    except (*RECORD_FAULTS, change_review.ChangeReviewError) as error:
        print(f"the_list: changes: question reminder: {error}", file=sys.stderr)
        return
    _send_question_orders(changes, receipts, members)


def start_scheduled_job(interval: timedelta) -> None:
    """Start the scheduled check as its own user unit, so Herdr upkeep does not wait for its sends.

    One unit name lets one check run at a time; a start while it runs changes nothing.
    """
    if remote.local_machine() != staff.OWNER_MACHINE:
        return
    run_limit = math.ceil((_SCHEDULED_CHECK_SENDS + 1) * _scheduled_send_seconds())
    environment = [f"--setenv={name}={os.environ[name]}" for name in _SCHEDULED_JOB_ENVIRONMENT
                   if name in os.environ]
    root = Path(__file__).resolve().parents[2]
    command = ["systemd-run", "--user", "--collect", "--quiet", f"--unit={SCHEDULED_JOB_UNIT}",
               f"--property=RuntimeMaxSec={run_limit}", *environment,
               str(root / "scripts/lib/py"), str(Path(__file__).resolve()),
               "fire-scheduled", "--interval-seconds", str(interval.total_seconds())]
    limit = operation_deadline.remaining(_SCHEDULED_JOB_START_SECONDS)
    started = subprocess.run(command, capture_output=True, text=True, timeout=limit, check=False)
    if started.returncode == 0:
        return
    active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", f"{SCHEDULED_JOB_UNIT}.service"],
                            capture_output=True, timeout=operation_deadline.remaining(_SCHEDULED_JOB_START_SECONDS),
                            check=False)
    if active.returncode != 0:
        raise ListError(started.stderr.strip() or "the scheduled check did not start")


def save_page_schedule(keeper: staff.StaffId, identity: str, operation: ScheduleOperation,
                       edits: ScheduleChanges, *, scope: ScheduleScope, expected: ScheduleExpectation,
                       repeat_zone: ZoneInfo, receipt: PageRequest, action_words: str = "") -> ListEdit:
    """Save the schedule and the page receipt in one write."""
    def edit(item: ListItem, moment: datetime) -> ListItem:
        if item.state is ItemState.CLOSED:
            raise ActionChanged("Reopen the item before changing its schedule.")
        existing = item.schedule
        if operation is not ScheduleOperation.EDIT and item.state is not ItemState.SCHEDULED:
            raise ActionChanged("This item has no active schedule.")
        if operation is ScheduleOperation.REMOVE:
            remaining = _remove_schedule(existing, scope, expected)
            state = ItemState.SCHEDULED if isinstance(remaining, ScheduledSeries) else ItemState.WORKING
            return replace(item, schedule=remaining, state=state)
        if operation is ScheduleOperation.START_NOW:
            start: ScheduleChanges = {"start": moment, "start_feedback": edits.get("start_feedback", "")}
            schedule = _schedule_edit(existing, start, scope, moment,
                                      repeat_zone=repeat_zone, expected=expected)
        else:
            if not edits.get("words", "").strip():
                raise question_record.AnswerRefused("Enter an instruction for the start time.")
            if "start" in edits and edits["start"] <= moment:
                raise question_record.AnswerRefused("Choose a future start time.")
            schedule = _schedule_edit(existing, edits, scope, moment, repeat_zone=repeat_zone, expected=expected)
        _check_series_limit(schedule)
        return replace(item, state=ItemState.SCHEDULED, schedule=schedule, parked_until=NoTimestamp.UNSET)

    return _change(keeper, identity, edit, FieldChange("Updated", {}), PAGE_SOURCE, page_action=receipt,
                   action_words=action_words)


def _say_schedule(schedule: Schedule) -> None:
    if isinstance(schedule, ScheduledSeries):
        print("Repeats: " + schedule.describe(), flush=True)
    elif isinstance(schedule, ScheduledRun):
        print("Does not repeat", flush=True)


def update(keeper: staff.StaffId, identity: str, changes: ItemChanges, *, source: str) -> ListItem:
    return _update(keeper, identity, changes, source=source, schedule_edits={}).item


def refresh_evidence(keeper: staff.StaffId, identity: str, evidence: str) -> ListItem:
    """Rewrite an open item's evidence with no log entry and no unread mark: a repeat read is not news."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        _open(item)
        if item.evidence == evidence:
            return item
        changed = replace(item, evidence=evidence)
        validate_item(changed)
        _save_ask_changes(store, item, changed)
        return changed


DELIVERED_MARK = "Done."
NOTHING_OPEN = "Nothing is open."
NOT_PROVED = "Live, not proved yet."
DELIVER_COMMAND = "Use deliver with --how, --where and --proof to move an item to Delivered."
FIXED_DELIVERY = "The Delivered status is fixed. Move the item to another state to change it."
CONVERSION_PROOF = "Give --proof to write the status of an item that is already Delivered."
NOT_FIXED_STATES = "Use not-fixed only on a Delivered report item."


class DeliveryRule(Enum):
    """Say how an update may write the Delivered state."""

    FREE = "an internal write"
    FIXED = "a CLI update: no move to Delivered, and no new status or next step on a Delivered item"
    SCRIPTED = "the deliver command: no second delivery of a Delivered item"
    CONVERTED = "the deliver command: write the fixed status once on an item that went Delivered without it"


@dataclass(frozen=True)
class DeliveryFacts:
    """Hold what nate can now do, where, and the one real use that proved it."""

    how: str
    where: str
    proof: str = ""


def _fact(name: str, text: str) -> str:
    fact = " ".join(text.split()).rstrip(".")
    if not fact:
        raise ListError(f"--{name} needs one sentence.")
    return fact + "."


def delivered_when(moment: datetime) -> str:
    return f"Delivered {shown_time(moment, labeled=True)}"


def delivery_status(facts: DeliveryFacts, when: str) -> str:
    """Build the fixed Delivered status: one line each for How, Where, When and Proof.

    An empty where leaves the Where line out. An empty proof gives the not proved status.
    """
    lines = [f"How: {_fact('how', facts.how)}"]
    if facts.where.strip():
        lines.append(f"Where: {_fact('where', facts.where)}")
    lines.append(f"When: {when}.")
    if not facts.proof.strip():
        return "\n".join((NOT_PROVED, *lines))
    return "\n".join((DELIVERED_MARK, *lines, f"Proof: {_fact('proof', facts.proof)}"))


def delivered_status_lines(item: ListItem) -> tuple[str, ...]:
    """Give the How, Where, When and Proof lines of a scripted Delivered status, or none."""
    first, _, rest = item.latest_status.partition("\n")
    if item.state not in (ItemState.DELIVERED, ItemState.CLOSED) or first != DELIVERED_MARK or not rest:
        return ()
    return tuple(rest.splitlines())


def first_delivered_time(item: ListItem) -> datetime:
    """Read the time of the first log entry that moved the item to Delivered."""
    for entry in item.log:
        if isinstance(entry.what, FieldChange) and entry.what.fields.get("state") == ItemState.DELIVERED:
            return entry.time
    if isinstance(item.state_entered, datetime):
        return item.state_entered
    raise ListError(f"{item.id}: the log does not show when the item went Delivered.")


def study_report_link(item: ListItem) -> str:
    """Read the report from the latest saved proof."""
    return item_links.report_link(item.proofs[-1].words) if item.proofs else ""


def _same_delivery(item: ListItem, changes: ItemChanges, proof: str) -> bool:
    if not item.proofs or item.proofs[-1].words != proof or not item.latest_status.startswith(DELIVERED_MARK):
        return False
    def facts(status: str) -> list[str]:
        return [line for line in status.splitlines() if not line.startswith("When: ")]
    return facts(item.latest_status) == facts(changes.get("latest_status", ""))


def deliver(keeper: staff.StaffId, identity: str, facts: DeliveryFacts, *, source: str,
            assigned_to: staff.StaffRow | AllItems = AllItems.INCLUDED) -> ListEdit:
    """Move an item to Delivered with the fixed status that the script writes.

    The when comes from the clock. Without a proof the item stays Working as live, not proved yet.
    An item that went Delivered before the fixed status existed gets the status once,
    with the time it first went Delivered.
    """
    _ = _fact("where", facts.where)
    item = list_records.load(keeper, identity)
    rule = DeliveryRule.SCRIPTED
    moment = now()
    if item.state is ItemState.DELIVERED and not delivered_status_lines(item):
        if not facts.proof.strip():
            raise ListError(CONVERSION_PROOF)
        rule, moment = DeliveryRule.CONVERTED, first_delivered_time(item)
    status = delivery_status(facts, delivered_when(moment))
    changes: ItemChanges = ({"state": ItemState.DELIVERED, "latest_status": status, "next_step": NOTHING_OPEN,
                             "eta": EtaStatus.DELIVERED}
                            if facts.proof.strip() else {"state": ItemState.WORKING, "latest_status": status})
    return _update(keeper, identity, changes, source=source, schedule_edits={}, assigned_to=assigned_to,
                   delivery=rule, proof_words=facts.proof, proof_time=moment, read_runs=item.run_deliveries)


def not_fixed(keeper: staff.StaffId, identity: str, words: str, reason: str, *, source: str,
              assigned_to: staff.StaffRow | AllItems = AllItems.INCLUDED) -> ListItem:
    """Record nate's Not fixed, said outside the Studio, on a Delivered report item.

    The item goes to Working with the same state change as the Studio button, under the producer's name.
    The latest status quotes nate's words and gives the reason.
    """
    words = " ".join(words.split())
    reason = _fact("reason", reason)
    if not words:
        raise ListError("--words needs nate's words.")
    scope: staff.StaffId | AllItems = AllItems.INCLUDED
    if assigned_to is not AllItems.INCLUDED:
        source, scope = assigned_to.name, assigned_to.id

    def edit(item: ListItem, _: datetime) -> ListItem:
        _open(item)
        if not isinstance(list_records.ask_report(item), ListReport) or item.state is not ItemState.DELIVERED:
            raise ListError(NOT_FIXED_STATES)
        eta = EtaStatus.NO_ETA_YET if item.eta == EtaStatus.DELIVERED else item.eta
        return replace(item, state=ItemState.WORKING, latest_status=f'Not fixed: "{words}" {reason}', next_step="",
                       eta=eta)

    def event(item: ListItem) -> FieldChange:
        return FieldChange("Updated", {"state": item.state, "latest_status": item.latest_status, "next_step": "",
                                       "eta": item.eta})

    return _change(keeper, identity, edit, event, source, assigned_to=scope).item


def save_title(keeper: staff.StaffId, identity: str, request: str, before: str, title: str) -> ListItem:
    """Save the title at the shown value and keep a receipt for retries."""
    receipt = PageRequest(request, "edit-title", title, before)
    return _update(keeper, identity, {"title": title}, source="nate", schedule_edits={}, page_edit=receipt).item


def added_words(item: ListItem) -> str:
    """Give the words that filed the item: the latest status of its Added log line."""
    for change in item.log:
        if isinstance(change.what, FieldChange) and change.what.action == "Added":
            return change.what.fields.get("latest_status", "")
    return ""


def item_description(item: ListItem) -> str:
    """Give the saved description, the report words, or the words that filed the item."""
    if item.description:
        return item.description
    return report.words if isinstance(report := list_records.ask_report(item), ListReport) else added_words(item)


def _description_text(description: str) -> str:
    text = description.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ListError("Write a description before you save it.")
    return text


def save_description(keeper: staff.StaffId, identity: str, request: str, before: str, description: str) -> ListItem:
    """Save the description at the shown value and keep a receipt for retries."""
    description = _description_text(description)
    receipt = PageRequest(request, "edit-description", description, before)
    return _update(keeper, identity, {"description": description}, source="nate", schedule_edits={},
                   page_edit=receipt).item


_ON_MAIN_STATES = frozenset((ItemState.DELIVERED,))


def reached_main(item: ListItem) -> bool:
    """Tell if the work of an item is on main: it is Delivered, or it was Delivered before it closed."""
    if item.state in _ON_MAIN_STATES:
        return True
    return item.state is ItemState.CLOSED and any(
        isinstance(change.what, FieldChange) and change.what.fields.get("state") in _ON_MAIN_STATES
        for change in item.log)




def after_numbers(item: ListItem | ListSummary) -> tuple[int, ...]:
    """Give the numbers of the items that this item follows."""
    return tuple(dependency.number for dependency in item.blocked_by if dependency.condition == AFTER_CONDITION)


def before_done(item: ListItem | ListSummary) -> bool:
    """Tell if an item before ends its wait: it is Delivered or Closed."""
    return followers.before_done(item)


def _done_before(keeper: staff.StaffId, number: int) -> bool:
    """Tell if the item before is done. A missing item is not done."""
    if _new_model(keeper):
        return followers.link_done(number, wait_befores(keeper, {number}))
    try:
        return before_done(list_records.load(keeper, f"L{number}"))
    except (OSError, ListError):
        return False


def follow_start(item: ListItem, moment: datetime, model: list_settings.Model) -> ListItem:
    """Start the item when its links finish. The new model uses the later of the start time and the delay."""
    item = with_marks(item, followers.wait_marks(item.marks, waits=False))
    start = moment
    if (item.start_delay_hours and item.parked_until is NoTimestamp.UNSET
            and item.schedule is NoSchedule.UNSET):
        start = moment + timedelta(hours=item.start_delay_hours)
    if model is list_settings.Model.NEW and isinstance(item.not_before, datetime):
        start = max(start, item.not_before)
        item = replace(item, not_before=NoTimestamp.UNSET, start_delay_hours=0)
    if start <= moment:
        return _with_working_eta(replace(item, state=ItemState.WORKING))
    run = ScheduledRun(start, item.next_step.strip() or item.title)
    return replace(item, state=ItemState.SCHEDULED, schedule=run)


def _start_task(item: ListItem, moment: datetime) -> ListItem:
    return follow_start(item, moment, list_settings.Model.NEW)


def follow_scheduled(item: ListItem) -> ScheduledRun | None:
    """Give the run that the After clock set, while the item is still Scheduled by it.

    The clock moved the state when the last state change came from the List or from a link edit.
    """
    if item.state is not ItemState.SCHEDULED or not isinstance(item.schedule, ScheduledRun):
        return None
    moved = next((change for change in reversed(item.log)
                  if isinstance(change.what, FieldChange) and "state" in change.what.fields), None)
    if moved is None or not isinstance(moved.what, FieldChange):
        return None
    return item.schedule if moved.source == FOLLOW_SOURCE or "blocked_by" in moved.what.fields else None


@dataclass(frozen=True)
class _FollowerStart:
    """A direct change identifies the item before. A repair supplies the time of the model change."""

    trigger: int | datetime

    def due(self, item: ListItem, befores: Mapping[int, ListItem]) -> bool:
        end = followers.wait_end(item, befores)
        return isinstance(end, datetime) and (isinstance(self.trigger, int) or end > self.trigger)

    def __call__(self, changed: ListItem) -> ListEvent:
        fields: LogFields = {"state": changed.state}
        if changed.state is ItemState.SCHEDULED:
            fields["schedule"] = changed.schedule
        return FieldChange("Updated", fields)


class _UnreadableHeader(Enum):
    UNKNOWN_PLAN = "unknown Plan"


@dataclass(frozen=True)
class _PlanMembership:
    stamp: record_store.FileStamp
    plan: int | list_records.NoPlan | _UnreadableHeader


_membership_lock = threading.Lock()
_memberships: dict[Path, dict[Path, _PlanMembership]] = {}


def _wait_header(path: Path, keys: frozenset[str]) -> dict[str, list[str]]:
    # The general header reader treats nested lists in blocked_by as wiki links.
    with path.open(encoding="utf-8", newline="\n") as stream:
        header = issues.read_numbered_header(stream)
    if not header.closing:
        raise ValueError("missing frontmatter")
    encoded = issues.encoded_numbered_header_values(header, keys)
    return {key: [issues.decode_numbered_field(value) for value in values] for key, values in encoded.items()}


def _membership(stamp: record_store.FileStamp, fields: Mapping[str, list[str]]) -> _PlanMembership:
    if "part_of" not in fields:
        return _PlanMembership(stamp, list_records.NoPlan.ABSENT)
    plan, = fields["part_of"]
    return _PlanMembership(stamp, int(plan))


def _plan_members(directory: Path, plans: set[int]) -> dict[int, int]:
    with _membership_lock:
        known = _memberships.get(directory, {})
        rows: dict[Path, _PlanMembership] = {}
        members: dict[int, int] = {}
        for path in directory.iterdir():
            if not path.match("L*.md"):
                continue
            stamp = record_store.file_stamp(path)
            row = known.get(path)
            if row is None or row.stamp != stamp:
                row = _membership(stamp, _wait_header(path, frozenset({"part_of"})))
            if isinstance(row.plan, _UnreadableHeader):
                raise ValueError(f"Cannot read the Plan of {path.stem}")
            rows[path] = row
            if isinstance(row.plan, int) and row.plan in plans:
                members[int(path.stem[1:])] = row.plan
        _memberships[directory] = rows
        return members


def wait_befores(keeper: staff.StaffId, numbers: set[int]) -> dict[int, ListItem]:
    rows = {row.number: row for row in _readable_sequence_members(keeper, numbers)}
    plans = {number for number, row in rows.items() if item_type(row) is ItemType.PLAN}
    if not plans:
        return rows
    try:
        members = _plan_members(folder(keeper), plans)
    except (OSError, ValueError):
        return {number: row for number, row in rows.items() if number not in plans}
    for member in members.keys() - rows.keys():
        try:
            rows[member] = list_records.load(keeper, f"L{member}")
        except (OSError, ValueError):
            _ = rows.pop(members[member], None)
    return rows


def _save_queue_order(keeper: staff.StaffId, before: ListItem, changed: ListItem, *, top: bool = False) -> None:
    """Repair the order after the item write. The item determines queue membership."""
    owners = {row.owner for row in (before, changed) if row.state is ItemState.QUEUED}
    for owner in owners:
        if isinstance(owner, UnassignedOwner):
            continue
        try:
            with queue_order.locked(owner):
                current = list_records.load(keeper, changed.id)
                if current.owner == owner and current.state is ItemState.QUEUED:
                    _place_in_queue(owner, changed.id, top=top,
                                    repeat=before.state is not ItemState.WORKING and before.owner == changed.owner)
                else:
                    order = queue_order.read(owner)
                    if changed.id in order:
                        queue_order.write(owner, tuple(key for key in order if key != changed.id))
        except (OSError, ValueError) as error:
            print(f"the_list: {changed.id} saved. Queue order update failed. {' '.join(str(error).splitlines())}",
                  file=sys.stderr)


def _after_item_write(keeper: staff.StaffId, before: ListItem, changed: ListItem, *, follower: bool = False) -> None:
    if (before.state is ItemState.WORKING and changed.state is ItemState.QUEUED
            and (follower or before.blocked_by != changed.blocked_by) and _new_model(keeper)):
        added = any(link not in before.blocked_by for link in changed.blocked_by)
        _save_queue_order(keeper, before, changed, top=added)
    elif ((before.owner != changed.owner
           or ItemType.TASK in (item_type(before), item_type(changed))
           and (before.blocked_by != changed.blocked_by
                or before.state is ItemState.QUEUED and changed.state is not ItemState.QUEUED
                or before.state is ItemState.CLOSED or item_type(before) != item_type(changed)))
          and _new_model(keeper)):
        _save_queue_order(keeper, before, changed)
    for entry in changed.log[len(before.log):]:
        if isinstance(entry.what, PageFeedback) and entry.what.action == "follower-start":
            deliver_start_notice(keeper, changed.id, entry.what)


def _start_followers(keeper: staff.StaffId, done: ListItem) -> None:
    new = _new_model(keeper)
    for row in _folder_rows(keeper):
        if done.number in (row.dependencies if new else row.befores):
            _start_follower(keeper, row.number, done.number, new=new)


def _start_follower(keeper: staff.StaffId, number: int, trigger: int | datetime, *, new: bool) -> None:
    """Check the links again under the write lock for both direct starts and repairs."""
    def ready(item: ListItem) -> bool:
        return (followers.has_wait_mark(item) and len(after_numbers(item)) == len(item.blocked_by)
                and trigger in after_numbers(item)
                and all(_done_before(keeper, link.number) for link in item.blocked_by))

    def start(item: ListItem, moment: datetime) -> ListItem:
        return follow_start(item, moment, list_settings.Model.OLD) if not new and ready(item) else item

    identity = f"L{number}"
    try:
        follower = list_records.load(keeper, identity)
        change = _FollowerStart(trigger)
        if isinstance(trigger, datetime):
            numbers = {link.number for link in follower.blocked_by}
            if not change.due(follower, wait_befores(keeper, numbers)):
                return
        elif new:
            for notice in followers.pending_notices(follower):
                deliver_start_notice(keeper, identity, notice)
        if new or ready(follower):
            _ = _change(keeper, identity, start, change, FOLLOW_SOURCE)
    except (OSError, ListError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        details = " ".join(str(error).splitlines())
        print(f"the_list: Cannot process follower {identity}. {details}", file=sys.stderr)


def _start_words(keeper: staff.StaffId, item: ListItem, links: tuple[list_records.ItemDependency, ...]) -> str:
    """Save the titles and start time before another edit can change them."""
    def before_text(number: int) -> str:
        try:
            return f"item {number} ({list_records.load(keeper, f'L{number}').title})"
        except (OSError, ListError):
            return f"item {number}"

    kept = {link.number for link in item.blocked_by}
    done: list[str] = []
    removed: list[str] = []
    for number in sorted(link.number for link in links):
        if _done_before(keeper, number):
            done.append(before_text(number))
        elif number not in kept:
            removed.append(before_text(number))
    sentences: list[str] = []
    if done:
        sentences.append(f"The items before it are done: {', '.join(done)}.")
    if len(removed) == 1:
        sentences.append(f"The link to {removed[0]} was removed.")
    elif removed:
        sentences.append(f"The links to {', '.join(removed)} were removed.")
    run = follow_scheduled(item)
    when = ("The item is Working now." if run is None
            else f"The item starts at {shown_time(run.start, labeled=True)}.")
    if item.state is ItemState.QUEUED:
        when = "The item is Queued."
        if isinstance(item.not_before, datetime) and item.not_before > now():
            when += f" It can start at {shown_time(item.not_before, labeled=True)}."
    return f"Item {item.number} can start: {item.title}\n" + " ".join([*sentences, when])


class AssignmentDelivery(Enum):
    ACCEPTED = "accepted"


@dataclass(frozen=True)
class PendingAssignment:
    stopped: bool
    not_arrived: str


@dataclass(frozen=True)
class AssignmentFailure:
    reason: str


def deliver_start_notice(keeper: staff.StaffId, identity: str, notice: PageFeedback) -> None:
    """Use the same key if the process stops before it saves the receipt."""
    held = _held_start_notices.get()
    if held is not None:
        held.append((keeper, identity, notice))
        return

    def send(item: ListItem, saved: PageFeedback) -> PageFeedback:
        if saved.action != "follower-start":
            raise ListError(f"{item.id} has a different notice for this start")
        recipient = saved.recipient_id(keeper)
        members = staff.snapshot()
        owner = members.rows_by_id.get(recipient)
        try:
            if owner:
                result = _send_assignment_notice(owner, saved.words, once_key=saved.request)
            else:
                from scripts.review_links import former_owner
                result = (AssignmentDelivery.ACCEPTED if former_owner.former_owner_received(saved.request, recipient)
                          else AssignmentFailure("the owner has no staff row"))
        except (ListError, OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
            result = AssignmentFailure(" ".join(str(error).splitlines()))
        if isinstance(result, AssignmentFailure) and not saved.failed_recipients:
            print(f"the_list: {identity} started. The notice to its owner {recipient} failed. {result.reason}", file=sys.stderr)
        handle = cast(Callable[[staff.StaffId, ListItem, PageFeedback, staff.StaffId,
                                PendingAssignment | AssignmentFailure | AssignmentDelivery, staff.StaffSnapshot], PageFeedback],
                      import_module("scripts.review_links.list_page").start_notice_result)
        return handle(keeper, item, saved, recipient, result, members)

    try:
        deliver_feedback(keeper, identity, notice.request, send)
    except (ListError, OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        details = " ".join(str(error).splitlines())
        print(f"the_list: {identity} started. The notice to its owner {notice.recipient} failed. {details}", file=sys.stderr)


@dataclass(frozen=True)
class NewItemSource:
    """Item 1021: the answered question on another item whose answer names this item as its new item."""

    number: int
    question: str
    answerer: staff.StaffId | list_exchange.RecordedAnswerer
    answered: datetime | list_exchange.TimeNotRecorded


def new_item_sources(keeper: staff.StaffId, item: ListItem) -> Iterator[tuple[int, NewItemSource]]:
    """Give each new item that an answer on this item names, with the question that it answers."""
    return _new_item_sources(keeper, item.number, item.questions, item.filed_exchanges)


def _new_item_sources(keeper: staff.StaffId, source_number: int, questions: tuple[question_record.Question, ...],
                      exchanges: tuple[list_exchange.FiledExchange, ...]) -> Iterator[tuple[int, NewItemSource]]:
    for question in questions:
        answer = question.answer
        if answer is not None:
            for number in new_item_answer.numbers(answer.text):
                yield number, NewItemSource(source_number, question.words, question.recipient_id(keeper),
                                            datetime.fromisoformat(answer.answered_at))
    for exchange in exchanges:
        answer = exchange.answer
        if isinstance(answer, list_exchange.ExchangeAnswer):
            for number in new_item_answer.numbers(answer.text):
                answerer = exchange.answerer
                yield number, NewItemSource(source_number, exchange.question,
                                            answerer if isinstance(answerer, list_exchange.RecordedAnswerer)
                                            else staff.StaffId(answerer), answer.time)


def require_new_item(number: int, keeper: staff.StaffId | None = None) -> None:
    """Item 1021: refuse an answer that names a List item that does not exist.

    A machine without the List folder cannot check; the List then shows a wrong number as not found.
    """
    if keeper is None:
        keeper = record_store.list_keeper_row(conf.read_or_repository("console"), staff.snapshot(), ListError).id
    if not folder(keeper).is_dir():
        return
    try:
        _ = list_records.load(keeper, f"L{number}")
    except (OSError, ListError) as error:
        raise new_item_answer.NewItemRefused(f"No List item L{number}.") from error


@dataclass(frozen=True)
class _FolderRow:
    stamp: record_store.FileStamp
    number: int
    befores: tuple[int, ...]
    related: tuple[int, ...]
    sources: tuple[tuple[int, NewItemSource], ...]
    tags: tuple[str, ...]
    dependencies: tuple[int, ...]
    changes: tuple[str, ...]
    reviews: tuple[str, ...]
    part_of: int | list_records.NoPlan
    state: ItemState


@dataclass(frozen=True)
class _FolderIndex:
    """All rows of one List folder. The settings apply to each row."""

    settings: stamped_rows.RowsHead
    rows: Mapping[Path, _FolderRow]


# Increase the first number when the fields of a saved row or their meaning change. The second number stays 14.
# A new index version keeps these rows, so the first item after a restart does not wait for the new index.
_LINK_ROWS_VERSION = 4, 14
# These settings match no others, so such an index is not saved.
_MIXED_SETTINGS: stamped_rows.RowsHead = {}
_after_index_lock = threading.Lock()
_after_indexes: dict[Path, _FolderIndex] = {}


def _link_settings(zone: ZoneInfo | None, allowance: record_store.FileStamp) -> stamped_rows.RowsHead:
    return {"version": list(_LINK_ROWS_VERSION),
            "zone": zone.key if zone is not None else None, "allowance_stamp": list(allowance)}


def _link_rows_file() -> Path:
    return record_store.state_root() / "counts" / "list-links.json"


def _stored_link_row(row: _FolderRow) -> stamped_rows.StampedRow:
    return stamped_rows.StampedRow(row.stamp, [row.number, row.befores, row.related, _stored_sources(row.sources),
                                               row.tags, row.dependencies, row.changes, row.reviews,
                                               row.part_of if isinstance(row.part_of, int) else None, row.state.value])


def _saved_link_rows(folder: Path, settings: stamped_rows.RowsHead) -> dict[Path, _FolderRow]:
    """Give the rows that the last server saved. The caller compares the stamp of each row with its file."""
    rows: dict[Path, _FolderRow] = {}
    for name, saved in stamped_rows.read_folder(_link_rows_file(), settings, folder).items():
        try:
            number, befores, related, sources, tags, dependencies, changes, reviews, plan, state = cast(
                tuple[object, object, object, list[_StoredSource], object, object, object, object, object, object], saved.value)
            if type(number) is not int or not (plan is None or type(plan) is int):
                raise ListError("invalid item or Plan number")
            rows[folder / name] = _FolderRow(
                saved.stamp, number, read_related_items(befores), read_related_items(related),
                _saved_sources(sources), tuple(tag.text for tag in read_tags(tags)), read_related_items(dependencies),
                read_review_keys(changes), read_review_keys(reviews),
                list_records.NoPlan.ABSENT if plan is None else plan, ItemState(state))
        except (TypeError, ValueError):
            continue
    return rows


def save_link_rows() -> None:
    """Save the link rows for the next start of the server.

    This waits for no reader. An index goes into the dict only when it is complete.
    """
    zone = kept_zone()
    if zone is None or isinstance(record_store.list_view().backup, Path):
        return
    settings = _link_settings(zone, _projection_allowance_stamp())
    root = record_store.state_root()
    stamped_rows.save(_link_rows_file(), settings, {
        folder: {path.name: _stored_link_row(row) for path, row in index.rows.items()}
        for folder, index in _after_indexes.copy().items()
        # The folders of a backup have a different root.
        if folder.parent.parent == root and index.settings == settings})


def _saved_folder_row(path: Path, stamp: record_store.FileStamp, allowance: record_store.FileStamp,
                      zone: str) -> _FolderRow | None:
    """Read only the links, change keys and Plan facts of a current index entry. The complete row costs several times as much."""
    try:
        data = cast(_SavedListProjection, json.loads(zlib.decompress(_projection_path(path.parent, path.stem).read_bytes())))
        if (data["version"] not in range(_UNAFFECTED_PROJECTION_VERSION, _LIST_PROJECTION_VERSION + 1)
                or data["zone"] != zone or tuple(data["stamp"]) != stamp
                or tuple(data["allowance_stamp"]) not in (record_store.MISSING_STAMP, allowance)):
            return None
        fields = data["fields"]
        links = read_dependencies(cast(object, json.loads(fields["blocked_by"])))
        plan = data["work"]["part_of"]
        # The entry names the old investigations and the held changes. See _studio_display_fields.
        record_keys = new_records.decode(data["studio_fields"].get("record_details", ""))
        return _FolderRow(stamp, int(fields["number"]),
                          tuple(link.number for link in links if link.condition == AFTER_CONDITION),
                          read_related_items(cast(object, json.loads(fields["related_to"]))), _saved_sources(data["sources"]),
                          tuple(tag.text for tag in read_tags(cast(object, json.loads(fields["tags"])))),
                          tuple(link.number for link in links),
                          tuple(key for key in record_keys if not key.startswith("investigation/")),
                          read_review_keys(cast(object, json.loads(fields["reviews"]))),
                          list_records.NoPlan.ABSENT if plan is None else plan,
                          ItemState(fields["state"]))
    except (OSError, ValueError, KeyError, TypeError, RecursionError, zlib.error):
        return None


def _folder_rows(keeper: staff.StaffId) -> Iterable[_FolderRow]:
    return _folder_index(keeper).rows.values()


def _folder_index(keeper: staff.StaffId) -> _FolderIndex:
    """Index the links of each item. A call reads again only the rows that changed. An unreadable file has no row."""
    store = item_store(keeper)
    folder = store.folder()
    physical = record_store.folder_identity(folder)
    zone = kept_zone()
    allowance = _projection_allowance_stamp()
    limit = _projection_cache_limit()
    settings = _link_settings(zone, allowance)
    with _after_index_lock:
        index = _after_indexes.get(folder)
        if index is None:
            index = _FolderIndex(settings, _saved_link_rows(folder, settings))
        known = index.rows
        rows: dict[Path, _FolderRow] = {}
        for path in folder.glob(f"{store.prefix}*.md"):
            stamp = record_store.file_stamp(path)
            row = known.get(path)
            if row is None or row.stamp != stamp:
                row = _saved_folder_row(physical / path.name, stamp, allowance, zone.key) if zone is not None else None
            if row is None:
                try:
                    projected, pending = (_read_list_projection(store, physical / path.name, allowance, zone.key, limit, None)
                                          if zone is not None else (UnindexedListRevision.MISSING, True))
                    if isinstance(projected, ListProjection) and not pending:
                        row = _FolderRow(stamp, projected.number, projected.befores, projected.related,
                                         projected.sources, projected.tags,
                                         tuple(link.number for link in projected.summary.blocked_by),
                                         list_records.held_change_keys(projected.studio.display), projected.summary.reviews,
                                         projected.summary.part_of, projected.summary.state)
                    else:
                        item = _load(store, path.stem, zone, retain=False)
                        row = _FolderRow(stamp, item.number, after_numbers(item), item.related_to,
                                         tuple(new_item_sources(keeper, item)), tuple(tag.text for tag in item.tags),
                                         tuple(link.number for link in item.blocked_by),
                                         list_records.held_change_keys(item), item.reviews, item.part_of, item.state)
                except (OSError, ListError, UnicodeError):
                    continue
            rows[path] = row
        index = _after_indexes[folder] = _FolderIndex(settings if index.settings == settings else _MIXED_SETTINGS, rows)
    return index


def folder_tags(keeper: staff.StaffId) -> frozenset[str]:
    """Give each tag in one List folder."""
    return frozenset(tag for row in _folder_rows(keeper) for tag in row.tags)


def known_tags() -> frozenset[str]:
    """Give each tag in all the List folders."""
    return frozenset(_display_list_folders(lambda keeper: list(folder_tags(keeper))))


def after_links(keeper: staff.StaffId) -> dict[int, tuple[int, ...]]:
    """Give the After numbers of each item that has any."""
    return {row.number: row.befores for row in _folder_rows(keeper) if row.befores}


def folder_links(keeper: staff.StaffId) -> tuple[dict[int, tuple[int, ...]], dict[int, NewItemSource]]:
    """Give the After numbers of each item and the answer that names each new item, from one folder read."""
    rows = tuple(_folder_rows(keeper))
    return ({row.number: row.befores for row in rows if row.befores},
            {number: source for row in sorted(rows, key=lambda row: row.number, reverse=True)
             for number, source in row.sources})


def folder_sequence_links(keeper: staff.StaffId) -> tuple[SequenceLinkIndex, dict[int, NewItemSource]]:
    """Read the links for the Sequence and the sources of new items."""
    rows = tuple(_folder_rows(keeper))
    return _folder_sequence_links(rows)


def _folder_sequence_links(rows: tuple[ListProjection | _FolderRow, ...]) -> tuple[SequenceLinkIndex, dict[int, NewItemSource]]:
    links = SequenceLinkIndex(
        SequenceLink(row.number, target, order)
        for row in rows for order, targets in ((LinkOrder.AFTER, row.befores), (LinkOrder.RELATED, row.related))
        for target in targets)
    return links, {number: source for row in sorted(rows, key=lambda row: row.number, reverse=True)
                   for number, source in row.sources}


@dataclass(frozen=True)
class ListProjectionLinks:
    """Give the references and Sequence from the same projected rows."""

    references: Mapping[int, ListItem | ListSummary]
    sequence: SequenceLinkIndex
    sources: Mapping[int, NewItemSource]
    tags: frozenset[str]
    plans: plan_state.PlanIndex

    @cached_property
    def done_plans(self) -> frozenset[int]:
        return followers.done_plans(self.references)


def projection_links(rows: tuple[ListProjection, ...]) -> ListProjectionLinks:
    sequence, sources = _folder_sequence_links(rows)
    return ListProjectionLinks({row.number: row.summary for row in rows}, sequence, sources,
                               frozenset(tag for row in rows for tag in row.tags),
                               plan_state.PlanIndex(row.summary for row in rows))


class _FolderReferences(Mapping[int, ListItem | ListSummary]):
    """Read an item of the folder only when a link shows it, and read it one time.

    A change in the folder makes new references, so a kept item agrees with its index.
    """

    def __init__(self, keeper: staff.StaffId, numbers: Iterable[int]) -> None:
        self._store: record_store.NumberedRecords = item_store(keeper)
        self._numbers: dict[int, None] = dict.fromkeys(numbers)
        self._cache_limit: int = _projection_cache_limit()
        self._found: dict[int, ListItem | ListSummary] = {}

    @override
    def __getitem__(self, number: int) -> ListItem | ListSummary:
        if (found := self._found.get(number)) is None:
            found = self._found[number] = self._read(number)
        return found

    def _read(self, number: int) -> ListItem | ListSummary:
        if number not in self._numbers:
            raise KeyError(number)
        path = record_store.folder_identity(self._store.folder()) / f"{self._store.prefix}{number}.md"
        zone = kept_zone()
        try:
            if zone is not None:
                row, _ = _read_list_projection(self._store, path, _projection_allowance_stamp(), zone.key,
                                               self._cache_limit, None)
                if isinstance(row, ListProjection):
                    return row.summary
            return _load(self._store, path.stem, zone, retain=False)
        except (OSError, ListError, RecursionError, UnicodeError) as error:
            raise KeyError(number) from error

    @override
    def __iter__(self) -> Iterator[int]:
        return iter(self._numbers)

    @override
    def __len__(self) -> int:
        return len(self._numbers)


def display_list_references(numbers: Collection[int], *, aliases: dict[Path, list[staff.StaffId]]
                            ) -> list[tuple[staff.StaffId, ListItem | ListSummary]]:
    """Find the named items in all the List folders. An unchanged item needs no record read."""
    def read(keeper: staff.StaffId) -> list[tuple[staff.StaffId, ListItem | ListSummary]]:
        references = _FolderReferences(keeper, numbers)
        return [(keeper, item) for number in numbers if (item := references.get(number)) is not None]

    return _display_list_folders(read, aliases=aliases)


def folder_projection_links(keeper: staff.StaffId) -> tuple[ListProjectionLinks, ListLinkVersion | None]:
    """Read the links of one List folder, and the version that they agree with. The items are read when a link shows them."""
    folder = list_folder_identity(keeper)
    version = list_link_version(folder)
    # The Studio page orders the links by file name, so the two Sequence versions agree.
    rows = tuple(sorted(_folder_rows(keeper), key=lambda row: f"{row.number}."))
    sequence, sources = _folder_sequence_links(rows)
    links = ListProjectionLinks(_FolderReferences(keeper, (row.number for row in rows)), sequence, sources,
                                frozenset(tag for row in rows for tag in row.tags), plan_state.PlanIndex(rows))
    return links, version if rows and version == list_link_version(folder) else None


def list_folder_projections(keeper: staff.StaffId) -> ListProjectionScan:
    """Read the projections for one List folder."""
    return _projected_list_folder(keeper, _projection_cache_limit())


def sequence_steps(befores: Mapping[int, Sequence[int]], number: int) -> tuple[tuple[int, ...], ...]:
    """Give the steps of the sequence through one item, from each item's After numbers.

    A step holds the items that run in parallel. An item sits in the latest step it can,
    so the items just before one item share its step before.
    """
    index = SequenceLinkIndex(SequenceLink(item, before, LinkOrder.AFTER)
                              for item, numbers in befores.items() for before in numbers)
    return index.after_steps(number)


class LinkOrder(StrEnum):
    RELATED = "related"
    AFTER = "after"


@dataclass(frozen=True, order=True)
class SequenceLink:
    """A link stored on one List item."""

    item: int
    target: int
    order: LinkOrder

    @staticmethod
    def of(item: ListItem) -> Iterator[SequenceLink]:
        for order, targets in ((LinkOrder.AFTER, after_numbers(item)), (LinkOrder.RELATED, item.related_to)):
            yield from (SequenceLink(item.number, target, order) for target in targets)

    def involves(self, number: int) -> bool:
        return number == self.item or number == self.target

    def fields(self) -> tuple[int, int, LinkOrder]:
        return self.item, self.target, self.order

    @staticmethod
    def read(value: object) -> SequenceLink:
        fields = cast(list[object], value) if isinstance(value, list) else []
        if (len(fields) != 3 or type(fields[0]) is not int or type(fields[1]) is not int
                or not isinstance(fields[2], str) or fields[2] not in tuple(LinkOrder)):
            raise ListError("Use the Sequence shown on this page.")
        return SequenceLink(fields[0], fields[1], LinkOrder(fields[2]))


def _step_height(member: int, path: frozenset[int], followers: Mapping[int, Sequence[int]],
                 heights: dict[int, int]) -> int:
    if member not in heights:
        later = [after for after in followers.get(member, ()) if after not in path]
        heights[member] = 1 + max((_step_height(after, path | {member}, followers, heights) for after in later), default=-1)
    return heights[member]


class SequenceLinkIndex:
    """Index direct links and share each After group among its members."""

    def __init__(self, links: Iterable[SequenceLink]) -> None:
        self._by_member: dict[int, set[SequenceLink]] = {}
        self._after_groups: dict[int, tuple[SequenceLink, ...]] = {}
        self._steps: dict[int, tuple[tuple[int, ...], ...]] = {}
        for link in links:
            self._by_member.setdefault(link.item, set()).add(link)
            self._by_member.setdefault(link.target, set()).add(link)

    def _after_group(self, number: int) -> tuple[SequenceLink, ...]:
        if number in self._after_groups:
            return self._after_groups[number]
        members, links, pending = {number}, set[SequenceLink](), [number]
        while pending:
            for link in self._by_member.get(pending.pop(), ()):
                if link.order is not LinkOrder.AFTER:
                    continue
                links.add(link)
                for member in (link.item, link.target):
                    if member not in members:
                        members.add(member)
                        pending.append(member)
        group = tuple(sorted(links))
        self._after_groups.update(dict.fromkeys(members, group))
        return group

    def group(self, number: int) -> tuple[SequenceLink, ...]:
        """Follow the full After chain and include the Related links on this item."""
        after = self._after_group(number)
        related = tuple(link for link in self._by_member.get(number, ())
                        if link.order is LinkOrder.RELATED and link.item == number)
        return tuple(sorted((*after, *related))) if related else after

    def members(self, number: int) -> set[int]:
        return {number, *(member for link in self.group(number) for member in (link.item, link.target))}

    def after_steps(self, number: int) -> tuple[tuple[int, ...], ...]:
        group = self._after_group(number)
        if not group:
            return ()
        followers: dict[int, list[int]] = {}
        for link in group:
            followers.setdefault(link.target, []).append(link.item)
        members = {member for link in group for member in (link.item, link.target)}
        heights: dict[int, int] = {}
        top = max(_step_height(member, frozenset(), followers, heights) for member in sorted(members))
        return tuple(tuple(sorted(member for member in members if heights[member] == level))
                     for level in range(top, -1, -1))

    def steps(self, number: int) -> tuple[tuple[int, ...], ...]:
        if number in self._steps:
            return self._steps[number]
        group = self.group(number)
        steps = _sequence_layout(group, number, self.after_steps)
        self._steps[number] = steps
        return steps

    def touching(self, members: Iterable[int]) -> set[SequenceLink]:
        return {link for member in members for link in self._by_member.get(member, ())}

    def with_links(self, links: Iterable[SequenceLink]) -> SequenceLinkIndex:
        return SequenceLinkIndex(self.touching(self._by_member).union(links))


def _sequence_layout(group: Sequence[SequenceLink], number: int,
                     after_steps: Callable[[int], tuple[tuple[int, ...], ...]]) -> tuple[tuple[int, ...], ...]:
    if not group:
        return ((number,),)
    members = {member for link in group for member in (link.item, link.target)}
    befores: dict[int, list[int]] = {}
    related: dict[int, set[int]] = {}
    followed: set[int] = set()
    for link in group:
        if link.order is LinkOrder.AFTER:
            befores.setdefault(link.item, []).append(link.target)
            followed.add(link.target)
        else:
            related.setdefault(link.item, set()).add(link.target)
            related.setdefault(link.target, set()).add(link.item)
    levels: dict[int, int] = {}
    # Put an item with no followers in its first available step.
    for member in sorted(followed):
        if member not in levels:
            for level, step in enumerate(after_steps(member)):
                levels.update(dict.fromkeys(step, level))
    for member, prior in befores.items():
        if member not in followed:
            levels[member] = 1 + max(levels.get(before, 0) for before in prior)
    # A Related item with no After links takes its neighbour's step.
    pending = sorted(levels)
    if not pending:
        pending = [min(members)]
        levels[pending[0]] = 0
    for member in pending:
        for neighbour in sorted(related.get(member, ())):
            if neighbour not in levels:
                levels[neighbour] = levels[member]
                pending.append(neighbour)
    columns: dict[int, list[int]] = {}
    for member in sorted(members):
        columns.setdefault(levels[member], []).append(member)
    return tuple(tuple(columns[level]) for level in sorted(columns))


def _shown_link(words: str) -> tuple[int, list[object]]:
    data = cast(object, json.loads(words))
    fields = cast(list[object], data) if isinstance(data, list) else []
    number = fields[0] if fields else None
    if type(number) is not int:
        raise ListError("Use a linked item shown on this page.")
    return number, fields[1:]


def _queue_after_link(keeper: staff.StaffId, before: ListItem, changed: ListItem) -> ListItem:
    """Return active work to its queue for a new open After link."""
    if (before.state is ItemState.WORKING and changed.state is ItemState.WORKING and not is_question_type(changed)
            and any(link.condition == AFTER_CONDITION and link not in before.blocked_by
                    and not _done_before(keeper, link.number) for link in changed.blocked_by)):
        return replace(changed, state=ItemState.QUEUED, work_group="")
    return changed


def _wait_after(keeper: staff.StaffId, item: ListItem, number: int) -> ListItem:
    """Add an After link and return active work to its queue when the target is open."""
    blocked = (*item.blocked_by, ItemDependency(number, AFTER_CONDITION))
    try:
        _check_links(item.number, {"blocked_by": blocked}, require_related=lambda _: None,
                     read_dependency=lambda link: list_records.load(keeper, f"L{link}"))
    except ListError as error:
        if str(error) != _LINK_CYCLE:
            raise
        raise ListError(f"Item {number} already comes after this item. An After link cannot make a circle.") from error
    if _new_model(keeper):
        changed = replace(item, blocked_by=blocked)
        if item_type(item) is ItemType.TASK:
            return _settle_task(keeper, item, changed, requested={})
        return _queue_after_link(keeper, item, changed)
    waits = item.state in MARKABLE_STATES and not _done_before(keeper, number)
    marks = followers.wait_marks(item.marks, waits=True) if waits else item.marks
    return replace(item, blocked_by=blocked, marks=marks)


def wait_for_words(words: str, next_step: str = "", marks: frozenset[ItemMark] = NO_ITEM_MARKS) -> ItemChanges:
    """Record work without an item once in the next step and mark the item Blocked."""
    if not words or f"\n{words}\n" in f"\n{next_step}\n":
        return {}
    return {"next_step": f"{next_step}\n{words}" if next_step else words, "marks": marks | {ItemMark.BLOCKED}}


def wait_after(keeper: staff.StaffId, identity: str, befores: tuple[int, ...], words: str, *, source: str,
               hold: str = "", unstarted_only: bool = False) -> ListItem:
    """Let an item wait for other items, or for work with no item, which the words name. A repeat changes nothing.

    The links replace `hold`: the next step, and the Blocked mark, that held the item before this write.
    A different next step can name a different wait, so it stays with the mark.
    The mark stays when the item also waits for a different condition.
    With `unstarted_only`, an item that started does not change.
    """
    def edit(item: ListItem) -> ListItem:
        if before_done(item) or unstarted_only and item.state not in UNSTARTED_STATES:
            return item
        if hold and item.next_step == hold:
            other = len(item.blocked_by) > len(after_numbers(item))
            item = replace(item, next_step="", marks=item.marks if other else item.marks - {ItemMark.BLOCKED})
        for number in befores:
            if number in after_numbers(item):
                continue
            linked = _wait_after(keeper, item, number)
            # The old model exempts Queued items from the automatic mark.
            item = replace(linked, marks=item.marks) if item.state is ItemState.QUEUED else linked
        return replace(item, **wait_for_words(words, item.next_step, item.marks))

    change, event = _link_edit(edit)

    def wait_event(changed: ListItem) -> ListEvent:
        result = event(changed)
        if (isinstance(result, FieldChange) and "next_step" in result.fields
                and followers.has_wait_mark(changed) and _new_model(keeper)):
            result.fields["marks"] = changed.marks
        return result

    return _change(keeper, identity, change, wait_event, source, unread=False).item


def _remaining_links(item: ListItem, number: int) -> tuple[ItemDependency, ...]:
    return tuple(link for link in item.blocked_by if (link.number, link.condition) != (number, AFTER_CONDITION))


def _without_after(keeper: staff.StaffId, item: ListItem, number: int) -> tuple[ListItem, bool]:
    """Remove the link and report whether it was the last cause of the Blocked mark."""
    blocked = _remaining_links(item, number)
    held = followers.has_wait_mark(item) and not _done_before(keeper, number)
    befores = tuple(link.number for link in blocked if link.condition == AFTER_CONDITION)
    released = held and len(befores) == len(blocked) and all(_done_before(keeper, link) for link in befores)
    return followers.clear_last_delay(item, replace(item, blocked_by=blocked)), released


def _drop_after(keeper: staff.StaffId, item: ListItem, number: int) -> ListItem:
    """Remove one After link. The new model settles the wait when it saves the edit."""
    if _new_model(keeper):
        # The locked write handles all removed links together.
        return replace(item, blocked_by=_remaining_links(item, number))
    changed, released = _without_after(keeper, item, number)
    return follow_start(changed, now(), list_settings.Model.OLD) if released else changed


def _link_edit(edit: Callable[[ListItem], ListItem]) -> tuple[Callable[[ListItem, datetime], ListItem],
                                                               Callable[[ListItem], ListEvent]]:
    """Give a link edit and its log entry, which names the links and any state change."""
    seen: list[ListItem] = []

    def change(item: ListItem, _: datetime) -> ListItem:
        seen.append(item)
        return edit(item)

    def event(changed: ListItem) -> ListEvent:
        fields: LogFields = {"related_to": changed.related_to}
        if seen and changed.blocked_by != seen[-1].blocked_by:
            fields["blocked_by"] = changed.blocked_by
        if seen and changed.next_step != seen[-1].next_step:
            fields["next_step"] = changed.next_step
        if seen and changed.state is not seen[-1].state:
            fields["state"] = changed.state
        if seen and changed.schedule != seen[-1].schedule:
            fields["schedule"] = changed.schedule
        if seen and changed.start_delay_hours != seen[-1].start_delay_hours:
            fields["start_delay_hours"] = changed.start_delay_hours
        return FieldChange("Updated", fields)

    return change, event


def save_link_order(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """Make a shown linked item Related or After. An After item waits until the item before it is done."""
    number, rest = _shown_link(request.words)
    shown_order = rest[0] if len(rest) == 1 else None
    if not isinstance(shown_order, str) or shown_order not in tuple(LinkOrder):
        raise ListError("Use a linked item shown on this page.")
    order = LinkOrder(shown_order)

    def edit(item: ListItem) -> ListItem:
        befores = after_numbers(item)
        if number not in befores and number not in item.related_to:
            raise ActionChanged("The linked items changed. Open the item again.")
        if order is LinkOrder.AFTER and number not in befores:
            related = tuple(link for link in item.related_to if link != number)
            return replace(_wait_after(keeper, item, number), related_to=related)
        if order is LinkOrder.RELATED and number in befores:
            return replace(_drop_after(keeper, item, number), related_to=(*item.related_to, number))
        return item

    change, event = _link_edit(edit)
    return _change(keeper, identity, change, event, PAGE_SOURCE, page_action=request).item


def save_start_delay(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """List 1126: set how many hours after the items before it are complete the item starts; 0 is at once.

    The words are the shown delay and the new delay. A clock that runs moves its start by the change.
    """
    values = cast(object, json.loads(request.words))
    hours = cast(list[object], values) if isinstance(values, list) else []
    if len(hours) != 2 or any(type(value) is not int or value < 0 for value in hours):
        raise ListError("Use the wait shown on this page.")
    shown, wait = (cast(int, value) for value in hours)

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if not after_numbers(item):
            raise ActionChanged("Link an item with Order After first.")
        if item.start_delay_hours != shown:
            raise ActionChanged("The wait changed. Open the item again.")
        changed = replace(item, start_delay_hours=wait)
        if (run := follow_scheduled(item)) is not None:
            try:
                start = max(run.start + timedelta(hours=wait - shown), moment)
            except OverflowError:
                raise ListError("That wait is too long.") from None
            changed = replace(changed, schedule=replace(run, start=start))
        else:
            try:
                _ = moment + timedelta(hours=wait)
            except OverflowError:
                raise ListError("That wait is too long.") from None
        return changed

    def event(changed: ListItem) -> ListEvent:
        fields: LogFields = {"start_delay_hours": changed.start_delay_hours}
        if follow_scheduled(changed) is not None:
            fields["schedule"] = changed.schedule
        return FieldChange("Updated", fields)

    return _change(keeper, identity, edit, event, PAGE_SOURCE, page_action=request).item


def save_related_item_action(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """Remove a link at the shown revision or restore it from its removal receipt.

    The words name the item, the shown Related items and, for an After link, "after".
    """
    def edit(item: ListItem) -> ListItem:
        removal = request if request.action == "unlink-item" else _page_requests(item).get(request.words)
        if not isinstance(removal, PageRequest) or removal.action != "unlink-item":
            raise ListError("The Unlink request is unavailable.")
        number, rest = _shown_link(removal.words)
        if len(rest) not in (1, 2) or rest[1:] not in ([], [LinkOrder.AFTER.value]):
            raise ListError("Use a linked item shown on this page.")
        before = read_related_items(rest[0])
        unlink = request.action == "unlink-item"
        if len(rest) == 2:
            if item.related_to != before or (number in after_numbers(item)) != unlink:
                raise ActionChanged("The linked items changed. Open the item again.")
            return _drop_after(keeper, item, number) if unlink else _wait_after(keeper, item, number)
        if number not in before:
            raise ListError("Use a linked item shown on this page.")
        after = tuple(link for link in before if link != number)
        expected, related = (before, after) if unlink else (after, before)
        if item.related_to != expected:
            raise ActionChanged("The linked items changed. Open the item again.")
        return replace(item, related_to=related)

    change, event = _link_edit(edit)
    return _change(keeper, identity, change, event, PAGE_SOURCE, page_action=request).item


def save_link_item(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """Link another item as Related or After.

    The words name the item number and the order.
    """
    number, rest = _shown_link(request.words)
    shown_order = rest[0] if len(rest) == 1 else None
    if not isinstance(shown_order, str) or shown_order not in tuple(LinkOrder):
        raise ListError("Choose Related or After.")
    order = LinkOrder(shown_order)
    try:
        _ = list_records.load(keeper, f"L{number}")
    except (ListError, OSError):
        raise ListError(f"Item {number} does not exist.") from None

    def edit(item: ListItem) -> ListItem:
        if number == item.number:
            raise ListError("An item cannot link to itself.")
        if number in item.related_to or number in after_numbers(item):
            raise ListError(f"Item {number} is already linked.")
        if order is LinkOrder.AFTER:
            return _wait_after(keeper, item, number)
        return replace(item, related_to=(*item.related_to, number))

    change, event = _link_edit(edit)
    return _change(keeper, identity, change, event, PAGE_SOURCE, page_action=request).item


def _save_sequence_links(store: _LockedListStore, item: ListItem, request: PageRequest) -> ListItem:
    change, event = _link_edit(lambda _: item)
    return _change_locked(store.records().owner, item.id, change, event, PAGE_SOURCE, unread=True, page_action=request,
                          assigned_to=AllItems.INCLUDED, question_move=QuestionMove.OTHER, action_words="",
                          follow=None, review_keys=(), locked_store=store).item


def _readable_sequence_members(keeper: staff.StaffId, numbers: Iterable[int]) -> Iterator[ListItem]:
    for number in numbers:
        try:
            yield list_records.load(keeper, f"L{number}")
        except (ListError, OSError, UnicodeError):
            continue


def save_sequence_add(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """Add an item after a shown step or in parallel with it."""
    number, rest = _shown_link(request.words)
    if len(rest) != 2 or not isinstance(rest[0], str) or rest[0] not in tuple(LinkOrder):
        raise ListError("Use the Sequence shown on this page.")
    order, column = LinkOrder(rest[0]), read_related_items(rest[1])
    with _LockedListStore.hold(keeper) as store:
        item = list_records.load(keeper, identity)
        try:
            added = list_records.load(keeper, f"L{number}")
        except (ListError, OSError, UnicodeError):
            raise ListError(f"Item {number} does not exist.") from None
        if previous_page_request(added, request) is not NoPageRequest.ABSENT:
            return item
        anchor = None
        if order is LinkOrder.RELATED:
            readable = tuple(_readable_sequence_members(keeper, sorted(column, key=lambda member: member != item.number)))
            if any(previous_page_request(member, request) is not NoPageRequest.ABSENT for member in readable):
                return item
            anchor = next(iter(readable), None)
        links, _ = folder_sequence_links(keeper)
        steps = links.steps(item.number)
        if column not in steps:
            raise ActionChanged("The Sequence changed. Open the item again.")
        if any(number in step for step in steps):
            raise ListError(f"Item {number} is already in the Sequence.")
        if order is LinkOrder.AFTER:
            changed = added
            for before in column:
                changed = _wait_after(keeper, changed, before)
        else:
            if anchor is None:
                raise ListError("This step has no readable item to link to.")
            if number in anchor.related_to:
                raise ListError(f"Item {number} is already linked.")
            link = SequenceLink(anchor.number, number, LinkOrder.RELATED)
            proposed = SequenceLinkIndex((*links.group(anchor.number), link)).steps(anchor.number)
            step = steps.index(column)
            if step >= len(proposed) or not {number, *column}.issubset(proposed[step]):
                raise ListError(f"Item {number} cannot run in parallel with all items in step {step + 1}.")
            changed = replace(anchor, related_to=(*anchor.related_to, number))
        changed = _save_sequence_links(store, changed, request)
        result = list_records.load(keeper, identity) if changed.number == item.number else item
    if order is LinkOrder.AFTER:
        _after_item_write(keeper, added, changed)
    return result


def sequence_links_after_unlink(keeper: staff.StaffId, group: tuple[SequenceLink, ...],
                                source: int, number: int) -> set[SequenceLink]:
    """Drop the shown links to the member and reconnect the remaining members."""
    kept = {link for link in group if not link.involves(number)}
    remaining = {member for link in group for member in (link.item, link.target)} - {number}
    if len(remaining) < 2:
        return kept
    anchor = next(_readable_sequence_members(keeper, sorted(remaining, key=lambda member: (member != source, member))), None)
    if anchor is None:
        return kept
    index = SequenceLinkIndex(kept)
    kept.update(SequenceLink(anchor.number, member, LinkOrder.RELATED)
                for member in remaining - index.members(anchor.number))
    return kept


class SequenceRestoreFailed(OSError):
    """The List could not restore every record after an unlink failed."""


def shown_sequence_unlink(identity: str, words: str) -> tuple[int, tuple[SequenceLink, ...]]:
    number, rest = _shown_link(words)
    if len(rest) != 1 or not isinstance(rest[0], list):
        raise ListError("Use the Sequence shown on this page.")
    group = tuple(sorted(set(SequenceLink.read(value) for value in cast(list[object], rest[0]))))
    before = SequenceLinkIndex(group)
    source = int(identity.removeprefix("L"))
    if not group or group != before.group(source) or not any(link.involves(number) for link in group):
        raise ListError("Use the Sequence shown on this page.")
    return number, group


def save_sequence_unlink(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """Remove the shown member and keep a receipt on each record that changes."""
    number, group = shown_sequence_unlink(identity, request.words)
    before = SequenceLinkIndex(group)
    source = int(identity.removeprefix("L"))
    with _LockedListStore.hold(keeper) as store:
        current, _ = folder_sequence_links(keeper)
        kept = sequence_links_after_unlink(keeper, group, source, number)
        changed_links = kept.symmetric_difference(group)
        owners = {link.item for link in changed_links}
        items = {owner: list_records.load(keeper, f"L{owner}") for owner in sorted(owners)}
        saved = {owner for owner, item in items.items()
                 if previous_page_request(item, request) is not NoPageRequest.ABSENT}
        if saved:
            # Check saved changes, then restore the previous view for the stale request check.
            saved_links = {link for link in changed_links if link.item in saved}
            actual = current.touching(before.members(source))
            if actual & saved_links != kept & saved_links:
                raise ActionChanged("The Sequence changed. Open the item again.")
            current = SequenceLinkIndex((actual - saved_links) | (set(group) & saved_links))
        if current.group(source) != group:
            raise ActionChanged("The Sequence changed. Open the item again.")
        new_links = kept.difference(group)
        edits: list[ListItem] = []
        for owner, item in items.items():
            if owner in saved:
                continue
            dropped = tuple(link for link in group if link.item == owner and link not in kept)
            changed = item
            related = {link.target for link in dropped if link.order is LinkOrder.RELATED}
            changed = replace(changed, related_to=tuple(target for target in item.related_to if target not in related))
            for link in dropped:
                if link.order is LinkOrder.AFTER:
                    changed = _drop_after(keeper, changed, link.target)
            added = tuple(sorted(link.target for link in new_links
                                 if link.item == owner and link.target not in changed.related_to))
            changed = replace(changed, related_to=(*changed.related_to, *added))
            _require_question_move(item, QuestionMove.OTHER, changed.state)
            validate_item(changed)
            edits.append(changed)
        records = store.records()
        with ExitStack() as backups:
            copies: dict[Path, Path] = {}
            for item in edits:
                path = records.path(item.id)
                copies[path] = backups.enter_context(prepared_replacement(
                    path, path.read_bytes(), mode=stat.S_IMODE(path.stat().st_mode)))
            attempted: list[Path] = []
            try:
                for index, changed in enumerate(edits):
                    attempted.append(records.path(changed.id))
                    edits[index] = _save_sequence_links(store, changed, request)
            except BaseException as error:
                failed: list[str] = []
                for path in reversed(attempted):
                    try:
                        try:
                            _ = copies[path].replace(path)
                        finally:
                            record_store.count_item_write()
                        _publish_list_projection(records, path)
                    except OSError:
                        failed.append(path.stem)
                try:
                    sync_folder(records.folder())
                except OSError:
                    failed = [path.stem for path in attempted]
                if failed:
                    raise SequenceRestoreFailed(f"The unlink failed. The List could not restore {', '.join(failed)}.") from error
                raise
        result = list_records.load(keeper, identity)
    for changed in edits:
        _after_item_write(keeper, items[changed.number], changed)
    return result


_LAUNCHER = "~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py"


def start_eta_command(keeper: staff.StaffId, identity: str) -> str:
    """Give the ETA command that an owner can run from a staff session."""
    return f'{_LAUNCHER} start {identity} --keeper {shlex.quote(keeper)} --eta "<Mon D HH:MM ZONE>"'


def summary_title_request(identity: str, item_type: list_records.ItemType | list_records.NoItemType, *,
                          source: str = "") -> str:
    """Ask the agent that writes the title of a new item to replace its cut title (List 604).

    The List producer must give its name as the `source` of an update.
    """
    if item_type in (list_records.ItemType.BUG, list_records.ItemType.ENHANCEMENT):
        form = ('Start with "Fix:" and a verb in the imperative, and state the result you want. '
                + "Give the number now and the number you want when there is one. Never write a fact sentence. "
                + 'Example: "Fix: reduce the memory of the console page server from 647 MB to under 50 MB".')
    else:
        form = "Use plain words that state the work to do."
    return ("Write a short, clear summary title for this item now. " + form + "\n"
            + f'`{_LAUNCHER} update --id {identity}{f" --source {shlex.quote(source)}" if source else ""} --title "<title>"`')


_PRODUCER_UPDATE_FIELDS = ("title", "done_when", "unit", "latest_status", "next_step", "eta", "state", "next_check",
                           "owner", "producer", "related_to", "blocked_by", "evidence", "add_evidence",
                           "needs_me_sentence",
                           "item_type", "description")
_PRODUCER_SCHEDULE_FIELDS = ("start", "do", "repeat", "scope")
_PRODUCER_MARK_OPTIONS = ("mark", "clear_mark")
_PRODUCER_UPDATE_OPTIONS = tuple("--" + field.replace("_", "-") for field in (
    *_PRODUCER_UPDATE_FIELDS, *_PRODUCER_MARK_OPTIONS))
PRODUCER_SCHEDULE_UPDATE_OPTIONS = (*_PRODUCER_UPDATE_OPTIONS, *("--" + field for field in _PRODUCER_SCHEDULE_FIELDS))


def _producer_options(keeper: staff.StaffId, *, scheduled: bool = False) -> tuple[str, ...]:
    options = PRODUCER_SCHEDULE_UPDATE_OPTIONS if scheduled else _PRODUCER_UPDATE_OPTIONS
    return (*options, "--not-before") if _new_model(keeper) else options


def _check_producer_update_fields(keeper: staff.StaffId, fields: Iterable[str]) -> None:
    allowed = _producer_options(keeper, scheduled=True)
    requested = {"--" + field.replace("_", "-") for field in fields}
    refused = sorted(requested.difference(allowed))
    if refused:
        raise ListError(f"producers can update only {', '.join(_producer_options(keeper))}. "
                        + f"Refused options: {', '.join(refused)}")


def producer_scope(keeper: staff.StaffId, caller: staff.StaffId) -> staff.StaffId | AllItems:
    return AllItems.INCLUDED if caller == keeper else caller


def producer_update_allowed(producer: staff.StaffId, scope: staff.StaffId | AllItems) -> bool:
    return scope is AllItems.INCLUDED or scope == producer


def uses_owner_update(member: staff.StaffRow) -> bool:
    return base_kind(member.kind) in ("showrunner", "unit")


def _owner_title_refusal(item: ListItem) -> str:
    """Say why the owner cannot set the title. An empty string means that the owner can set it."""
    added = item.log[0].what if item.log else None
    filed_title = added.fields.get("title", "") if isinstance(added, FieldChange) and added.action == "Added" else ""
    if not filed_title or not nate_filed_with_new_item(item):
        return f"The List has no record that nate filed {item.id} with New item. Only its producer can change the title."
    if any(isinstance(entry.what, FieldChange) and entry.what.fields.get("title", filed_title) != filed_title
           for entry in item.log):
        return f"The title of {item.id} is changed already. Only its producer can change it now."
    return ""


def _check_owner_update_fields(keeper: staff.StaffId, item: ListItem, fields: Iterable[str]) -> None:
    allowed = ["latest_status", "next_step", "eta"]
    if _new_model(keeper):
        allowed.append("not_before")
    title_refusal = _owner_title_refusal(item)
    if not title_refusal:
        allowed.insert(0, "title")
    refused = set(fields).difference(allowed)
    reasons: list[str] = []
    if refused.difference({"title"}):
        options = ["--" + field.replace("_", "-") for field in allowed]
        names = sorted("--" + field.replace("_", "-") for field in refused)
        reasons.append(f"An owner can use only {', '.join(options[:-1])} and {options[-1]}. "
                       + f"The List refuses {', '.join(names)}.")
    if "title" in refused:
        reasons.append(title_refusal)
    if reasons:
        raise ListError(" ".join(reasons))


def _append_evidence(evidence: str, line: str) -> str:
    separator = "\n" if evidence and not evidence.endswith("\n") else ""
    return evidence + separator + line


_LOG_TEXT_FIELDS = frozenset(("next_step", "latest_status", "done_when", "closing_words"))
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _sentences(text: str) -> list[str]:
    return [sentence for line in text.splitlines() for sentence in _SENTENCE_END.split(line.strip()) if sentence]


def _new_sentences(text: str, previous: object) -> str:
    """Keep the sentences that the previous text lacks; keep the whole text when none are new."""
    if not text or not isinstance(previous, str) or not previous:
        return text
    old = set(_sentences(previous))
    new = [sentence for sentence in _sentences(text) if sentence not in old]
    return "\n".join(new) if new else text


def log_field_changes(item: ListItem, *, include_tags: bool = False) -> Generator[dict[str, object]]:
    """Replay the saved fields and yield the fields to show for each log entry."""
    previous: dict[str, object] = {}
    for entry in item.log:
        event = entry.what
        shown: dict[str, object] = {}
        if isinstance(event, FieldChange):
            fields = {key: value for key, value in event.fields.items() if key in list_records.DISPLAY_LOG_FIELDS}
            if event.action == "Added":
                previous = dict(_CREATION_DEFAULTS)
                _ = previous.pop("requested_by")
            if event.action == "Closed":
                previous["state"] = ItemState.CLOSED
            shown = fields
            if event.action == "Updated":
                shown = {field: value for field, value in fields.items()
                         if field not in previous or previous[field] != value}
                for field in _LOG_TEXT_FIELDS.intersection(shown):
                    if isinstance(text := shown[field], str):
                        shown[field] = _new_sentences(text, previous.get(field))
                evidence, old_evidence = shown.get("evidence"), previous.get("evidence")
                if isinstance(evidence, str):
                    old_lines: set[str] = set(old_evidence.splitlines()) if isinstance(old_evidence, str) else set()
                    new_lines = [line for line in evidence.splitlines() if line not in old_lines]
                    if new_lines:
                        shown["evidence"] = "\n".join(new_lines) or "\n"
                    elif evidence or not old_evidence:
                        del shown["evidence"]
            previous.update(fields)
        elif isinstance(event, Reopened) or event == "Reopened":
            previous.update(state=ItemState.NEW, closing_words="", parked_until=NoTimestamp.UNSET)
        elif isinstance(event, Unparked):
            previous["parked_until"] = NoTimestamp.UNSET
            if isinstance(event, UnparkedForDelivery):
                previous["state"] = ItemState.DELIVERED
        elif include_tags and isinstance(event, TagsChanged):
            shown = {"tags": event.tags}
        yield shown


def _with_item_changes(item: ListItem, changes: ItemChanges) -> ListItem:
    retired_eta = NoRetiredEta.ABSENT if "eta" in changes else item.retired_eta
    return replace(item, **changes, retired_eta=retired_eta)


def _update(keeper: staff.StaffId, identity: str, changes: ItemChanges, *, source: str,
            schedule_edits: ScheduleChanges, add_evidence: str = "",
            assignment_notices: AssignmentNotices = lambda item: (),
            assigned_to: staff.StaffRow | AllItems | ListOwnerUpdateCaller = AllItems.INCLUDED,
            schedule_scope: ScheduleScope = ScheduleScope.UNSPECIFIED,
            say_schedule: bool = False, page_edit: PageRequest | NoPageRequest = NoPageRequest.ABSENT,
            delivery: DeliveryRule = DeliveryRule.FREE, state_rules: StateRules = StateRules.FREE,
            read_runs: tuple[RunDelivery, ...] = (), proof_words: str = "", proof_time: list_records.Timestamp = NoTimestamp.UNSET,
            mark_edit: MarkEdit = NO_MARK_EDIT, members: staff.StaffSnapshot | None = None,
            remove_not_before: bool = False) -> ListEdit:
    scope: staff.StaffId | AllItems | ListOwnerUpdateCaller = AllItems.INCLUDED
    if isinstance(assigned_to, ListOwnerUpdateCaller):
        source = assigned_to.member.name
        scope = assigned_to
    elif assigned_to is not AllItems.INCLUDED:
        _check_producer_update_fields(keeper, changes)
        if base_kind(assigned_to.kind) != "producer":
            raise ListError("the assigned producer has no producer staff row")
        if assigned_to.awaits_legacy_removal:
            raise ListError(f"{assigned_to.name}: retired producer. Choose an active producer.")
        source = assigned_to.name
        scope = assigned_to.id
    changes = _resolve_unit_change(changes, members)

    def read_reference(number: int) -> ListItem:
        return list_records.load(keeper, f"L{number}")

    def require_related(number: int) -> None:
        _ = read_reference(number)

    # A type is a label, not work: a Closed item takes a new type and stays Closed (the List producer, 12-01).
    type_only = (not remove_not_before and set(changes) == {"item_type"} and mark_edit == NO_MARK_EDIT
                 and not schedule_edits and not add_evidence and isinstance(page_edit, NoPageRequest))
    sets_work_type = isinstance(kind := changes.get("item_type"), ItemType) and kind is not ItemType.QUESTION
    if isinstance(page_edit, PageRequest) and page_edit.action == "unpause":
        studio_unpause, unpause_words = True, page_edit.form_words
    else:
        studio_unpause, unpause_words = False, ""

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if isinstance(scope, ListOwnerUpdateCaller):
            _check_owner_update_fields(keeper, item, changes)
        if remove_not_before:
            changes["not_before"] = moment
        if mark_edit.set_marks and changes.get("state", item.state) not in MARKABLE_STATES:
            raise ListError("Only a New, Queued or Working item can have a mark.")
        if not type_only:
            _open(item)
        if isinstance(page_edit, PageRequest):
            if page_edit.action == "edit-description":
                if not picture_links.same_words(item_description(item), page_edit.form_words):
                    raise ActionChanged("The description changed. Check the current description before saving.")
            elif page_edit.action == "edit-title" and not picture_links.same_words(item.title, page_edit.form_words):
                raise ActionChanged("The title changed. Check the current title before saving.")
        elif "description" in changes and any(
                isinstance(entry.what, PageRequest) and entry.what.action == "edit-description" for entry in item.log):
            raise ListError("Nate saved this description in Studio. Only Nate can change it there.")
        if "title" in changes and changes["title"] != item.title:
            require_title_limit(changes["title"], page=isinstance(page_edit, PageRequest))
        state = changes.get("state", item.state)
        if state is ItemState.CLOSED and not type_only:
            raise ListError("use close to record closing words and a time")
        kind = item_type(item)
        scripted = delivery in (DeliveryRule.SCRIPTED, DeliveryRule.CONVERTED)
        new_rules = (scripted or "state" in changes or "item_type" in changes or "owner" in changes) and _new_model(keeper)
        timed = new_rules and scripted and kind in (ItemType.TASK, ItemType.SCHEDULED)
        if timed and item.run_deliveries != read_runs:
            raise ActionChanged("The scheduled run changed. Check the current run before delivery.")
        if new_rules and not scripted and changes.get("state") is ItemState.DELIVERED and (
                kind in list_workflows.STUDY_TYPES or kind in (ItemType.TASK, ItemType.SCHEDULED)
                or changes.get("item_type") in (*list_workflows.STUDY_TYPES, ItemType.TASK, ItemType.SCHEDULED)):
            raise ListError(DELIVER_COMMAND)
        if timed and item.state in (ItemState.SCHEDULED, ItemState.DELIVERED) and _same_delivery(item, changes, proof_words):
            return item
        if timed and item.state is ItemState.SCHEDULED:
            raise ListError("Wait for the scheduled run before delivery.")
        if delivery is DeliveryRule.SCRIPTED and item.state is ItemState.DELIVERED:
            raise ListError(FIXED_DELIVERY)
        if delivery is DeliveryRule.CONVERTED and (item.state is not ItemState.DELIVERED
                                                   or delivered_status_lines(item)):
            raise ListError(FIXED_DELIVERY)
        report = list_records.ask_report(item)
        if delivery is DeliveryRule.FIXED and state is ItemState.DELIVERED and not isinstance(report, ListReport):
            if item.state is not ItemState.DELIVERED:
                raise ListError(DELIVER_COMMAND)
            if (changes.get("latest_status", item.latest_status) != item.latest_status
                    or changes.get("next_step", item.next_step) != item.next_step):
                raise ListError(FIXED_DELIVERY)
        changed = _with_item_changes(item, changes)
        if proof_words.strip() and isinstance(proof_time, datetime):
            base = f"{item.id}/delivery/{len(item.log)}"
            used = {proof.id for proof in item.proofs}
            proof_id = base
            suffix = 0
            while proof_id in used:
                suffix += 1
                proof_id = f"{base}/{suffix}"
            proof = list_records.ListProof(proof_id, proof_time, source, proof_words, "")
            changed = list_records.with_proof(changed, proof)
        if new_rules:
            target = item_type(changed)
            if target in (ItemType.TASK, ItemType.SCHEDULED):
                if isinstance(changed.owner, UnassignedOwner):
                    raise ListError("Give the Task or Scheduled item an owner.")
                if state is ItemState.NEW and "state" in changes:
                    raise ListError(_TASK_START)
                if target is ItemType.SCHEDULED and kind is not target and state is not ItemState.SCHEDULED:
                    raise ListError("Give the Scheduled item a start time and instructions.")
            if scripted and kind in list_workflows.STUDY_TYPES:
                if not item_links.report_link(proof_words):
                    raise ListError("Give the report URL or file path in --proof.")
            if timed and state is ItemState.DELIVERED and isinstance(item.schedule, ScheduledSeries):
                if isinstance(item.schedule.next_run(), SeriesRun):
                    changed = replace(changed, state=ItemState.SCHEDULED, eta=EtaStatus.NOT_ASKED)
        if sets_work_type:
            _require_filed_close_before_conversion(keeper, item, question_source)
        if schedule_edits:
            if state is not ItemState.SCHEDULED:
                raise ListError("use --state Scheduled with schedule fields")
            schedule = _schedule_edit(item.schedule, schedule_edits, schedule_scope, moment,
                                      repeat_zone=RepeatInSelectedRunZone.KEEP)
            changed = replace(changed, schedule=schedule)
        elif ("state" in changes and state is not ItemState.SCHEDULED
              and (schedule_scope is not ScheduleScope.UNSPECIFIED
                   or (item.state is ItemState.SCHEDULED and not item.run_deliveries))):
            schedule = _remove_schedule(item.schedule, schedule_scope)
            changed = (replace(changed, state=ItemState.SCHEDULED, schedule=schedule)
                       if isinstance(schedule, ScheduledSeries) else replace(changed, schedule=schedule))
        elif schedule_scope is not ScheduleScope.UNSPECIFIED:
            raise ListError("--scope needs a schedule change or removal")
        elif "schedule" in changes:
            _require_schedule_selection(item.schedule, schedule_scope)
        if changed.state is ItemState.SCHEDULED:
            changed = replace(changed, parked_until=NoTimestamp.UNSET)
        if isinstance(report, ListReport) and changed.state != item.state:
            if item.state is ItemState.DELIVERED:
                raise ListError("Use Works or Not fixed on the List to check a Delivered report.")
            if changed.state is ItemState.DELIVERED and item.state is not ItemState.WORKING:
                raise ListError(REPORT_DELIVERED_FROM_WORKING)
            if changed.state == ItemState.DELIVERED:
                if "next_step" not in changes:
                    raise ListError("Set --next-step to one line on how to try the repair.")
                changed = replace(changed, parked_until=NoTimestamp.UNSET)
        if add_evidence:
            changed = replace(changed, evidence=_append_evidence(changed.evidence, add_evidence))
        changed = mark_edit.apply(changed, changed.state, changes)
        if _cleared_needs_me(item, changed):
            changed = with_marks(changed, changed.marks)
        reset_eta = "eta" not in changes and _left_paused(item, changed)
        if reset_eta:
            changed = _with_item_changes(changed, {"eta": EtaStatus.NO_ETA_YET})
        if state_rules is StateRules.MODEL:
            _require_model_state(item.state, changed, changes)
        if "state" in changes or "item_type" in changes or "blocked_by" in changes or "schedule" in changes or schedule_edits:
            changed = _settle_task(keeper, item, changed, requested=changes)
            if "blocked_by" in changes and "state" not in changes and _new_model(keeper):
                changed = _queue_after_link(keeper, item, changed)
        validate_item(changed)
        _check_links(changed.number, changes, require_related=require_related, read_dependency=read_reference)
        if schedule_fields(changed.schedule) != schedule_fields(item.schedule):
            if schedule_edits or "schedule" in changes:
                _check_series_limit(changed.schedule)
            if say_schedule:
                _say_schedule(changed.schedule)
        return changed

    def event(changed: ListItem) -> FieldChange:
        field_changes = changes.copy()
        _ = field_changes.pop("tags", ())
        fields: LogFields = {**field_changes}
        if (fields.get("item_type") is ItemType.TASK and "next_step" in fields
                and followers.has_wait_mark(changed) and _new_model(keeper)):
            fields["marks"] = changed.marks
        if "state" in fields:
            fields["state"] = changed.state
            if "eta" in fields and changed.state is ItemState.SCHEDULED:
                fields["eta"] = changed.eta
        if add_evidence:
            fields["evidence"] = changed.evidence
        if isinstance(scope, ListOwnerUpdateCaller):
            return OwnerUpdateChange("Updated", fields)
        return FieldChange("Updated", fields)
    def unpause_notice(before: ListItem, after: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        if "eta" in changes or not _left_paused(before, after) or isinstance(after.owner, UnassignedOwner):
            return ()
        request = page_edit.request if isinstance(page_edit, PageRequest) else secrets.token_hex(16)
        names = members if members is not None else staff.snapshot()
        owner = names.page_name(after.owner, unavailable=after.owner)
        producer = shlex.quote(names.page_name(after.producer, unavailable=after.producer))
        words = (f"{after.id} left Paused. Ask {owner} for the new ETA. "
                 + f'`{_LAUNCHER} update --keeper {shlex.quote(keeper)} --id {after.id} '
                 + f'--eta "<Mon D HH:MM ZONE>" --source {producer}`')
        origin = PageNoticeOrigin.STUDIO if studio_unpause else PageNoticeOrigin.CLI
        notice = PageFeedback(request, new_item_dialog.append_feedback(words, unpause_words), action="unpause",
                              recipient=after.producer, origin=origin, form_words=unpause_words,
                              carries_action_words=bool(unpause_words))
        return (ItemChange(moment, notice, source),)

    def notices(before: ListItem, after: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        entries = unpause_notice(before, after, moment)
        if before.producer == after.producer:
            return entries
        return (*entries, *(ItemChange(moment, notice, PAGE_SOURCE) for notice in assignment_notices(after)))

    with (_lock_question_for_conversion(keeper, identity) if sets_work_type
          else nullcontext(ConversionSourceLock.NOT_REQUIRED)) as question_source:
        return _record_decision(_change(keeper, identity, edit, event, source, assigned_to=scope, page_action=page_edit,
                                        follow=notices, action_words=unpause_words,
                                        sets_sentence="needs_me_sentence" in changes))


def unpause_item(keeper: staff.StaffId, identity: str, request: str, words: str = "") -> ListItem:
    page = PageRequest(request, "unpause", "Unpause", form_words=words)
    return _update(keeper, identity, {}, source=PAGE_SOURCE, schedule_edits={}, page_edit=page,
                   mark_edit=MarkEdit(clear_marks=frozenset({ItemMark.PAUSED})), state_rules=StateRules.MODEL).item


def _send_unpause_notice(keeper: staff.StaffId, edit: ListEdit) -> None:
    if not isinstance(edit, SavedEdit):
        return
    for entry in edit.item.log[len(edit.before.log):]:
        notice = entry.what
        if isinstance(notice, PageFeedback) and notice.action == "unpause":
            deliver = cast(Callable[[staff.StaffId, str, str], None],
                           import_module("scripts.review_links.list_page").deliver_studio_notice)
            deliver(keeper, edit.item.id, notice.request)


@admitted
def move_open_producer(keeper: staff.StaffId, identity: str, previous: staff.StaffId,
                       producer: staff.StaffId, *, source: str) -> ListItem:
    """Move an open item only while it belongs to the previous producer."""
    def edit(item: ListItem, _: datetime) -> ListItem:
        if item.state == ItemState.CLOSED or item.producer != previous:
            return item
        return replace(item, producer=producer)

    return _change(keeper, identity, edit, FieldChange("Updated", {"producer": producer}), source).item


@admitted
def complete_filing_producer(keeper: staff.StaffId, identity: str, producer: staff.StaffId, *, source: str) -> ListItem:
    """Give an item the producer that was not known at its save, also when the item is Closed.

    A producer from a later change stays. The item keeps its state and its unread mark.
    """
    def edit(item: ListItem, _: datetime) -> ListItem:
        assigned = any(isinstance(entry.what, FieldChange) and entry.what.action == "Updated"
                       and "producer" in entry.what.fields for entry in item.log)
        if assigned or item.producer != keeper:
            return item
        return replace(item, producer=producer)

    return _change(keeper, identity, edit, FieldChange("Updated", {"producer": producer}), source, keep_unread=True).item


def _reset_owner_design(store: record_store.NumberedRecords, identity: str, fields: dict[str, str],
                        body: str, changes: LogFields) -> None:
    if "design" not in fields:
        return
    item = read_item(store, identity, fields, body)
    changed = list_design.owner_changed(item)
    if changed.design != item.design and isinstance(changed.design, list_records.DesignNeeded):
        fields["design"] = json.dumps(list_records.design_fields(changed.design), ensure_ascii=False)
        changes["design"] = changed.design


def move_owner(keeper: staff.StaffId, identity: str, previous: staff.StaffId,
               owner: staff.StaffId, *, source: str) -> bool:
    """Reset a started design when the item moves to another owner."""
    store = item_store(keeper)
    with _item_question_lock(store, identity), store.locked():
        fields, body = store.read(identity)
        if fields["owner"] != previous or owner == previous:
            return False
        if "agent_questions" in fields:
            _check_found_claims(keeper, read_item(store, identity, fields, body))
        before = (read_item(store, identity, fields, body)
                  if fields["state"] == ItemState.QUEUED and _new_model(keeper) else None)
        changes: LogFields = {"owner": owner}
        _reset_owner_design(store, identity, fields, body, changes)
        fields["owner"] = owner
        event = ItemChange(now(), FieldChange("Updated", changes), source)
        _write_projected_list_item(store, identity, fields, body.removesuffix("\n") + "\n" + _stored_log_line(event))
    if before is not None:
        _save_queue_order(keeper, before, replace(before, owner=owner))
    return True


@contextmanager
def require_no_open_producer_items(keeper: staff.StaffId, producer: staff.StaffId) -> Generator[None]:
    """Hold the List lock after confirming the producer has no open items."""
    store = item_store(keeper)
    with store.locked():
        for path in store.folder().iterdir():
            if path.suffix == ".md" and store.valid_id(path.stem):
                item = list_records.load(keeper, path.stem)
                if item.state != ItemState.CLOSED and item.producer == producer:
                    raise ListError("new open items belong to the producer. Run agents retire again.")
        yield


def _stored_proposal_key(selection: ReviewByShownId | ReviewByKey, members: staff.StaffSnapshot) -> str:
    """Find a numbered proposal even when Review omits its card."""
    from scripts.production import proposal_issue
    from scripts.review_links import review_items

    by_key = isinstance(selection, ReviewByKey)
    if by_key:
        if not selection.value.startswith("proposal/"):
            return ""
    elif not proposal_issue.NUMBER.fullmatch(selection.value):
        return ""
    stores = record_store.staff_store_folders(record_store.RecordKind.PROPOSAL, members=members)
    found = ""
    for path in record_store.stored_paths((Path.home() / "rust/hanadocs/issues", *stores)):
        key = review_items.proposal_record_key(path)
        if by_key and key != selection.value:
            continue
        fields = record_store.read_header(path, keys=frozenset({"proposal_id"}))
        number = fields.get("proposal_id", [])
        if len(number) != 1 or not proposal_issue.NUMBER.fullmatch(number[0]):
            continue
        if by_key:
            return key
        if number[0] == selection.value:
            if found:
                raise ListError(f"ambiguous review id: {selection.value}; {found}, {key}")
            found = key
    return found


def link(keeper: staff.StaffId, identity: str, reviews: Sequence[str], *, source: str,
         keep_unread: bool = False, review_links: LockedReviewLinks | _ReviewLookup = _ReviewLookup.SCAN) -> ListItem:
    """Assign the review keys to this item."""
    chosen = tuple(dict.fromkeys(reviews))
    validate_review_keys(chosen)
    def edit(item: ListItem, _: datetime) -> ListItem:
        return replace(item, reviews=tuple(dict.fromkeys((*item.reviews, *chosen))))
    with nullcontext() if isinstance(review_links, LockedReviewLinks) else record_store.list_destination_lock():
        if keep_unread or isinstance(review_links, LockedReviewLinks):
            _require_available_reviews(keeper, identity, chosen, review_links)
        return _change(keeper, identity, edit, ReviewLinksChanged("Linked reviews", chosen), source,
                       review_keys=chosen, review_links=review_links, keep_unread=keep_unread).item


def _transfer_changes(keeper: staff.StaffId, identity: str, reviews: Sequence[str]) -> None:
    """Move each change that another item holds, with its full record. A repeat finishes an interrupted transfer."""
    keys = tuple(key for key in dict.fromkeys(reviews) if _moved_change_key(key))
    if not keys:
        return
    from scripts.production import change_review, change_routing, item_changes

    @item_changes.session
    def transfer() -> None:
        target = list_records.load(keeper, identity)
        if target.state is ItemState.CLOSED:
            _require_available_reviews(keeper, identity, tuple(key for key in keys if key not in target.reviews))
        items = item_changes.index().items
        for key in keys:
            if any(key in row.item.record_details for name, row in items.items() if name != identity):
                owner, _, row_id = key.partition("/")
                item_changes.transfer(Path(f"{change_keys.CHANGE_LIST_PREFIX}{owner}.md"),
                                      key if item_changes.native(key) else row_id, identity)

    root = change_routing.review_root()
    root.mkdir(parents=True, exist_ok=True)
    # move-item takes the locks in this order.
    with (change_review.review_delivery_lock(root), change_review.image_reference_lock(),
          record_store.list_destination_lock()):
        transfer()


def _require_available_reviews(keeper: staff.StaffId, identity: str, keys: tuple[str, ...],
                               review_links: LockedReviewLinks | _ReviewLookup = _ReviewLookup.SCAN) -> None:
    rows = review_links.holders(keys) if isinstance(review_links, LockedReviewLinks) else _scan_change_links(keys)
    for row in rows:
        for key in keys:
            if key in row.item.reviews and not _same_list_item(row.keeper, row.item.id, keeper, identity):
                raise ListError(f"{identity}: another List item already holds {key}")


def link_published_change(destination: list_destination.ListDestination, key: str) -> None:
    """Attach a published change to the work item and keep its state."""
    keys = (key,)
    validate_review_keys(keys)

    def edit(item: ListItem, _: datetime) -> ListItem:
        return replace(item, reviews=tuple(dict.fromkeys((*item.reviews, *keys))))

    with record_store.list_destination_lock():
        identity = f"L{destination.number}"
        _require_available_reviews(destination.keeper, identity, keys)
        _ = _change(destination.keeper, identity, edit, ReviewLinksChanged("Linked reviews", keys), "change review")


def unlink_published_change(destination: list_destination.ListDestination, key: str) -> None:
    """List 2607 point 7: a withdrawn change leaves its work item and keeps the item state."""
    _ = _unlink_reviews(destination.keeper, f"L{destination.number}", (key,), source="change review", open_only=False)


def change_item_records() -> dict[str, ScannedListRow]:
    """Read each List number once and reject duplicate numbers."""
    result: dict[str, ScannedListRow] = {}
    for row in list_records.scan_list_records():
        identity = row.item.id
        if identity in result:
            raise ListError(f"{identity}: this List number exists in two List folders.")
        result[identity] = row
    return result


@dataclass(frozen=True)
class ReviewHolder:
    number: int
    title: str


def review_holders(keys: frozenset[str], exclude: int) -> dict[str, ReviewHolder]:
    """Read only the items whose link rows name a requested review."""
    if not keys:
        return {}
    candidates: dict[str, list[ScannedListRow]] = {}
    try:
        folders = _change_folder_stamps()
        if isinstance(folders, _UnprovedHolders):
            return {}
        for keeper in folders:
            for path, row in _folder_index(keeper).rows.items():
                if row.number == exclude or keys.isdisjoint(row.reviews):
                    continue
                try:
                    item = list_records.load(keeper, path.stem)
                except (OSError, ValueError, RecursionError):
                    continue
                if item.number != exclude:
                    for key in keys.intersection(item.reviews):
                        candidates.setdefault(key, []).append(ScannedListRow(keeper, item))
    except (OSError, ValueError, RecursionError):
        return {}
    result: dict[str, ReviewHolder] = {}
    for key, rows in candidates.items():
        holder = item_links.select_old_item(frozenset({key}), rows).item
        result[key] = ReviewHolder(holder.number, holder.title)
    return result


def change_items_holding(keys: frozenset[str]) -> dict[str, ScannedListRow]:
    """Read the items that hold these changes. Read all items when the link rows do not prove the holders.

    The full read gives its own error for an unreadable item or for a List number in two folders.
    """
    if not list_records.full_list_kept():
        with suppress(OSError, ValueError, RecursionError):
            # A change can move to a different item during the first look.
            for _ in range(2):
                items = _holders_by_link_rows(keys)
                if isinstance(items, dict):
                    return items
    return list_records.read_kept_items(change_item_records)


class _UnprovedHolders(Enum):
    NOT_PROVED = ("a List folder is unreadable, missing or changed during the read, a file has no link row, "
                  "or a number is in two folders")


def _change_folder_stamps() -> dict[staff.StaffId, record_store.FileStamp] | _UnprovedHolders:
    unread: list[Path] = []
    keepers = _display_list_folders(lambda keeper: [keeper], on_read_error=lambda path, _: unread.append(path), silent=True)
    stamps = {keeper: record_store.file_stamp(path) for keeper in keepers
              if record_store.saved_path_exists(path := item_store(keeper).folder())}
    return _UnprovedHolders.NOT_PROVED if unread or not stamps else stamps


def _holders_by_link_rows(keys: frozenset[str]) -> dict[str, ScannedListRow] | _UnprovedHolders:
    stamps = _change_folder_stamps()
    if isinstance(stamps, _UnprovedHolders):
        return stamps
    listed: set[str] = set()
    claims: dict[str, frozenset[str]] = {}
    for keeper in stamps:
        store = item_store(keeper)
        names = {stem for stem, suffix in map(os.path.splitext, os.listdir(store.folder())) if suffix == ".md" and store.valid_id(stem)}
        rows = {file.stem: row for file, row in _folder_index(keeper).rows.items()}
        if not names <= rows.keys() or not names.isdisjoint(listed):
            return _UnprovedHolders.NOT_PROVED
        listed |= names
        claims.update((name, held) for name, row in rows.items() if (held := keys.intersection(row.changes)))
    items = {row.item.id: row for row in list_records.scan_list_records(only_items=frozenset(claims))}
    held = {name: keys.intersection(list_records.held_change_keys(row.item)) for name, row in items.items()}
    # Each write of an item replaces its file, which changes the stamp of the folder.
    proved = keys == frozenset().union(*held.values()) or stamps == _change_folder_stamps()
    return (items if proved and all(claim <= held.get(name, frozenset()) for name, claim in claims.items())
            else _UnprovedHolders.NOT_PROVED)


def _require_separate_change_item(row: ScannedListRow, key: str) -> Path:
    item = row.item
    if _has_change_move_answer(item, key):
        raise ListError(f"{item.id}: the item keeps nate's answer and stays.")
    path = change_backfill_item_path(row.keeper, item.id)
    if not isinstance(item.owner, UnassignedOwner) and isinstance(item.opened, datetime):
        route = ReportRoute(row.keeper, item.producer, item.unit)
        initial = _change_item(item.number, item.title, item.owner, key, "change review", ItemType.TASK, route,
                               requested_by=item.requested_by)
        initial = replace(initial, opened=item.opened, updated=item.opened, unread_since=item.opened,
                          log=tuple(replace(entry, time=item.opened) for entry in initial.log))
        initial = step_events.original_publication(initial, item)
        if item.log[:len(initial.log)] == initial.log:
            expected = initial if item.reviews else replace(initial, reviews=())
            for entry in item.log[len(initial.log):]:
                event = entry.what
                if isinstance(event, MarkedRead):
                    expected = replace(expected, unread_since=NoTimestamp.UNSET)
                elif not (isinstance(event, (PageRequest, PageFeedback)) and event.action == "read"):
                    _refuse_change_move(item.id, ", ".join(event.fields) if isinstance(event, FieldChange)
                                        else _stored_log_line(entry))
                expected = replace(expected, log=(*expected.log, entry), updated=entry.time)
            if path.read_bytes() == change_backfill_item_text(expected).encode():
                return path
            differences = [field.name for field in data_fields(item)
                           if getattr(item, field.name) != getattr(expected, field.name)]
            _refuse_change_move(item.id, ", ".join(differences) or "record text")
    _refuse_change_move(item.id, "the original publication")


def _refuse_change_move(identity: str, difference: str) -> Never:
    raise ListError(f"{identity}: the separate item has work or saved activity. Check {difference}.")


def _has_change_move_answer(item: ListItem, key: str) -> bool:
    moved = _changes_moved()
    if moved:
        from scripts.production import change_review, item_changes
        verdict = change_review.current_verdict(item_changes.cells(item, key))
        if verdict.kind is not change_review.ChangeVerdictKind.NONE:
            return True
    if (item.closing_words == WORKS_CLOSING_WORDS or _IMAGE_ANSWER_NEXT_STEP in item.next_step
            or not moved and has_report(item, ReportKind.CHANGE, key)):
        return True
    for entry in item.log:
        event = entry.what
        if (isinstance(entry, ImageAnswerChange)
                or entry.source == IMAGE_ANSWER_SOURCE and not isinstance(event, MarkedRead)
                or not moved and isinstance(event, ChangeVerdict)
                or not moved and isinstance(event, (PageRequest, PageFeedback)) and event.action in (
                    ReportVerdict.WORKS, ReportVerdict.NOT_FIXED)):
            return True
        if (entry.source == "nate" or is_page_source(entry.source)) and (
                isinstance(event, (QuestionAnswered, GoGiven))
                or isinstance(event, (PageRequest, PageFeedback)) and event.action == "read"
                and bool(event.form_words.strip())):
            return True
    return False


def _moved_change_text(work: ScannedListRow, separate: ListItem, key: str) -> bytes:
    current = work.item
    path = change_backfill_item_path(work.keeper, current.id)
    before = path.read_bytes() if key in current.reviews else change_backfill_reverse_text(
        work, (key,), "change review move", restore=False)
    activity = tuple(replace(entry, what=f"Read change {key}") if isinstance(entry.what, MarkedRead) else entry
                     for entry in separate.log[2:] if not isinstance(entry.what, list_records.StepStarted))
    additions = tuple(entry for entry in activity if entry not in current.log)
    text = before.decode()
    if additions:
        text = text.removesuffix("\n") + "\n" + "".join(_stored_log_line(entry) + "\n" for entry in additions)
    return text.encode()


@dataclass(frozen=True)
class PublishedChangeMove:
    destination_writes: dict[Path, bytes]
    source_removals: tuple[Path, ...]
    read_times: tuple[datetime, ...] = ()


def prepare_published_change_move(key: str, separate_id: str, work_id: str) -> PublishedChangeMove:
    """Prepare List changes while the caller holds the List folder locks."""
    validate_review_keys((key,))
    rows = change_item_records()
    if (work := rows.get(work_id)) is None:
        raise ListError(f"{work_id}: the work item is unavailable")
    holders = {identity for identity, row in rows.items() if key in row.item.reviews}
    if unexpected := holders - {separate_id, work_id}:
        others = ", ".join(sorted(unexpected))
        fixes = ". ".join(f"Run the_list.py unlink {identity} --review-key {key} --source 'List move'"
                          for identity in sorted(unexpected))
        raise ListError(f"{key}: cannot move {separate_id} to {work_id}. Unexpected link holders: {others}. "
                        + f"{fixes}. Then run change_review.py move-item --row {key} --from {separate_id} --item {work_id}.")
    separate = rows.get(separate_id)
    if separate is None:
        if work_id in holders:
            return PublishedChangeMove({}, ())
        raise ListError(f"{separate_id}: the separate item is unavailable")
    separate_path = _require_separate_change_item(separate, key)
    if separate.item.number in change_backfill_referenced_numbers(rows.values()):
        raise ListError(f"{separate_id}: another record refers to the separate item")
    destination_writes: dict[Path, bytes] = {}
    work_path = change_backfill_item_path(work.keeper, work_id)
    work_text = _moved_change_text(work, separate.item, key)
    if work_text != work_path.read_bytes():
        destination_writes[work_path] = work_text
    read_times = tuple(read_through(entry) for entry in separate.item.log[2:] if isinstance(entry.what, MarkedRead))
    return PublishedChangeMove(destination_writes, (separate_path,), read_times)


def change_item_links() -> dict[str, tuple[str, ...]]:
    """Index the List numbers and their existing review links."""
    return {identity: row.item.reviews for identity, row in change_item_records().items()}


@contextmanager
def lock_change_backfill() -> Generator[None]:
    """Hold the number allocator and the existing List folder locks."""
    with record_store.list_destination_lock(), ExitStack() as locks:
        folders = {path.resolve() for path in record_store.state_root().glob("*/list") if path.is_dir()}
        keeper = record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot())
        if keeper is not None:
            folders.add(item_store(keeper.id).folder().resolve())
        for path in sorted(folders):
            path.mkdir(parents=True, exist_ok=True)
            _ = locks.enter_context(exclusive(path / ".lock"))
        yield


def change_backfill_keeper() -> staff.StaffId:
    keeper = record_store.list_keeper_row(conf.read_or_repository("console"), staff.snapshot(), ListError)
    journal = record_store.state_root() / ".list-exchange-allocation"
    if record_store.saved_path_exists(journal):
        raise ListError(f"{journal}: finish the pending List allocation before backfill")
    return keeper.id


def reserve_change_backfill_numbers(keeper: staff.StaffId, count: int, occupied: Collection[str]) -> list[int]:
    """Reserve current numbers under the List locks."""
    store = item_store(keeper)
    number = store.next_number()
    numbers: list[int] = []
    while len(numbers) < count:
        if f"L{number}" not in occupied and not os.path.lexists(store.path(f"L{number}")):
            numbers.append(number)
        number += 1
    _reserve_number(store, numbers[-1])
    return numbers


class _PreparedChangeBackfillItem(TypedDict):
    identity: str
    created: str
    text: str


def change_backfill_item_builders(owners: Iterable[staff.StaffId], keeper: staff.StaffId,
                                  members: staff.StaffSnapshot
                                  ) -> dict[staff.StaffId, Callable[[int, str, str, str, str], _PreparedChangeBackfillItem]]:
    """Check each route before reserving List numbers."""
    routes = {owner: report_route(owner, members) for owner in owners}
    if any(route.keeper != keeper for route in routes.values()):
        raise ListError("The List producer changed during backfill.")
    _require_active_producers((route.producer for route in routes.values()), members)
    return {owner: partial(_prepare_change_backfill_item, owner=owner, route=route) for owner, route in routes.items()}


def _prepare_change_backfill_item(number: int, title: str, key: str, kind: str, source: str, *,
                                  owner: staff.StaffId, route: ReportRoute) -> _PreparedChangeBackfillItem:
    item = replace(_change_item(number, title, owner, key, source, ItemType(kind), route,
                                requested_by=RequestedBy.NATE), unread_since=NoTimestamp.UNSET)
    item = step_events.created(item)
    return {"identity": item.id, "created": time_text(item.opened), "text": change_backfill_item_text(item)}


def change_backfill_item_text(item: ListItem) -> str:
    fields, body = _item_record(item)
    header = "\n".join(f"{name}: {json.dumps(value, ensure_ascii=False)}" for name, value in fields.items())
    return f"---\n{header}\n---\n\n{body}"


def change_backfill_item_path(keeper: staff.StaffId, identity: str) -> Path:
    path = item_store(keeper).path(identity)
    if path.is_symlink():
        raise ListError(f"{path}: expected a regular List item")
    return path


@dataclass(frozen=True)
class ChangeBackfillLinkStamp:
    history: str
    linked_by: str


def change_backfill_link_stamp(item: ListItem, key: str) -> ChangeBackfillLinkStamp:
    """Identify the last saved change to this reverse link."""
    for entry in reversed(item.log):
        if isinstance(entry.what, ReviewLinksChanged) and key in entry.what.keys:
            return ChangeBackfillLinkStamp(_stored_log_line(entry),
                                           entry.source if entry.what.action == "Linked reviews" else "")
    return ChangeBackfillLinkStamp("", "")


def change_backfill_reverse_text(row: ScannedListRow, keys: Sequence[str], source: str, *, restore: bool) -> bytes:
    """Change only the selected reverse keys and their backfill log events."""
    path = change_backfill_item_path(row.keeper, row.item.id)
    before = path.read_bytes().decode()
    note = issues.located_numbered_note(before)
    if restore:
        reviews = tuple(key for key in row.item.reviews if key not in keys)
        _, log = item_sections(note.decoded_fields(), note.body)
        restored = set(keys)
        removed = {_stored_log_line(entry) for entry in row.item.log
                   if entry.source == source and isinstance(entry.what, ReviewLinksChanged)
                   and restored.issuperset(entry.what.keys)}
        after = before.removesuffix(log) + "".join(line for line in log.splitlines(keepends=True)
                                                  if line.rstrip("\r\n") not in removed)
    else:
        reviews = (*row.item.reviews, *keys)
        moment = now()
        after = before.removesuffix("\n") + "\n" + "".join(
            _stored_log_line(ItemChange(moment, ReviewLinksChanged("Linked reviews", (key,)), source)) + "\n"
            for key in keys)
    validate_review_keys(reviews)
    return _replace_list_fields(after, note, {"reviews": json.dumps(reviews, ensure_ascii=False)}).encode()


@dataclass(frozen=True)
class ChangeBackfillRecord:
    """Give Review the fields and operations for one saved List item."""

    row: ScannedListRow

    @property
    def destination(self) -> list_destination.ListDestination:
        return self.row.destination

    @property
    def keeper(self) -> staff.StaffId:
        return self.row.keeper

    @property
    def reviews(self) -> tuple[str, ...]:
        return self.row.item.reviews

    @property
    def created(self) -> str:
        return time_text(self.row.item.opened)

    def link_stamp(self, key: str) -> ChangeBackfillLinkStamp:
        return change_backfill_link_stamp(self.row.item, key)

    def reverse_text(self, keys: Sequence[str], source: str, *, restore: bool) -> bytes:
        return change_backfill_reverse_text(self.row, keys, source, restore=restore)


@dataclass(frozen=True)
class ChangeBackfillRecords:
    items: Mapping[str, ChangeBackfillRecord]

    def referenced_numbers(self) -> set[int]:
        return change_backfill_referenced_numbers(record.row for record in self.items.values())


def change_backfill_records() -> ChangeBackfillRecords:
    return ChangeBackfillRecords({identity: ChangeBackfillRecord(row) for identity, row in change_item_records().items()})


def _picture_referenced_numbers() -> set[int]:
    """Find List destinations in picture records and saved answers."""
    from scripts.production import change_routing
    from scripts.review_links import image_store

    folder = change_routing.review_root() / image_store.IMAGES_FOLDER
    try:
        entries = tuple(folder.iterdir())
    except FileNotFoundError:
        return set()
    numbers: set[int] = set()
    missing_records: dict[str, FileNotFoundError] = {}
    for entry in entries:
        if image_store.IDENTITY.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir():
            try:
                record = image_store.read_record(entry)
            except FileNotFoundError as error:
                missing_records[entry.name] = error
                continue
            if "list_item" in record:
                numbers.add(int(record["list_item"][1:]))
    for identity in image_store.deleted_answer_ids(folder):
        answers = image_store.read_answers(folder, identity)
        if "list_item" in answers:
            numbers.add(int(answers["list_item"][1:]))
        _ = missing_records.pop(identity, None)
    if missing_records:
        raise next(iter(missing_records.values()))
    return numbers


def change_backfill_referenced_numbers(records: Iterable[ScannedListRow]) -> set[int]:
    """Find the List numbers that saved records refer to."""
    from scripts.review_links import review_submissions

    numbers = {number for row in records
               for number in (*row.item.related_to, *(edge.number for edge in row.item.blocked_by))}
    root = record_store.state_root()
    for path in record_store.owner_state_paths(root, "main-goal.json", strict=True):
        saved = goal.load(staff.StaffId(path.parent.name))
        if saved is not goal.NoGoal.UNSET and re.fullmatch(r"L[1-9][0-9]*", saved["item"]):
            numbers.add(int(saved["item"][1:]))
    for owner in record_store.store_owners(record_store.RecordKind.INVESTIGATION, strict=True):
        for path in investigation.review_record_paths(owner, strict=True):
            fields = issues.located_numbered_note(path.read_text(encoding="utf-8")).decoded_fields()
            for field in ("list_destination", "list_move_destination"):
                if value := fields.get(field):
                    numbers.add(list_destination.ListDestination.decode(value).number)
    reservations = root / ".list-exchanges"
    for path in reservations.iterdir() if reservations.is_dir() else ():
        if re.fullmatch(r"[0-9a-f]{64}", path.name):
            destination = _exchange_reservation(path)
            if isinstance(destination, ExchangeDestination):
                numbers.add(destination.destination.number)
        elif re.fullmatch(r"[0-9a-f]{64}\.saved", path.name):
            numbers.update(destination.number for destination, _ in _read_exchange_receipts(path))
    allocation = _read_exchange_allocation(root / ".list-exchange-allocation")
    if isinstance(allocation, ExchangeAllocation):
        numbers.add(allocation.destination.number)
    attachments = review_submissions._attachment_root()  # pyright: ignore[reportPrivateUsage]
    for path in record_store.owner_state_paths(attachments, "list-number", strict=True):
        value = path.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[1-9][0-9]*", value):
            numbers.add(int(value))
        else:
            numbers.add(list_destination.ListDestination.decode(value).number)
    numbers.update(_picture_referenced_numbers())
    return numbers


def mark_change_backfill_publication(keeper: staff.StaffId) -> None:
    item_store(keeper).record_list_publication()


def closed_item_ids() -> frozenset[str]:
    """Name the List items that are closed."""
    return frozenset(row.item.id for row in list_records.scan_list_records() if row.item.state is ItemState.CLOSED)


def reported_change_keys(keys: Collection[str]) -> frozenset[str]:
    """Name the change keys that a List report holds as its evidence."""
    wanted = frozenset(keys)
    reported: set[str] = set()
    for row in _scan_change_links(wanted, include_report_and_log=True):
        for report in list_records.item_reports(row.item):
            reported.update(wanted.intersection((report.evidence_key, report.original_evidence_key)))
    return frozenset(reported)


def _remap_change_log(entry: ItemChange, remap: Callable[[str], str]) -> ItemChange:
    event = entry.what
    if isinstance(event, ChangeVerdict):
        return replace(entry, what=ChangeVerdict(remap(event.evidence_key), event.words))
    if isinstance(event, PageRequest) and event.action == "change-feedback":
        return replace(entry, what=replace(event, form_words=remap(event.form_words)))
    if isinstance(event, ReviewLinksChanged):
        # original_question_link reads these keys, so they move with their rows.
        return replace(entry, what=ReviewLinksChanged(event.action, tuple(map(remap, event.keys))))
    return entry


def _assigned_review_keys(keys: Iterable[str], identity: str, assigned: Mapping[str, str | None]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(key for key in keys if assigned.get(key, identity) == identity))


def _scan_change_links(keys: Collection[str], *, include_report_and_log: bool = False) -> tuple[ScannedListRow, ...]:
    """Skip a damaged row only if its saved fields exclude the affected keys."""
    def check_key(key: str) -> str:
        validate_one_line(key, "change key")
        return "" if key in keys else key

    def skip_unreadable(keeper: staff.StaffId, identity: str) -> bool:
        try:
            store = item_store(keeper)
            data = store.path(identity).read_bytes()
            if not data.decode("utf-8", errors="ignore").strip():
                # A file with no readable text holds no List fields.
                return True
            fields, body = store.parse_text(identity, data.decode("utf-8", errors="surrogateescape"))
            number = int(fields["number"])
            reviews = read_review_keys(cast(object, json.loads(fields.get("reviews", "[]"))))
            validate_review_keys(reviews)
            _ = "".join(reviews).encode()
            if number != int(identity[1:]) or any(key in keys for key in reviews):
                return False
            if not include_report_and_log:
                return True
            report = read_report(fields.get("report", ""), fields.get("report_review_key", ""))
            for entry_report in (report, *list_records.read_later_reports(fields)):
                if isinstance(entry_report, NoListReport):
                    continue
                _ = (entry_report.evidence_key + entry_report.original_evidence_key).encode()
                if entry_report.evidence_key in keys or entry_report.original_evidence_key in keys:
                    return False
            _, log = item_sections(fields, body)
            _ = log.encode()
            for line in log.removesuffix("\n").split("\n"):
                entry = list_records.read_log_line(line.removesuffix("\r"), number,
                                                   lambda value: decode_schedule(value, series_run_limit))
                validate_log_source(entry.source)
                validate_time(entry.time)
                if _remap_change_log(entry, check_key) != entry:
                    return False
            return True
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return False

    return list_records.scan_list_records(skip_unreadable=skip_unreadable, skip_recursive_rows=False)


@contextmanager
def _assign_review_keys(store: record_store.NumberedRecords, identity: str, keys: tuple[str, ...],
                        rows: tuple[ScannedListRow, ...] | None = None) -> Generator[None]:
    """Move change review keys while the caller holds the destination and item locks."""
    assigned = dict.fromkeys(key for key in keys if change_keys.split_row_key(key) is not None)
    if not assigned:
        yield
        return
    if rows is None:
        rows = _scan_change_links(assigned.keys())
    displaced = [row for row in rows if assigned.keys() & row.item.reviews
                 and not _same_list_item(row.keeper, row.item.id, store.owner, identity)]
    target_folder = store.folder().resolve()
    with ExitStack() as changes:
        for keeper in sorted({row.keeper for row in displaced}):
            if list_folder_identity(keeper) != target_folder:
                _ = changes.enter_context(item_store(keeper).locked())
        _ = changes.enter_context(_keep_list_projection_on_error(store, store.path(identity)))
        for row in displaced:
            previous = item_store(row.keeper)
            path = previous.path(row.item.id)
            _ = changes.enter_context(_question_lock(row.item.id, row.item.question_registration, wait=False))
            _ = changes.enter_context(_keep_list_projection_on_error(previous, path))
            before = path.read_bytes().decode()
            remaining = _assigned_review_keys(row.item.reviews, row.item.id, assigned)
            updated = _replace_list_fields(before, issues.located_numbered_note(before),
                                           {"reviews": json.dumps(remaining, ensure_ascii=False)})
            try:
                write_bytes_atomic(path, updated.encode())
            finally:
                record_store.count_item_write()
            _publish_list_projection(previous, path)
        yield


@contextmanager
def _keep_list_projection_on_error(store: record_store.NumberedRecords, path: Path) -> Generator[None]:
    try:
        with record_store.keep_file_on_error(path):
            yield
    except Exception:
        record_store.count_item_write()
        _publish_list_projection(store, path)
        raise


def _replace_list_fields(text: str, note: issues.LocatedNumberedNote, values: dict[str, str]) -> str:
    additions = [(field, value) for field, value in values.items() if field not in note.fields]
    if additions:
        last = tuple(note.fields.values())[-1]
        at = text.index("\n", last.start + len(last.encoded)) + 1
        newline = "\r\n" if text[at - 2:at] == "\r\n" else "\n"
        added = ''.join(f"{field}: {json.dumps(value, ensure_ascii=False)}{newline}" for field, value in additions)
        text = text[:at] + added + text[at:]
    for field, location in reversed(tuple(note.fields.items())):
        if field in values:
            end = location.start + len(location.encoded)
            text = text[:location.start] + json.dumps(values[field], ensure_ascii=False) + text[end:]
    return text


def remap_change_item_keys(names: change_routing.ListRowRemap,
                           original_keys: Mapping[str, str],
                           locks: ExitStack | None) -> dict[Path, bytes]:
    """Prepare List updates for the same write that moves the change rows."""
    if locks is not None:
        _ = locks.enter_context(record_store.list_destination_lock())

    # Check every old key, including a dropped duplicate that has no retained holder.
    required_keys = original_keys.keys() | {
        f"{path.stem.removeprefix(change_keys.CHANGE_LIST_PREFIX)}/{row}"
        for path, rows in names.rows.items() for row in rows
    }
    records = _scan_change_links(required_keys, include_report_and_log=True)
    linked: dict[str, list[ScannedListRow]] = {original: [] for original in original_keys.values()}
    for row in records:
        for key in linked.keys() & row.item.reviews:
            linked[key].append(row)
    kept_item_by_key: dict[str, str | None] = {}
    for key, original in original_keys.items():
        holder = _change_key_holder(linked[original], original)
        kept_item_by_key[key] = holder.item.id if holder is not None else None

    def review_keys(item: ListItem) -> tuple[str, ...]:
        return _assigned_review_keys(map(names.key, item.reviews), item.id, kept_item_by_key)

    def moved_report_keys(item: ListItem) -> dict[str, str]:
        def current_key(report: ListReport) -> str:
            if report.kind in (ReportKind.CHANGE, ReportKind.VALIDATION):
                return names.key(report.evidence_key)
            return report.evidence_key

        changes: dict[str, str] = {}
        if isinstance(first := item.report, ListReport) and (key := current_key(first)) != first.evidence_key:
            changes["report_review_key"] = key
        later = [current_key(report) for report in item.later_reports]
        if any(key != report.evidence_key for key, report in zip(later, item.later_reports)):
            keys = [key if report.original_evidence_key or key != report.evidence_key else ""
                    for key, report in zip(later, item.later_reports)]
            changes["later_report_review_keys"] = json.dumps(keys, ensure_ascii=False)
        return changes

    rows = [row for row in records if review_keys(row.item) != row.item.reviews or moved_report_keys(row.item)
            or any(_remap_change_log(entry, names.key) != entry for entry in row.item.log)]
    if locks is not None:
        for keeper in sorted({row.keeper for row in rows}):
            _ = locks.enter_context(item_store(keeper).locked())
    updates: dict[Path, bytes] = {}
    for row in rows:
        identity = row.item.id
        store = item_store(row.keeper)
        path = store.path(identity)
        if locks is not None:
            _ = locks.enter_context(_question_lock(row.item.id, row.item.question_registration, wait=False))
        with path.open(encoding="utf-8", newline="") as stream:
            before = stream.read()
        note = issues.located_numbered_note(before)
        fields = note.decoded_fields()
        item = read_item(store, identity, fields, note.body)
        chosen = review_keys(item)
        changed: dict[str, str] = {}
        if chosen != item.reviews:
            changed["reviews"] = json.dumps(chosen, ensure_ascii=False)
        changed.update(moved_report_keys(item))
        remapped = tuple(_remap_change_log(entry, names.key) for entry in item.log)
        updated = before
        if remapped != item.log:
            _, log = item_sections(fields, note.body)
            log_lines = log.split("\n")
            for index, (previous, entry) in enumerate(zip(item.log, remapped)):
                if entry != previous:
                    ending = "\r" if log_lines[index].endswith("\r") else ""
                    log_lines[index] = _stored_log_line(entry) + ending
            updated = before.removesuffix(log) + "\n".join(log_lines)
        updated = _replace_list_fields(updated, note, changed)
        if updated != before:
            updates[path] = updated.encode()
    return updates


def unlink(keeper: staff.StaffId, identity: str, reviews: Sequence[str], *, source: str,
           keep_unread: bool = False) -> ListItem:
    """Remove review keys while retaining the order of the other keys."""
    return _unlink_reviews(keeper, identity, reviews, source=source, open_only=False, keep_unread=keep_unread)


def _require_open_for_shown_unlink(item: ListItem) -> None:
    if item.state is ItemState.CLOSED:
        raise ActionChanged(f"{item.id}: reopen the Closed item before changing it. "
                        + "Use --review-key to remove a review link.")


def _unlink_reviews(keeper: staff.StaffId, identity: str, reviews: Sequence[str], *, source: str,
                    open_only: bool, keep_unread: bool = False) -> ListItem:
    chosen = tuple(dict.fromkeys(reviews))
    validate_review_keys(chosen)
    def edit(item: ListItem, _: datetime) -> ListItem:
        if open_only:
            _require_open_for_shown_unlink(item)
        return replace(item, reviews=tuple(review for review in item.reviews if review not in chosen))
    with record_store.list_destination_lock():
        return _change(keeper, identity, edit, ReviewLinksChanged("Unlinked reviews", chosen), source,
                       keep_unread=keep_unread).item


def _change_tags(keeper: staff.StaffId, identity: str, tag: Tag, *, remove: bool, source: str,
                 assigned_to: staff.StaffId | AllItems) -> ListItem:
    def edit(item: ListItem, _: datetime) -> ListItem:
        if remove:
            return replace(item, tags=tuple(saved for saved in item.tags if saved != tag))
        return item if tag in item.tags else replace(item, tags=(*item.tags, tag))

    return _change(keeper, identity, edit, lambda item: TagsChanged(item.tags), source,
                   assigned_to=assigned_to).item


def add_tag(keeper: staff.StaffId, identity: str, tag: Tag, *, source: str,
            assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED) -> ListItem:
    return _change_tags(keeper, identity, tag, remove=False, source=source, assigned_to=assigned_to)


def remove_tag(keeper: staff.StaffId, identity: str, tag: Tag, *, source: str,
               assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED) -> ListItem:
    return _change_tags(keeper, identity, tag, remove=True, source=source, assigned_to=assigned_to)


class WorkItemKind(StrEnum):
    """The kinds of work a question item can become."""

    BUG = "Bug"
    ENHANCEMENT = "Enhancement"
    INVESTIGATION = "Investigation"
    PROPOSAL = "Proposal"
    EFFICIENCY = "Efficiency"
    TASK = "Task"


# These kinds use the tags of the items moved from their Review sources (List 758, 759 and 760).
WORK_ITEM_TAGS: dict[WorkItemKind, Tag] = {
    WorkItemKind.INVESTIGATION: Tag("investigation"),
    WorkItemKind.PROPOSAL: Tag("proposal"),
    WorkItemKind.EFFICIENCY: Tag("efficiency"),
}
# Bug and Enhancement items name their kind first in the title, as New item files them.
WORK_ITEM_TITLE_KINDS = (WorkItemKind.BUG, WorkItemKind.ENHANCEMENT)
QUESTION_TITLE_PREFIX = "Question: "


def work_item_title(title: str, kind: WorkItemKind) -> str:
    """Keep the words of the question title and name a Bug or Enhancement first."""
    words = title.removeprefix(QUESTION_TITLE_PREFIX)
    return f"{kind.value}: {words}" if kind in WORK_ITEM_TITLE_KINDS else words


class ConversionSourceLock(Enum):
    NOT_REQUIRED = "no source lock required for the type edit"


@contextmanager
def _lock_question_for_conversion(keeper: staff.StaffId, identity: str
                                  ) -> Generator[LockedExchangeSource | ConversionSourceLock]:
    item = list_records.load(keeper, identity)
    origin = item.native_question
    if item.question_kind is not QuestionItemKind.TO_NATE or not isinstance(origin, NativeQuestionItem):
        yield ConversionSourceLock.NOT_REQUIRED
        return
    _, owner, filename = origin.source_key.split("/", 2)
    with (update_registration.filed_staff_question_lock(staff_id(owner, "question owner"), filename),
          lock_exchange_source(origin.source_key) as source):
        yield source


def _require_filed_close_before_conversion(keeper: staff.StaffId, item: ListItem,
                                           source: LockedExchangeSource | ConversionSourceLock) -> None:
    origin = item.native_question
    if item.question_kind is not QuestionItemKind.TO_NATE or not isinstance(origin, NativeQuestionItem):
        return
    if not isinstance(source, LockedExchangeSource) or source.key != origin.source_key:
        raise ActionChanged("The source question changed. Try the edit again.")
    destination = list_destination.ListDestination(keeper, item.number)
    closed_initial = _closed_staff_prompt(item)
    refusal = "Finish the saved question close before you change the question type."
    if closed_initial and not confirmed_exchanges(source.key, destination, closed_initial):
        raise ListError(refusal)
    _, owner, filename = source.key.split("/", 2)
    members = staff.snapshot()
    record = _read_list_question_source(staff_id(owner, "question owner"), filename, members)
    if isinstance(record, update_registration.QuestionRecord):
        withdrawal = update_registration.list_question_withdrawal(record)
        if isinstance(withdrawal, update_registration.ListQuestionWithdrawal):
            if (not closed_initial or item.closing_words != withdrawal.words
                    or not same_destination(withdrawal.destination, destination)):
                raise ListError(refusal)
            if _question_close_notice_pending(item, source.reservation, withdrawal, record.asker, members):
                raise ListError(refusal)
    if closed_initial:
        sync_folder(source.reservation.parent)
        pending = frozenset(_read_pending_exchanges(source.reservation))
        if (pending and pending.issubset(item.filed_exchanges)
                and confirmed_exchanges(source.key, destination, pending) == pending):
            _clear_exchange_journal(source.reservation.with_suffix(".pending"))


@dataclass(frozen=True)
class TaskAssignment:
    assignee: staff.StaffId
    request: str


class WorkItemAssignment(Enum):
    KEEP = "keep the question assignment"


def task_choices(members: staff.StaffSnapshot) -> review_submissions.NewItemRoutingOptions:
    from scripts.review_links import review_submissions

    return review_submissions.new_item_routing("studio", conf.read_or_repository("console"), members)


def make_work_item(keeper: staff.StaffId, identity: str, kind: WorkItemKind, *, source: str,
                   assignment: TaskAssignment | WorkItemAssignment = WorkItemAssignment.KEEP) -> ListItem:
    """Make a question a Working item and keep its number, words and log."""
    item_type = ItemType.PROPOSAL if kind is WorkItemKind.EFFICIENCY else ItemType(kind.value)

    return _convert_item(keeper, identity, item_type, kind, source, assignment)


def _conversion_exchanges(item: ListItem) -> tuple[list_exchange.FiledExchange, ...]:
    """Find the exchanges of a question. An old Closed question without a native record uses all its filed exchanges."""
    old = (item.state is ItemState.CLOSED and item.native_question is NoQuestionItem.ORDINARY
           and item.keyless_question_kind is NoQuestionItem.ORDINARY)
    return item.filed_exchanges if old else question_item_exchanges(item)


def _has_question_answer(item: ListItem) -> bool:
    return (bool(item.conversation and item.conversation.replies())
            or any(isinstance(exchange.answer, list_exchange.ExchangeAnswer) for exchange in _conversion_exchanges(item))
            or any(isinstance(q.answer, question_record.Answer) for q in item.questions)
            or any(isinstance(q.status, list_records.AgentQuestionAnswer) for q in item.agent_questions))


def turn_targets(item: ListItem) -> tuple[ItemType, ...]:
    if item.state is ItemState.SCHEDULED:
        return ()
    if is_question_type(item):
        if _has_question_answer(item):
            return (ItemType.BUG, ItemType.ENHANCEMENT, ItemType.INVESTIGATION, ItemType.PROPOSAL,
                    ItemType.TASK, ItemType.PLAN)
    elif item.state is ItemState.DELIVERED and item_type(item) in list_workflows.STUDY_TYPES:
        return (ItemType.ENHANCEMENT, ItemType.BUG, ItemType.PLAN)
    elif ((item_type(item) in list_workflows.STUDY_TYPES or item_type(item) is ItemType.ENHANCEMENT)
          and item.state in (ItemState.NEW, ItemState.QUEUED, ItemState.WORKING, ItemState.DELIVERED)):
        return (ItemType.PLAN,)
    return ()


def turn_into(keeper: staff.StaffId, identity: str, target: ItemType, request: str, *,
              assignment: TaskAssignment | WorkItemAssignment = WorkItemAssignment.KEEP,
              source: str = PAGE_SOURCE) -> ListItem:
    _require_question_model(keeper)
    if isinstance(assignment, TaskAssignment) and assignment.request != request:
        raise ListError("The Task assignment needs the same request as Turn into.")
    assignee = assignment.assignee if isinstance(assignment, TaskAssignment) else ""
    page = PageRequest("turn-into/" + request_id(request), "turn-into", target.value, assignee)
    item = _convert_item(keeper, identity, target, page, source, assignment)
    if item.state is not ItemState.QUEUED:
        notices = feedback_requests(item)
        former = notices.get(request + "-former" if target is ItemType.TASK else request)
        owner = former.recipient_id(keeper) if former else item.owner
        if not isinstance(owner, UnassignedOwner):
            with queue_order.locked(owner):
                order = queue_order.read(owner)
                if identity in order and list_records.load(keeper, identity).state is not ItemState.QUEUED:
                    queue_order.write(owner, tuple(entry for entry in order if entry != identity))
    return item


def _save_plan_part(keeper: staff.StaffId, store: record_store.NumberedRecords, item: ListItem, plan: int,
                    source: str) -> ListEdit:
    """Make the item part of the Plan and end its wait for the Plan. The caller holds the store lock.

    Call _after_item_write for a saved edit after the lock ends.
    """
    before = item
    if plan in after_numbers(item):
        item, released = _without_after(keeper, item, plan)
        moment = now()
        if released:
            # The button of the Plan starts a Task, not this link.
            item = followers.finish(before, item, moment, lambda task, _: task)
        note = f'Removed "After item {plan}" because this item is now part of that Plan.'
        fields = followers.changed_fields(before, item)
        fields.update(_mark_log_fields(before, item))
        if fields:
            change = ItemChange(moment, FieldChange("Updated", fields), source)
            item = replace(item, log=(*item.log, change))
        item = replace(item, log=(*item.log, ItemChange(moment, note, source)))
    elif item.part_of == plan:
        return UnchangedEdit(item)
    item = replace(item, part_of=plan)
    _save(store, item)
    return SavedEdit(before, item)


@admitted
def add_to_plan(keeper: staff.StaffId, identity: str, plan: int, *, source: str) -> int:
    """Make the item part of the Plan. An item of a different Plan stays there. Return the Plan of the item."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        if item.number == plan:
            raise ListError(f"Item {plan} is this Plan. A Plan cannot be part of itself.")
        if isinstance(item.part_of, int) and item.part_of != plan:
            return item.part_of
        result = _save_plan_part(keeper, store, item, plan, source)
    if isinstance(result, SavedEdit):
        _after_item_write(keeper, result.before, result.item)
    return plan


@admitted
def make_plan(keeper: staff.StaffId, identity: str, items: tuple[int, ...], request: str, *,
              made_by: str = PAGE_SOURCE) -> ListItem:
    """Record completion with the request after all items name the Plan."""
    plan = turn_into(keeper, identity, ItemType.PLAN, request, source=made_by)
    if not items:
        return plan
    store = item_store(keeper)
    edits: list[SavedEdit] = []
    with store.locked():
        plan = list_records.load(keeper, identity)
        source = f"plan conversion {plan.number}, request {request}"
        if (item_type(plan) is not ItemType.PLAN or plan.state is ItemState.CLOSED
                or any(entry.source == source for entry in plan.log)):
            return plan
        for number in items:
            edit = _save_plan_part(keeper, store, list_records.load(keeper, f"L{number}"), plan.number, source)
            if isinstance(edit, SavedEdit):
                edits.append(edit)
        queued = ItemChange(now(), FieldChange("Updated", {"state": ItemState.QUEUED}), source)
        plan = replace(plan, state=ItemState.QUEUED, log=(*plan.log, queued))
        _save(store, plan)
    for result in edits:
        _after_item_write(keeper, result.before, result.item)
    return plan


@start_notices_after_locks()
def _convert_item(keeper: staff.StaffId, identity: str, item_type: ItemType, kind: WorkItemKind | PageRequest,
                  source: str, assignment: TaskAssignment | WorkItemAssignment) -> ListItem:
    if (item_type is ItemType.TASK) != isinstance(assignment, TaskAssignment):
        raise ListError("The assignee is unavailable. Choose another assignee.")

    def edit(item: ListItem, _: datetime) -> ListItem:
        state = ItemState.WORKING
        tags = item.tags
        title = item.title.removeprefix(QUESTION_TITLE_PREFIX)
        if isinstance(kind, PageRequest):
            _require_question_model(keeper)
            if kind.request.removeprefix("turn-into/") in _page_requests(item):
                raise ListError("This request already has a different action.")
            if item.state is ItemState.SCHEDULED:
                raise ActionChanged("Start the Scheduled item before you change its type.")
            eligibility = item
            if (source == list_records.OWNER_MOVE_SOURCE and item_type is ItemType.PLAN
                    and list_records.item_type(item) in (ItemType.FEATURE, ItemType.TASK)):
                eligibility = replace(item, item_type=ItemType.ENHANCEMENT)
                title = item.title
            if item_type not in turn_targets(eligibility):
                raise ActionChanged(f"You cannot turn {identity} into a {item_type.value}.")
            if item_type is not ItemType.TASK:
                state = ItemState.NEW
        else:
            if not isinstance(item.question_kind, QuestionItemKind):
                raise ListError("Only a question item can become a work item.")
            tag = WORK_ITEM_TAGS.get(kind)
            if tag is not None and tag not in tags:
                tags = (*tags, tag)
            title = work_item_title(item.title, kind)
        _require_filed_close_before_conversion(keeper, item, question_source)
        converted = replace(item, title=title, state=state, item_type=item_type,
                            closed=NoTimestamp.UNSET, closing_words="",
                            native_question=NoQuestionItem.ORDINARY, keyless_question_kind=NoQuestionItem.ORDINARY, tags=tags)
        if isinstance(kind, PageRequest):
            design = list_design.new_item_design(item_type, list_design.MockupChoice.FIRST, list_settings.Model.NEW)
            if is_question_type(item):
                converted = _close_conversation(converted)
            converted = replace(converted, design=design, closed_by="", work_group="")
            if item_type is ItemType.PLAN:
                converted = replace(converted, owner=item.producer, unit="")
        if isinstance(assignment, TaskAssignment):
            members = staff.snapshot()
            choices = task_choices(members)
            if not any(row["id"] == assignment.assignee for row in (*choices["recipients"], *choices["assignees"])):
                raise ActionChanged("The assignee is unavailable. Choose another assignee.")
            unit = _review_unit_name(ReviewListUnit(assignment.assignee), members)
            converted = replace(converted, owner=assignment.assignee, unit=unit)
        refusal_prompt = _refusal_prompt(item) if source == PAGE_SOURCE else None
        if refusal_prompt is not None:
            converted = with_marks(converted, converted.marks - {ItemMark.NEEDS_ME})
            if refusal is None:
                exchanges = tuple(
                    replace(exchange, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
                    if (exchange.source_key, exchange.exchange_id) == refusal_prompt
                    and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN else exchange
                    for exchange in converted.filed_exchanges)
                converted = replace(converted, filed_exchanges=exchanges)
        return _settle_task(keeper, item, converted, requested={})

    def event(item: ListItem) -> FieldChange:
        fields: LogFields = {"title": item.title, "state": item.state, "item_type": item_type}
        if isinstance(assignment, TaskAssignment) or item_type is ItemType.PLAN:
            fields.update(owner=item.owner, unit=item.unit)
        return FieldChange("Updated", fields)

    def notify(before: ListItem, item: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        former: tuple[ItemChange, ...] = ()
        if isinstance(kind, PageRequest) and before.owner != item.owner and not isinstance(before.owner, UnassignedOwner):
            request = kind.request.removeprefix("turn-into/")
            if isinstance(assignment, TaskAssignment):
                request += "-former"
            page_change = source == PAGE_SOURCE
            author = "nate" if page_change else f"The {source.lower()}"
            words = f"{author} changed List {identity[1:]} to a {item_type.value}. You no longer own this item."
            notice = PageFeedback(request, words, action="action-words", recipient=before.owner,
                                  origin=PageNoticeOrigin.STUDIO if page_change else PageNoticeOrigin.OWNER_MOVE,
                                  carries_action_words=page_change, form_words=words if page_change else "")
            former = (ItemChange(moment, notice, source if page_change else list_records.OWNER_MOVE_SOURCE),)
        if not isinstance(assignment, TaskAssignment):
            return former
        # Each part names its author. A question that an agent filed is not Nate's words (List 5767).
        author = new_item_dialog.filing_author(item_filing(before))
        names = staff.snapshot()

        def name(person: staff.StaffId | list_exchange.Nate | list_exchange.RecordedAnswerer) -> str:
            if isinstance(person, list_exchange.RecordedAnswerer):
                return person.name
            return new_item_dialog.NATE_AUTHOR if person is list_exchange.Nate.USER else names.page_name(person, unavailable=person)

        parts = {item_description(before) or item.title: author}
        for exchange in _conversion_exchanges(before):
            if isinstance(exchange.answer, list_exchange.ExchangeAnswer):
                _ = parts.setdefault(exchange.question, author if exchange.asker is list_exchange.Nate.USER else name(exchange.asker))
                _ = parts.setdefault(exchange.answer.text, name(exchange.answerer))
        for question in before.questions:
            if isinstance(question.answer, question_record.Answer):
                _ = parts.setdefault(question.words, new_item_dialog.NATE_AUTHOR)
                _ = parts.setdefault(question.answer.text, name(question.recipient_id(
                    before.producer if isinstance(before.owner, UnassignedOwner) else before.owner)))
        message = f"New Task List item {item.number}. You are the assignee."
        for text, writer in parts.items():
            message = new_item_dialog.append_feedback(message, text, author=writer)
        notice = PageFeedback(request_id(assignment.request), message, action="action-words", recipient=assignment.assignee)
        if isinstance(kind, PageRequest):
            notice = replace(notice, carries_action_words=True, form_words=message)
        return (*former, ItemChange(moment, notice, PAGE_SOURCE))

    # The edit logs the tag change after this entry.
    with (_studio_refusal(keeper, identity, source == PAGE_SOURCE) as refusal,
          _lock_question_for_conversion(keeper, identity) as question_source):
        move = QuestionMove.TURN_INTO if isinstance(kind, PageRequest) else QuestionMove.MAKE_WORK_ITEM
        # A page request in the log records an action of nate. A tool that makes the change leaves none.
        page = kind if isinstance(kind, PageRequest) and source == PAGE_SOURCE else NoPageRequest.ABSENT
        return _change(keeper, identity, edit, event, source, page_action=page,
                       unread=False, question_move=move, refusal=refusal, follow=notify).item


def park(keeper: staff.StaffId, identity: str, until: Parking, *, source: str,
         notice: PageItemNotice | NoPageRequest = NoPageRequest.ABSENT, action_words: str = "",
         note: str = "",
         check_deadline: Callable[[datetime], None] | None = None,
         assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
         schedule_scope: ScheduleScope = ScheduleScope.UNSPECIFIED,
         expected_schedule: ScheduleExpectation | UseCurrentSchedule = UseCurrentSchedule.AT_WRITE) -> ListItem:
    fields: LogFields = {"parked_until": until}
    event = FieldChange("Parked", fields)
    if isinstance(until, datetime):
        validate_time(until)
    if isinstance(notice, PageItemNotice) and until is not NoTimestamp.UNSET:
        notice = replace(notice, parked_until=request_parking(until))
        event = PageParkingChange("Parked", fields, notice.request)

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if isinstance(notice, PageItemNotice) and schedule_scope is ScheduleScope.THIS:
            raise question_record.AnswerRefused("Choose This and following runs or All runs to park a repeated item.")
        if check_deadline is not None:
            check_deadline(moment)
        elif isinstance(notice, PageItemNotice):
            require_active_parking(until, moment)
        _open(item)
        if until is ParkUntilDelivered.DELIVERED:
            if is_refusal_question(item):
                raise ListError("Choose a time for this question.")
            if item.state is ItemState.DELIVERED:
                raise ActionChanged("This item is already delivered.")
        schedule = _remove_schedule(item.schedule, schedule_scope, expected_schedule)
        if isinstance(schedule, ScheduledSeries):
            return replace(item, schedule=schedule)
        state = ItemState.WORKING if item.state is ItemState.SCHEDULED else item.state
        parked = replace(item, state=state, schedule=schedule, parked_until=until)
        if (until is not NoTimestamp.UNSET and ItemMark.NEW_ANSWER in parked.marks
                and parked.question_kind is NoQuestionItem.ORDINARY):
            receipt = ItemChange(moment, event, source)
            if not unread_answer_ids(replace(parked, log=(*parked.log, receipt))):
                parked = with_marks(parked, parked.marks - {ItemMark.NEW_ANSWER})
        return parked

    def parking_event(changed: ListItem) -> FieldChange:
        return FieldChange("Updated", {}) if isinstance(changed.schedule, ScheduledSeries) else event

    def follow(_before: ListItem, _after: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        return (ItemChange(moment, note, source),)

    return _change(keeper, identity, edit, parking_event, source, page_action=notice, assigned_to=assigned_to,
                   follow=follow if note else None, action_words=action_words).item


def unread_delivery(item: ListItem) -> bool:
    if item.state != ItemState.DELIVERED or not isinstance(item.unread_since, datetime):
        return False
    for change in reversed(item.log):
        event = change.what
        if list_records.is_change_history(change):
            continue
        if isinstance(event, (MarkedRead, Reopened)) or event in ("Marked read", "Reopened"):
            break
        if isinstance(event, UnparkedForDelivery):
            return True
    return False


def unpark(keeper: staff.StaffId, identity: str, *, source: str,
           notice: PageItemNotice | NoPageRequest = NoPageRequest.ABSENT, action_words: str = "",
           assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED) -> ListEdit:
    """Clear an active parking time and save its notice in the same write."""
    def edit(item: ListItem, moment: datetime) -> ListItem:
        if not parking_active(item.parked_until, moment):
            return item
        _open(item)
        return replace(item, parked_until=NoTimestamp.UNSET)
    return _change(keeper, identity, edit, Unparked(), source, page_action=notice, assigned_to=assigned_to,
                   action_words=action_words)


@dataclass(frozen=True)
class ListCloseCaller:
    member: staff.StaffRow
    all_items: bool


def _archive_unanswered_questions(item: ListItem, moment: datetime, source: str) -> ListItem:
    answered = tuple(question for question in item.questions if question.answer is not None)
    closed = tuple(ItemChange(moment, QuestionClosed(question), source)
                   for question in item.questions if question.answer is None)
    return replace(item, questions=answered, log=(*item.log, *closed))


def _require_question_closer(keeper: staff.StaffId, item: ListItem, prompt: list_exchange.Exchange, caller: ListCloseCaller,
                             members: staff.StaffSnapshot,
                             *, producer_may_close: bool = False) -> None:
    member = caller.member
    if prompt.asker == member.id:
        return
    roles = ["the asker"]
    if producer_may_close:
        if base_kind(member.kind) == "producer" and item.producer == member.id:
            return
        roles.append("the item's producer")
    asker = None if isinstance(prompt.asker, list_exchange.Nate) else members.by_id(prompt.asker)
    if asker is not None and base_kind(asker.kind) == "unit" and isinstance(asker.parent, staff.ReportsTo):
        parent = members.by_id(asker.parent.id)
        if parent is not None and base_kind(parent.kind) == "showrunner":
            if parent.id == member.id:
                return
            roles.append("the asker's parent showrunner")
    closers = ", ".join(roles[:-1]) + " or " + roles[-1] if len(roles) > 1 else roles[0]
    question = ("New question" if producer_may_close and (item.state is ItemState.NEW or working_question_to_nate(keeper, item))
                else "question")
    raise ListError(f"Only {closers} can close this {question}.")


def _closed_item(item: ListItem, moment: datetime, words: str, source: str, schedule: Schedule) -> ListItem:
    if isinstance(schedule, ScheduledSeries):
        return replace(item, schedule=schedule)
    if item.state is ItemState.CLOSED:
        if item.closing_words == words:
            return item
        refusal = ActionChanged if source in PAGE_SOURCES else ListError
        raise refusal("the item is already Closed with different closing words")
    item = _archive_unanswered_questions(item, moment, source)
    return replace(item, state=ItemState.CLOSED, closed=moment, closing_words=words, closed_by=source,
                   parked_until=NoTimestamp.UNSET, schedule=schedule)


type QuestionCloseOnFiling = update_registration.ListQuestionWithdrawal | update_registration.NoListQuestionWithdrawal


def _withdrawal_source(withdrawal: update_registration.ListQuestionWithdrawal, members: staff.StaffSnapshot) -> str:
    if withdrawal.source in (*PAGE_SOURCES, "nate"):
        caller = members.by_id(withdrawal.caller)
        return caller.name if caller is not None else "the List"
    return withdrawal.source


def _withdrawal_predates_reopen(item: ListItem, withdrawal: update_registration.ListQuestionWithdrawal) -> bool:
    return any(isinstance(entry.what, Reopened) and entry.time >= withdrawal.closed_at for entry in item.log)


def _apply_withdrawn_question_close(keeper: staff.StaffId, item: ListItem,
                                    exchanges: tuple[list_exchange.FiledExchange, ...],
                                    withdrawal: update_registration.ListQuestionWithdrawal, members: staff.StaffSnapshot
                                    ) -> ListItem:
    if _withdrawal_predates_reopen(item, withdrawal):
        return item
    prompt = _native_prompt(exchanges)
    if (not same_destination(withdrawal.destination, list_destination.ListDestination(keeper, item.number))
            or item.native_question != NativeQuestionItem(QuestionItemKind.TO_NATE, prompt.source_key)
            or not _is_closed_staff_prompt(prompt)):
        raise ListError("The List withdrawal does not match the filed question.")
    if item.state is ItemState.CLOSED and item.closing_words == withdrawal.words:
        return item
    _require_question_move(item, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED,
                           working_prompt=working_question_to_nate(keeper, item))
    moment = withdrawal.closed_at
    source = _withdrawal_source(withdrawal, members)
    changed = _closed_item(item, moment, withdrawal.words, source, NoSchedule.UNSET)
    changed = _settle_run_confirmations(changed, moment)
    fields: LogFields = {"closing_words": withdrawal.words, **_mark_log_fields(item, changed)}
    if isinstance(withdrawal.closer_name, str):
        fields["closer_name"] = withdrawal.closer_name
    if item.schedule is not NoSchedule.UNSET:
        fields["schedule"] = changed.schedule
    event = ItemChange(moment, FieldChange("Closed", fields), source)
    return replace(changed, updated=max(item.updated, moment), log=(*changed.log, event),
                   unread_since=item.unread_since if unread_answer_ids(item) else NoTimestamp.UNSET)


def _is_closed_staff_prompt(exchange: list_exchange.FiledExchange) -> bool:
    return ((exchange.exchange_id == "initial" or is_refusal_reopening(exchange))
            and native_question_kind(exchange) is QuestionItemKind.TO_NATE
            and exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
            and exchange.answer is list_exchange.QuestionWithoutAnswer.CLOSED)


def _closed_staff_prompt(item: ListItem) -> tuple[list_exchange.FiledExchange, ...]:
    native = question_item_exchanges(item)
    if item.state is not ItemState.CLOSED or not native:
        return ()
    prompt = _native_prompt(native)
    return (prompt,) if _is_closed_staff_prompt(prompt) else ()


def _withdrawal_allows_producer_retry(item: ListItem, withdrawal: update_registration.ListQuestionWithdrawal,
                                     producer: staff.StaffId, members: staff.StaffSnapshot) -> bool:
    """Check the saved close before the producer retries it."""
    if item.closed != withdrawal.closed_at or item.closing_words != withdrawal.words:
        return False
    history = reversed(item.log)
    for entry in history:
        event = entry.what
        if isinstance(event, FieldChange) and event.action == "Closed":
            if (entry.time != withdrawal.closed_at
                    or entry.source not in (withdrawal.source, _withdrawal_source(withdrawal, members))
                    or event.fields.get("closing_words") != withdrawal.words):
                return False
            break
    else:
        return False
    if withdrawal.caller == producer:
        return True
    if withdrawal.from_legacy_withdrawal:
        return False
    if withdrawal.list_state is not update_registration.WithdrawalListState.CHECK_LOG:
        return withdrawal.list_state is update_registration.WithdrawalListState.NEW
    for entry in history:
        event = entry.what
        if isinstance(event, Reopened) or event == "Reopened":
            return True
        if isinstance(event, FieldChange):
            if event.action == "Closed":
                return False
            if "state" in event.fields:
                return event.fields["state"] is ItemState.NEW
    return False


class CloseWithoutRunSkip(Enum):
    ORDINARY = "close without permission to skip an unanswered question's run"


@dataclass(frozen=True)
class SkipScheduledQuestionRun:
    source_key: str


class _StaffQuestionExchangeReading(Protocol):
    @property
    def exchanges(self) -> tuple[list_exchange.Exchange, ...]: ...

    @property
    def conflicting_ids(self) -> frozenset[str]: ...


class _StaffQuestionExchangeReader(Protocol):
    def resolve(self, key: str, links: tuple[()], /) -> _StaffQuestionExchangeReading: ...


def _close_staff_question(keeper: staff.StaffId, identity: str, key: str, words: str, source: str,
                          caller: ListCloseCaller, schedule_scope: ScheduleScope,
                          expected_schedule: ScheduleExpectation | UseCurrentSchedule,
                          save_close: Callable[[CloseWithoutRunSkip | SkipScheduledQuestionRun], ListItem],
                          guarded: frozenset[str]) -> ListItem:
    requested_words = words
    verifier = cast(Callable[[update_registration.QuestionRecord, ZoneInfo, staff.StaffSnapshot,
                             tuple[list_exchange.FiledExchange, ...]], _StaffQuestionExchangeReader],
                    import_module("scripts.review_links.answer_sources").ExchangeVerifier)
    _, owner_text, filename = key.split("/", 2)
    owner = staff_id(owner_text, "question owner")
    store = item_store(keeper)
    with (_linked_change_locks(), update_registration.filed_staff_question_lock(owner, filename),
          lock_exchange_source(key) as locked):
        with store.locked():
            members = staff.snapshot()
            member = members.by_current_session(caller.member.current_session)
            if member is None or member.id != caller.member.id:
                raise ListError("The current session no longer has the same staff row.")
            caller = replace(caller, member=member)
            item = list_records.load(keeper, identity)
            if not open_question_ids(item) <= guarded:
                raise ActionChanged("The open question changed. Try the close again.")
            native = question_item_exchanges(item)
            if item.question_kind is not QuestionItemKind.TO_NATE or not native or _native_prompt(native).source_key != key:
                raise ActionChanged("The source question changed. Try the close again.")
            cached = _native_prompt(native)
            destination = list_destination.ListDestination(keeper, item.number)
            reserved = exchange_reservation(key)
            linked = [row.destination for row in list_records.scan_list_records()
                      if any(exchange.source_key == key for exchange in row.item.filed_exchanges)]
            if (isinstance(reserved, ExchangeDestination) and not same_destination(reserved.destination, destination)
                    or any(not same_destination(link, destination) for link in linked)):
                raise ListError("The source question has a different List destination.")
            # TEMPORARY: removed in List 2973 phase 4
            record = update_registration.read_filed_staff_question(owner, filename, members)
            if not isinstance(record, update_registration.QuestionRecord):
                raise ListError(f"Cannot find one source question for {owner}/{filename}.")
            history = exchange_history(key)
            accepted = verifier(record, user_zone(), members, history).resolve(key, ())
            initial = next((exchange for exchange in accepted.exchanges
                            if exchange.direction is list_exchange.Direction.QUESTION_TO_NATE), None)
            if initial is None:
                if "initial" in accepted.conflicting_ids:
                    raise ListError("The initial answer conflicts with another saved reply. "
                                    + "Ask the List producer to resolve which question the reply answers.")
                raise ListError("The source has no question to Nate. Ask the List producer to check the source link.")
            if initial.exchange_id != cached.exchange_id:
                raise ListError("The source exchange ID differs from the List exchange ID. "
                                + "Ask the List producer to check the linked exchange.")
            if initial.asker != cached.asker:
                raise ListError("The source asker differs from the List asker. "
                                + "Ask the List producer to verify the asker on both records.")
            withdrawal = update_registration.list_question_withdrawal(record)
            previous = None
            if isinstance(withdrawal, update_registration.ListQuestionWithdrawal) and _withdrawal_predates_reopen(item, withdrawal):
                previous = withdrawal
                withdrawal = update_registration.NoListQuestionWithdrawal.ABSENT
            answer = (initial.answer if isinstance(initial.answer, list_exchange.ExchangeAnswer)
                      else cached.updated(initial).answer)
            if history and (saved := _native_prompt(history)).exchange_id == cached.exchange_id:
                if isinstance(saved.answer, list_exchange.ExchangeAnswer):
                    answer = saved.answer
            unanswered = answer is list_exchange.QuestionWithoutAnswer.OPEN
            saved_close = item.state is ItemState.CLOSED and item.closing_words == words
            legacy_withdrawn = (answer is list_exchange.QuestionWithoutAnswer.CLOSED
                                and withdrawal is update_registration.NoListQuestionWithdrawal.ABSENT and not saved_close)
            closed_initial = _closed_staff_prompt(item)
            close_filed = bool(closed_initial and confirmed_exchanges(key, destination, closed_initial))
            receipt_complete = close_filed and not any(
                exchange.exchange_id == cached.exchange_id and _is_closed_staff_prompt(exchange)
                for exchange in _read_pending_exchanges(locked.reservation))
            ordinary_close = (bool(closed_initial) and answer is list_exchange.QuestionWithoutAnswer.CLOSED
                              and withdrawal is update_registration.NoListQuestionWithdrawal.ABSENT)
            producer_may_close = isinstance(answer, list_exchange.QuestionWithoutAnswer) and (
                item.state is not ItemState.CLOSED or (saved_close and close_filed) or (ordinary_close and not receipt_complete)
                or (isinstance(withdrawal, update_registration.ListQuestionWithdrawal)
                    and same_destination(withdrawal.destination, destination)
                    and _withdrawal_allows_producer_retry(item, withdrawal, item.producer, members)))
            _require_question_closer(keeper, item, initial, caller, members, producer_may_close=producer_may_close)
            if isinstance(answer, list_exchange.ExchangeAnswer):
                if item.state is ItemState.CLOSED:
                    raise ListError("The source question has Nate's answer. The saved close conflicts with that answer.")
                projected = _with_filed_exchanges(item, tuple(list_exchange.FiledExchange.from_exchange(exchange)
                                                             for exchange in accepted.exchanges), QuestionFiling.LIVE,
                                                  model=list_settings.read_model(store.folder()))
                _require_question_move(projected, QuestionMove.CLOSE, ItemState.CLOSED,
                                       working_prompt=working_question_to_nate(keeper, projected))
            else:
                _require_question_move(item, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED,
                                       working_prompt=working_question_to_nate(keeper, item))
            if ordinary_close:
                words = item.closing_words
            elif legacy_withdrawn and item.state is ItemState.CLOSED:
                raise ListError("The source question was already withdrawn.")
            filing_close: QuestionCloseOnFiling
            if isinstance(withdrawal, update_registration.ListQuestionWithdrawal):
                words = withdrawal.words
            schedule = _remove_schedule(item.schedule, schedule_scope, expected_schedule, words=words)
            skip_run = isinstance(schedule, ScheduledSeries) and (unanswered or legacy_withdrawn)
            if isinstance(withdrawal, update_registration.ListQuestionWithdrawal):
                filing_close = withdrawal
                if item.state is not ItemState.CLOSED and caller.member.id != withdrawal.caller:
                    filing_close = replace(withdrawal, closer_name=caller.member.name)
            elif (unanswered or legacy_withdrawn and not ordinary_close) and not skip_run:
                moment = now()
                _ = _closed_item(item, moment, words, source, schedule)
                list_state = (update_registration.WithdrawalListState.NEW
                              if item.state is ItemState.NEW or working_question_to_nate(keeper, item)
                              else update_registration.WithdrawalListState.OTHER)
                closer_name = (update_registration.NoCloserName.ABSENT if base_kind(caller.member.kind) == "producer"
                               else caller.member.name)
                filing_close = update_registration.ListQuestionWithdrawal(destination, caller.member.id, source,
                    words, moment, list_state, closer_name=closer_name,
                    from_legacy_withdrawal=legacy_withdrawn and caller.member.id == initial.asker)
                record = update_registration.save_list_question_withdrawal(record, filing_close, replaces=previous)
                if update_registration.list_question_path(record.path):
                    item = _close_conversation(replace(item, question_registration=update_registration.question_metadata(record)))
                if unanswered:
                    accepted = verifier(record, user_zone(), members, history).resolve(key, ())
            else:
                filing_close = withdrawal
            if skip_run:
                changed = item
            else:
                if isinstance(reserved, NextNumber):
                    _save_exchange_reservation(locked.reservation, destination, "linked")
                filed = tuple(list_exchange.FiledExchange.from_exchange(exchange) for exchange in accepted.exchanges)
                _ = _file_locked_exchange_row(locked, store, destination, ExistingExchangeRow(item), filed,
                                              item.title, owner, members,
                                              question_filing=QuestionFiling.LIVE,
                                              unresolved_reply_ids=accepted.conflicting_ids, withdrawal=filing_close, guarded=guarded)
                changed = list_records.load(keeper, identity)
                if unanswered and isinstance(filing_close, update_registration.ListQuestionWithdrawal) and update_registration.list_question_path(record.path):
                    update_registration.record_question_history(update_registration.outstanding_path_for_owner(record.owner),
                                                                [record.item], filing_close.closed_at, withdrawn=True)
        if skip_run:
            return save_close(SkipScheduledQuestionRun(key))
        if isinstance(answer, list_exchange.ExchangeAnswer):
            return save_close(CloseWithoutRunSkip.ORDINARY)
        if changed.closing_words != words or not confirmed_exchanges(key, destination, _closed_staff_prompt(changed)):
            raise ListError("Cannot confirm the source question withdrawal. Repeat the close.")
        _start_followers(keeper, changed)
        reservation = locked.reservation
        notice_pending = isinstance(filing_close, update_registration.ListQuestionWithdrawal) and (
            _question_close_notice_pending(changed, reservation, filing_close, record.asker, members))
    if isinstance(filing_close, update_registration.ListQuestionWithdrawal):
        if update_registration.list_question_path(record.path):
            from scripts.notify import question_pushes
            question_pushes.answer_saved(record.path)
        _notify_question_asker(changed, reservation, filing_close, record.asker, members)
    if requested_words != words and receipt_complete and not notice_pending:
        if ordinary_close or (isinstance(filing_close, update_registration.ListQuestionWithdrawal)
                              and filing_close.from_legacy_withdrawal):
            raise ListError("The source question was already withdrawn.")
        raise ListError("The source question is already withdrawn with different closing words.")
    return changed


def _nate_wrote_on_item(item: ListItem) -> bool:
    if item.questions:
        return True
    for entry in item.log:
        if isinstance(entry.what, MarkedRead) or entry.what == "Marked read":
            continue
        if isinstance(entry.what, QuestionClosed) or is_page_source(entry.source) or entry.source in (
                "nate", IMAGE_ANSWER_SOURCE, CHANGE_VERDICT_SOURCE, TOP_PRIORITY_SOURCE):
            return True
    if item.conversation and any(message.sender is list_exchange.Nate.USER for message in item.conversation.messages):
        return True
    return any(exchange.asker is list_exchange.Nate.USER or
               (exchange.answerer is list_exchange.Nate.USER and isinstance(exchange.answer, list_exchange.ExchangeAnswer))
               for exchange in item.filed_exchanges)


def close_mistaken_report(destination: list_destination.ListDestination, key: str, caller: staff.StaffRow) -> None:
    """Close the requester's untouched report while the investigation owner lock protects its destination."""
    identity = f"L{destination.number}"
    words = "Filed in error"

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if item.requested_by != caller.id:
            raise ListError(f"{identity}: only the requester can remove this filing.")
        if is_question_type(item):
            raise ListError(f"{identity}: you cannot remove a question this way.")
        if item.schedule is not NoSchedule.UNSET or item.state is ItemState.SCHEDULED:
            raise ListError(f"{identity}: you cannot remove a scheduled item this way.")
        reports = list_records.ask_reports(item)
        if len(reports) != 1 or reports[0].evidence_key != key:
            raise ListError(f"{identity}: the List item does not match this investigation.")
        if _nate_wrote_on_item(item):
            raise ListError(f"{identity}: nate wrote on this item.")
        if item.state is ItemState.CLOSED and item.closed_by == caller.name and item.closing_words == words:
            return item
        if item.state is not ItemState.NEW:
            raise ListError(f"{identity}: only a New item can be removed this way.")
        return _closed_item(item, moment, words, caller.name, item.schedule)

    event = FieldChange("Closed", {"closing_words": words, "closer_name": caller.name})
    _ = _change(destination.keeper, identity, edit, event, caller.name, unread=False, question_move=QuestionMove.CLOSE)


@start_notices_after_locks()
def close(keeper: staff.StaffId, identity: str, words: str, *, source: str,
          proposal_change: Callable[[ListItem], ListItem] = lambda item: item,
          guarded: frozenset[str] | None = None,
          notice: PageItemNotice | NoPageRequest = NoPageRequest.ABSENT,
          assigned_to: staff.StaffId | AllItems | ListCloseCaller = AllItems.INCLUDED,
          schedule_scope: ScheduleScope = ScheduleScope.UNSPECIFIED,
          expected_schedule: ScheduleExpectation | UseCurrentSchedule = UseCurrentSchedule.AT_WRITE) -> ListItem:
    validate_closing_words(words)
    validate_log_source(source)
    studio_remove = isinstance(notice, PageItemNotice) and notice.action == "remove"
    if isinstance(assigned_to, ListCloseCaller) and not studio_remove:
        if source in PAGE_SOURCES or list_records.load(keeper, identity).question_kind is QuestionItemKind.TO_NATE:
            source = assigned_to.member.name

    # For you already holds these question locks and the owner lock.
    acquire = guarded is None
    if guarded is None:
        current = list_records.load(keeper, identity)
        if (isinstance(assigned_to, ListCloseCaller) and not studio_remove
                and current.question_kind is QuestionItemKind.TO_NATE):
            _finish_item_answers(keeper, current)
        guarded = open_question_ids(current)

    def save_close(action: CloseWithoutRunSkip | SkipScheduledQuestionRun = CloseWithoutRunSkip.ORDINARY) -> ListItem:
        refusal_prompt = _refusal_prompt(list_records.load(keeper, identity)) if source == PAGE_SOURCE else None
        studio_refusal = refusal_prompt is not None

        def edit(item: ListItem, moment: datetime) -> ListItem:
            if not open_question_ids(item) <= guarded:
                raise ActionChanged("The open question changed. Try the close again.")
            skips_run = isinstance(action, SkipScheduledQuestionRun)
            if studio_refusal and _refusal_prompt(item) != refusal_prompt:
                raise ActionChanged("The refusal question changed. Open the item again.")
            if isinstance(action, SkipScheduledQuestionRun):
                if (item.question_kind is not QuestionItemKind.TO_NATE
                        or item.native_question != NativeQuestionItem(QuestionItemKind.TO_NATE, action.source_key)):
                    raise ActionChanged("The source question changed. Try the close again.")
            if isinstance(item.question_kind, QuestionItemKind):
                if studio_refusal:
                    _require_question_move(item, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED,
                                           working_prompt=working_question_to_nate(keeper, item))
                    schedule = _remove_schedule(item.schedule, schedule_scope, expected_schedule, words=words)
                    closed = _closed_item(item, moment, words, source, schedule)
                    if studio_remove and refusal is None and closed.state is ItemState.CLOSED:
                        closed = with_marks(closed, closed.marks - {ItemMark.NEEDS_ME})
                    return closed
                if studio_remove:
                    raise ListError("You cannot close a question from the Studio.")
                if item.question_kind is QuestionItemKind.FROM_NATE:
                    raise ListError("A question from nate cannot be closed this way.")
                native = question_item_exchanges(item)
                if not native or not isinstance(assigned_to, ListCloseCaller):
                    raise ListError(_QUESTION_CLOSE_REFUSAL)
                prompt = _native_prompt(native)
                _require_question_closer(keeper, item, prompt, assigned_to, staff.snapshot(),
                                         producer_may_close=skips_run and isinstance(
                                             prompt.answer, list_exchange.QuestionWithoutAnswer))
                move = QuestionMove.CLOSE_WITHOUT_ANSWER if skips_run else QuestionMove.CLOSE
                _require_question_move(item, move, ItemState.CLOSED, working_prompt=working_question_to_nate(keeper, item))
                if prompt.answer is list_exchange.QuestionWithoutAnswer.OPEN and not skips_run:
                    raise ActionChanged("The source question changed. Try the close again.")
                if (isinstance(prompt.answer, list_exchange.ExchangeAnswer) and item.state is ItemState.CLOSED
                        and isinstance(item.closed, datetime) and isinstance(prompt.answer.time, datetime)
                        and prompt.answer.time > item.closed):
                    raise ListError("The source question has Nate's answer. The saved close conflicts with that answer.")
            elif isinstance(assigned_to, ListCloseCaller) and not assigned_to.all_items:
                caller = assigned_to.member
                if base_kind(caller.kind) != "producer" or item.producer != caller.id:
                    if base_kind(caller.kind) != "producer":
                        raise ListError("the current session must be a producer")
                    raise ListError(f"{identity} is assigned to another producer. A producer can change only its own items.")
            schedule = _remove_schedule(item.schedule, schedule_scope, expected_schedule, words=words)
            if skips_run and not isinstance(schedule, ScheduledSeries):
                raise ActionChanged("The source question changed. Try the close again.")
            return _closed_item(proposal_change(item), moment, words, source, schedule)

        def close_event(changed: ListItem) -> FieldChange:
            if changed.state is not ItemState.CLOSED:
                return FieldChange("Updated", {})
            fields: LogFields = {"closing_words": words}
            if isinstance(assigned_to, ListCloseCaller) and base_kind(assigned_to.member.kind) != "producer":
                fields["closer_name"] = assigned_to.member.name
            return FieldChange("Closed", fields)

        access = AllItems.INCLUDED if isinstance(assigned_to, ListCloseCaller) else assigned_to
        with _studio_refusal(keeper, identity, studio_refusal, close_moved=True,
                             allow_unreadable=studio_remove) as refusal:
            result = _change(keeper, identity, edit, close_event, source, unread=False, page_action=notice,
                             assigned_to=access, question_move=(QuestionMove.CLOSE_WITHOUT_ANSWER if studio_refusal
                                 else QuestionMove.CLOSE), refusal=refusal,
                             closer=(assigned_to.member.name if isinstance(assigned_to, ListCloseCaller) and not studio_remove
                                     else ""))
        return _record_decision(result).item

    with _question_locks(item_store(keeper).path(identity), guarded) if acquire and guarded else nullcontext():
        if isinstance(assigned_to, ListCloseCaller) and not studio_remove:
            current = list_records.load(keeper, identity)
            native = question_item_exchanges(current)
            if current.question_kind is QuestionItemKind.TO_NATE and native:
                prompt = _native_prompt(native)
                if isinstance(prompt.answer, list_exchange.QuestionWithoutAnswer):
                    try:
                        return _close_staff_question(keeper, identity, prompt.source_key, words, source, assigned_to,
                                                     schedule_scope, expected_schedule, save_close, guarded)
                    except update_registration.RegistrationFailure as error:
                        raise ListError(str(error)) from error
        return save_close()


def prepare_efficiency_item(keeper: staff.StaffId, owner: staff.StaffId, report: ListReport,
                            details: new_records.EfficiencyDetails, history: tuple[list_exchange.FiledExchange, ...]
                            ) -> tuple[str, record_store.RecordText, Callable[[], None]]:
    """Prepare the item during the stop. Allocate its number only after the backup."""
    store = item_store(keeper)
    route = report_route(owner, staff.snapshot())
    with store.locked():
        number = store.next_number()
    changes: ItemChanges = {"state": ItemState.NEW, "producer": route.producer, "unit": route.unit,
                            "item_type": ItemType.PROPOSAL, "tags": (EFFICIENCY_TAG,)}
    item = _new_item(number, " ".join(report.words.split()), owner or UnassignedOwner.NOT_RECORDED,
                     keeper, "efficiency ledger", changes, reviews=(report.evidence_key,))
    item = replace(item, report=report, record_details={report.evidence_key: details}, filed_exchanges=history)
    encoded = _item_record(item)

    def save() -> None:
        with store.locked():
            _reserve_number(store, number)
            store.write(item.id, encoded.fields, encoded.body)

    return item.id, encoded, save


def save_proposal(keeper: staff.StaffId, identity: str, change: Callable[[ListItem], ListItem], *,
                  in_move: bool = False) -> None:
    """Merge one proposal with the current item. Keep the original encoding of all other fields."""
    store = item_store(keeper)
    with _item_question_lock(store, identity, finish_answers=False), store.locked():
        stored = store.read(identity)
        item = list_records.read_item(store, identity, stored.fields, stored.body)
        changed = change(item)
        if changed == item:
            return
        encoded = _item_record(changed).fields
        for name in ("report", "later_reports", "record_details", "filed_exchanges"):
            if getattr(item, name) != getattr(changed, name):
                if name in encoded:
                    stored.fields[name] = encoded[name]
                else:
                    _ = stored.fields.pop(name, None)
        if in_move:
            # The stop backs up the item. The new file stamp invalidates the projection and the handoff index.
            store.write(identity, stored.fields, stored.body)
        else:
            _publish_item(store, changed, stored)


def _record_decision(edit: ListEdit) -> ListEdit:
    """Write a close of an efficiency or proposal item as a decline, and a new owner as an approval.

    The List write is saved first. A failed record write leaves the item as saved and prints a warning.
    """
    if not isinstance(edit, SavedEdit):
        return edit
    if edit.item.state is ItemState.CLOSED and edit.before.state is not ItemState.CLOSED:
        decision = ListDecision.DECLINED
    elif edit.item.state is not ItemState.CLOSED and edit.item.owner != edit.before.owner:
        decision = ListDecision.APPROVED
    else:
        return edit
    for report in list_records.item_reports(edit.item):
        if report.kind is ReportKind.PROPOSAL and list_settings.is_moved(list_settings.Family.PROPOSALS):
            continue
        if report.kind is ReportKind.EFFICIENCY and list_settings.is_moved(list_settings.Family.EFFICIENCY):
            continue
        if report.kind not in DECISION_REPORTS:
            continue
        record = cast(Callable[[ListItem, ListDecision], None], import_module(DECISION_ITEMS).record_decision)
        try:
            record(replace(edit.item, report=report, later_reports=()), decision)
        except (OSError, ValueError) as error:
            print(f"L{edit.item.number}: the {report.kind.value.lower()} record keeps no {decision.value}: {error}",
                  file=sys.stderr)
    return edit


def _other_open_change(item: ListItem, kind: ReportKind, evidence_key: str) -> bool:
    from scripts.production import change_review, item_changes
    for key, cells in item_changes.item_rows(item):
        if kind in (ReportKind.CHANGE, ReportKind.VALIDATION) and key == evidence_key:
            continue
        if cells.get("Verdict") == change_review.WITHDRAWN:
            continue
        if change_review.current_verdict(cells).kind in (change_review.ChangeVerdictKind.NONE,
                                                        change_review.ChangeVerdictKind.NOT_WORKS):
            return True
    return False


def prepare_report_closure(kind: ReportKind, evidence_key: str, *, source: str) -> Callable[[str], None]:
    """Check the List before preparing to close the open items for a report."""
    destinations = tuple(entry.destination for entry in list_records.scan_list_records()
                         if entry.item.state is not ItemState.CLOSED
                         and any(report.kind is kind and report.evidence_key == evidence_key
                                 for report in list_records.item_reports(entry.item)))

    @start_notices_after_locks()
    def close_items(words: str) -> None:
        for destination in destinations:
            identity = f"L{destination.number}"
            moved = _changes_moved()
            with record_store.list_destination_lock() if moved else nullcontext():
                if moved:
                    item = list_records.load(destination.keeper, identity)
                    if not has_report(item, kind, evidence_key) or _other_open_change(item, kind, evidence_key):
                        continue
                _ = close(destination.keeper, identity, words, source=source)

    return close_items


def close_reports(kind: ReportKind, evidence_key: str, words: str, *, source: str) -> None:
    """Close each open List item that holds this report."""
    prepare_report_closure(kind, evidence_key, source=source)(words)


def _reopened_item(item: ListItem) -> ListItem:
    """Restore the conversation and clear the closing data and parking time."""
    if item.conversation is not None:
        from scripts.production import item_changes
        # The close gives each open change its verdict. The question on the change ended then.
        ended = item_changes.ended_questions(item)
        conversation = replace(item.conversation, cancelled=item.conversation.cancelled | ended)
        turn = conversation.next_turn(reopen=True)
        if ended and turn is list_exchange.ConversationTurn.NATE:
            turn = list_exchange.ConversationTurn.CLOSED
        item = replace(item, conversation=replace(conversation, turn=turn))
    return replace(item, closed=NoTimestamp.UNSET, closing_words="", closed_by="", parked_until=NoTimestamp.UNSET)


def reopen(keeper: staff.StaffId, identity: str, *, source: str,
           assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED) -> ListItem:
    def edit(item: ListItem, _: datetime) -> ListItem:
        if item.state != ItemState.CLOSED:
            return item
        native = question_item_exchanges(item)
        answered = item.question_kind is QuestionItemKind.TO_NATE and (
            any(question.answer is not None for question in item.questions)
            or any(isinstance(exchange.answer, list_exchange.ExchangeAnswer)
                   and (exchange.source is list_exchange.Source.LIST or exchange in native)
                   for exchange in item.filed_exchanges))
        state = ItemState.ANSWERED if answered else ItemState.NEW
        kind = item_type(item)
        if (kind is ItemType.TASK or kind is ItemType.SCHEDULED) and _new_model(keeper):
            fields = _task_start(keeper, kind, item.owner, {"blocked_by": item.blocked_by}, reopening=True)
            item = _with_item_changes(item, fields)
            state = item.state
        item = _reopened_item(item)
        if not answered and item.question_kind is QuestionItemKind.TO_NATE and _new_model(keeper):
            state = ItemState.WORKING
            if waits_for_nate_answer(item):
                item = with_marks(item, item.marks | {ItemMark.NEEDS_ME})
        return replace(item, state=state)
    return _change(keeper, identity, edit, Reopened(), source, assigned_to=assigned_to,
                   question_move=QuestionMove.REOPEN).item


# List 1103: each owner has one queue in one order. queue_order keeps the order; the item keeps its state.
_QUEUE_FROM = frozenset({ItemState.NEW, ItemState.QUEUED, ItemState.WORKING})


def _queue_owner(item: ListItem) -> staff.StaffId:
    if isinstance(item.owner, UnassignedOwner):
        raise ActionChanged(f"{item.id} has no owner. Set the owner first.")
    return item.owner


def _require_question_model(keeper: staff.StaffId) -> None:
    if list_settings.read_model(list_records.folder(keeper)) is not list_settings.Model.NEW:
        raise ListError("This List does not use the new question workflow.")


def _ask_agent_question(keeper: staff.StaffId, identity: str, caller: staff.StaffRow, words: str,
                        subject: list_records.WaitingWork | list_records.ContinuingWork | list_records.FoundWork,
                        request: str) -> list_records.AgentQuestion:
    def edit(item: ListItem, moment: datetime) -> ListItem:
        _require_question_model(keeper)
        worker = (isinstance(subject, list_records.FoundWork) and base_kind(caller.kind) == "worker"
                  and isinstance(caller.parent, staff.ReportsTo) and caller.parent.id == item.owner)
        if caller.id not in (item.owner, item.producer) and not worker:
            raise ListError(f"{caller.name} cannot ask this question on {identity}.")
        _ = _queue_owner(item)
        if isinstance(subject, list_records.FoundWork):
            require_title_limit(subject.title)
        new = list_records.AgentQuestion(f"W{len(item.agent_questions) + 1}", request, caller.id, words, moment, subject)
        return list_questions.ask(item, new)

    result = _change(keeper, identity, edit, lambda row: list_records.AgentQuestionAsked(row.agent_questions[-1]),
                     caller.name)
    return next(q for q in result.item.agent_questions if q.request == request)


def ask_question(keeper: staff.StaffId, identity: str, caller: staff.StaffRow, words: str, *,
                 waits: bool, request: str) -> list_records.AgentQuestion:
    subject = list_records.WaitingWork() if waits else list_records.ContinuingWork()
    return _ask_agent_question(keeper, identity, caller, words, subject, request)


def found_work(keeper: staff.StaffId, identity: str, caller: staff.StaffRow, subject: list_records.FoundWork, *,
               request: str) -> list_records.AgentQuestion:
    return _ask_agent_question(keeper, identity, caller, subject.words, subject, request)


def withdraw_question(keeper: staff.StaffId, identity: str, caller: staff.StaffRow, question_id: str,
                      reason: str) -> ListItem:
    def edit(item: ListItem, moment: datetime) -> ListItem:
        _require_question_model(keeper)
        q = list_questions.question(item, question_id)
        if caller.id not in (q.asker, item.owner, item.producer):
            raise ListError("Only the asker, owner or producer can withdraw this question.")
        return list_questions.withdraw(item, question_id, moment, reason)

    return _change(keeper, identity, edit,
                   lambda row: list_records.AgentQuestionWithdrawn(list_questions.question(row, question_id)),
                   caller.name, unread=False).item


class _AllocateFoundWork(PageRequest):
    """Hold the number allocation lock while the answer creates a second item."""


def _place_in_queue(owner: staff.StaffId, identity: str, *, top: bool, repeat: bool) -> None:
    order = queue_order.read(owner)
    if not repeat or identity not in order:
        queue_order.write(owner, queue_order.placed(order, identity, top=top))


def _start_fields(changes: ItemChanges, *, reset_eta: bool) -> ItemChanges:
    fields: ItemChanges = {**changes, "state": ItemState.WORKING}
    if reset_eta:
        fields["eta"] = EtaStatus.NO_ETA_YET
    return fields


@dataclass(frozen=True)
class _FoundAnswer:
    choice: list_records.FoundWorkAnswer
    words: str
    request: str
    number: int | NextNumber = NextNumber.AVAILABLE


def _found_claim(keeper: staff.StaffId, identity: str, question_id: str) -> Path:
    return folder(keeper) / f".found-work-{identity}-{question_id}"


def _finish_found_answer(keeper: staff.StaffId, identity: str, question_id: str) -> None:
    claim = _found_claim(keeper, identity, question_id)
    try:
        text = claim.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    match cast(object, json.loads(text)):
        case {"number": int(number), "choice": str(choice), "words": str(words), "request": str(request)} if (
                type(number) is int and number > 0 and choice in ("start", "queue")):
            answer = list_records.FoundWorkAnswer(choice)
            saved = _FoundAnswer(answer, words, request_id(request), number)
        case _:
            raise ListError(f"Check the reservation for {identity}.")
    _ = _save_answer(keeper, identity, question_id, answer, words, request, saved)


def _finish_item_answers(keeper: staff.StaffId, item: ListItem) -> None:
    for q in list_questions.open_questions(item):
        if isinstance(q.subject, list_records.FoundWork):
            _finish_found_answer(keeper, item.id, q.question_id)


class FoundClaimConflict(ListError):
    """A pending answer conflicts with the edit."""

    def __init__(self, row: ScannedListRow) -> None:
        super().__init__(f"Retry the change after the saved answer for {row.item.id}.")
        self.row: ScannedListRow = row


def save_with_answer_recovery[T](save: Callable[[], T]) -> T:
    """Finish a conflicting answer outside all lock scopes and retry the save once."""
    try:
        return save()
    except FoundClaimConflict as conflict:
        if after_locks.scope_open():
            raise
        recover_item_answers(conflict.row)
    return save()


def _check_found_claims(keeper: staff.StaffId, item: ListItem) -> None:
    """Refuse a concurrent change if an answer stopped after the first check."""
    for q in list_questions.open_questions(item):
        if isinstance(q.subject, list_records.FoundWork) and _found_claim(keeper, item.id, q.question_id).exists():
            raise FoundClaimConflict(ScannedListRow(keeper, item))


def recover_item_answers(row: ScannedListRow) -> None:
    """Finish saved answers on one item before the question save takes its locks."""
    _finish_item_answers(row.keeper, row.item)


def recover_found_answers() -> None:
    """Finish saved answers before the server selects pending messages."""
    def claims(keeper: staff.StaffId) -> list[tuple[staff.StaffId, Path]]:
        return [(keeper, path) for path in folder(keeper).glob(".found-work-L*-W*")]

    for keeper, path in _display_list_folders(claims):
        match = re.fullmatch(r"\.found-work-(L[1-9][0-9]*)-(W[1-9][0-9]*)", path.name)
        if match:
            try:
                _finish_found_answer(keeper, match[1], match[2])
            except Exception as error:
                print(f"List answer recovery {path}: {error}", file=sys.stderr)


def _found_child(keeper: staff.StaffId, item: ListItem, q: list_records.AgentQuestion,
                 saved: _FoundAnswer) -> ListItem:
    """Keep the reservation until the parent records the answer."""
    store = item_store(keeper)
    claim = _found_claim(keeper, item.id, q.question_id)
    number = saved.number if isinstance(saved.number, int) else store.next_number()
    subject = q.subject
    if not isinstance(subject, list_records.FoundWork):
        raise ListError("This question needs words only.")
    source = f"Found work on {item.id} {q.question_id}"
    if isinstance(saved.number, int) and store.path(f"L{number}").exists():
        child = list_records.load(keeper, f"L{number}")
        if not child.log or child.log[0].source != source:
            raise ListError(f"Check the item for {item.id} at L{number}.")
        return child
    fields: ItemChanges = {"item_type": subject.item_type, "done_when": subject.done_when,
                           "description": subject.words, "latest_status": source + ".",
                           "related_to": (item.number,), "producer": item.producer,
                           "state": ItemState.QUEUED}
    if saved.choice is list_records.FoundWorkAnswer.START:
        fields = _start_fields(fields, reset_eta=True)
    child = _new_item(number, subject.title, _queue_owner(item), keeper, source, fields)
    model = list_settings.read_model(store.folder())
    if model is list_settings.Model.NEW:
        child = step_events.created(child)
    design = list_design.new_item_design(subject.item_type, list_design.MockupChoice.FIRST, model)
    if isinstance(design, list_records.Design):
        child = _with_initial_design(child, design)
    _require_active_producers((item.producer,), staff.authority_snapshot())
    if saved.number is NextNumber.AVAILABLE:
        if claim.exists():
            raise ListError(f"Retry the saved answer for {item.id}.")
        _reserve_number(store, number)
        data = {"number": number, "choice": saved.choice.value, "words": saved.words, "request": saved.request}
        write_text_atomic(claim, json.dumps(data) + "\n", new_file_mode=0o600)
    _save(store, child)
    return child


def answer_request(item: ListItem, question_id: str) -> str:
    """Use the saved request for delivery after a page reload."""
    status = list_questions.question(item, question_id).status
    if isinstance(status, list_records.AgentQuestionAnswer):
        words = json.dumps([question_id, status.answer.value, status.words])
        for entry in reversed(item.log):
            receipt = entry.what
            if isinstance(receipt, PageRequest) and receipt.action == "answer-question" and receipt.words == words:
                return receipt.request.removeprefix("answer-question/")
    raise ListError(f"Check the saved answer for {item.id}.")


def answer_question(keeper: staff.StaffId, identity: str, question_id: str,
                    answer: list_records.FoundWorkAnswer | list_records.WordsOnly, words: str, request: str) -> ListItem:
    _finish_item_answers(keeper, list_records.load(keeper, identity))
    return _save_answer(keeper, identity, question_id, answer, words, request, NextNumber.AVAILABLE)


def _save_answer(keeper: staff.StaffId, identity: str, question_id: str,
                 answer: list_records.FoundWorkAnswer | list_records.WordsOnly, words: str, request: str,
                 reserved: _FoundAnswer | NextNumber) -> ListItem:
    choices = list_records.FoundWorkAnswer
    creates = answer in (choices.START, choices.QUEUE)
    page = _AllocateFoundWork if creates else PageRequest
    receipt = page("answer-question/" + request_id(request), "answer-question",
                   json.dumps([question_id, answer.value, words]))
    initial = list_records.load(keeper, identity)
    original = list_questions.question(initial, question_id)
    claim = _found_claim(keeper, initial.id, original.question_id)
    status = original.status
    if isinstance(status, list_records.AgentQuestionAnswer):
        if isinstance(status.number, int):
            if (status.answer != answer or (words and words != status.words)
                    or (isinstance(reserved, _FoundAnswer) and reserved.number != status.number)):
                raise ActionChanged(f"This question already has an answer. See L{status.number}.")
            claim.unlink(missing_ok=True)
            return initial
        if isinstance(answer, list_records.FoundWorkAnswer) and status.answer == answer and not words:
            return initial
    owner = initial.owner
    message = ""

    def edit(item: ListItem, moment: datetime) -> ListItem:
        nonlocal message
        q = list_questions.question(item, question_id)
        if request in _page_requests(item):
            raise ListError("This request already has a different action.")
        if _queue_owner(item) != owner and answer is choices.QUEUE:
            raise ActionChanged("The owner changed. Open the item again.")
        number = list_records.NoNewItem.ABSENT
        message = f"{identity} {question_id}: {q.words}"
        if isinstance(q.status, list_records.AgentQuestionOpen) and isinstance(q.subject, list_records.FoundWork):
            if not isinstance(answer, list_records.FoundWorkAnswer):
                raise ListError("Choose a found work answer.")
            message += f"\n{answer.label}: {q.subject.title}"
            if creates:
                saved = reserved if isinstance(reserved, _FoundAnswer) else _FoundAnswer(answer, words, request)
                child = _found_child(keeper, item, q, saved)
                number = child.number
                message += f" ({child.id})"
                if answer is choices.START:
                    message += "\n" + start_words(keeper, child)
                elif child.state is ItemState.QUEUED and child.owner == owner:
                    _place_in_queue(_queue_owner(child), child.id, top=False, repeat=True)
            elif answer is choices.ADD:
                message += f"\nDo this work in {identity}."
                if item.state is ItemState.DELIVERED:
                    item = _start_working(item, moment, PAGE_SOURCE)
        if words:
            message += f"\nnate: {words}"
        return list_questions.answer(item, question_id, list_records.AgentQuestionAnswer(moment, words, answer, number))

    def notify(before: ListItem, after: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        notice = PageFeedback(request, message, action="action-words", recipient=_queue_owner(after),
                              form_words=words or message, origin=PageNoticeOrigin.STUDIO, carries_action_words=True)
        _ = previous_page_request(before, notice.key())
        return (ItemChange(moment, notice, PAGE_SOURCE),)

    with queue_order.locked(owner) if answer is choices.QUEUE and not isinstance(owner, UnassignedOwner) else nullcontext():
        result = _change(keeper, identity, edit,
                         lambda row: list_records.AgentQuestionAnswered(list_questions.question(row, question_id)),
                         PAGE_SOURCE, unread=False, page_action=receipt, follow=notify)
    if creates:
        claim.unlink(missing_ok=True)
    return result.item


def _design_event(item: ListItem) -> FieldChange:
    return FieldChange("Updated", {"design": item.design})


def _owner_design(keeper: staff.StaffId, identity: str, owner: staff.StaffId,
                  transition: Callable[[ListItem, datetime], ListItem]) -> ListItem:
    def edit(item: ListItem, moment: datetime) -> ListItem:
        if isinstance(item.owner, UnassignedOwner) or item.owner != owner:
            raise ListError(f"Only the owner can take {identity}. The design is {list_design.value(item)}.")
        return transition(item, moment)

    return _change(keeper, identity, edit, _design_event, owner, unread=False).item


def take_design(keeper: staff.StaffId, identity: str, owner: staff.StaffId, run: str) -> ListItem:
    return _owner_design(keeper, identity, owner, lambda item, moment: list_design.take(item, run, moment))


def restart_design(keeper: staff.StaffId, identity: str, owner: staff.StaffId, ended: str, run: str) -> ListItem:
    return _owner_design(keeper, identity, owner, lambda item, moment: list_design.restart(item, ended, run, moment))


def finish_design(keeper: staff.StaffId, identity: str, run: str) -> bool:
    result = _change(keeper, identity, lambda item, _: list_design.finish(item, run),
                     _design_event, "design-ready", unread=False)
    return isinstance(result, SavedEdit) and isinstance(result.item.design, list_records.DesignReady)


def link_document(keeper: staff.StaffId, identity: str, document: str, run: str) -> ListItem:
    """Save the Plan document and the design in one List update."""
    design_changed = False

    def edit(item: ListItem, _: datetime) -> ListItem:
        nonlocal design_changed
        finished = list_design.finish(item, run)
        design_changed = finished.design != item.design
        plan = {**item.record_details.get("plan", {}), "document": document}
        return replace(finished, record_details={**item.record_details, "plan": plan})

    def event(item: ListItem) -> FieldChange:
        if design_changed:
            return _design_event(item)
        # Updated needs a field. Record the work period that received the link.
        return FieldChange("Updated", {"working_count": item.working_count})

    return _change(keeper, identity, edit, event, "design-ready", unread=False, keep_unread=True).item


def choose_mockup(keeper: staff.StaffId, identity: str, choice: list_design.MockupChoice, request: str) -> ListItem:
    page = PageRequest(request_id(request), "choose-mockup", choice.value)
    return _change(keeper, identity, lambda item, _: list_design.choose_mockup(item, choice),
                   _design_event, PAGE_SOURCE, unread=False, page_action=page).item


QUEUE_BUTTON_TYPES = list_workflows.QUEUE_BUTTON_TYPES


def allows_work_buttons(keeper: staff.StaffId, item: ListItem | ListSummary) -> bool:
    return (item_type(item) in QUEUE_BUTTON_TYPES
            and list_settings.read_model(list_records.folder(keeper)) is list_settings.Model.NEW)


def _work_button_error(item: ListItem) -> ActionChanged:
    return ActionChanged(f"Work on now and Add to queue are unavailable for {item.id} with this type or model.")


def _require_work_buttons(keeper: staff.StaffId, item: ListItem) -> None:
    if not allows_work_buttons(keeper, item):
        raise _work_button_error(item)


def _require_work_type(item: ListItem) -> None:
    if item_type(item) not in QUEUE_BUTTON_TYPES:
        _open(item)
        raise _work_button_error(item)


def start_words(keeper: staff.StaffId, item: ListItem) -> str:
    words = f"Studio: nate started item {item.number} from your queue."
    if item.eta is EtaStatus.NO_ETA_YET:
        words += f" No ETA yet. Give it an ETA: `{start_eta_command(keeper, item.id)}`."
    return words


def priority_start_key(request: str) -> str:
    """Keep the notice for the owner separate from the words for the producer."""
    return "top-start-" + request


def has_priority_start(item: ListItem, request: str) -> bool:
    return isinstance(action_words_notice(item, priority_start_key(request)), PageFeedback)


def work_on_now(keeper: staff.StaffId, identity: str, request: str, *,
                check: Callable[[ListItem], None] = _require_work_type) -> ListItem:
    page = PageRequest(request_id(request), "work-on-now", "Work on now")
    return start_item(keeper, identity, {}, source=PAGE_SOURCE, page=page, check=check)


def queue_item(keeper: staff.StaffId, identity: str, *, top: bool, source: str,
               page: PageRequest | NoPageRequest = NoPageRequest.ABSENT) -> ListItem:
    """Place the item once for each page request. A command can change its place."""
    current = list_records.load(keeper, identity)
    _finish_item_answers(keeper, current)
    adds = isinstance(page, PageRequest) and page.action == "add-to-queue"
    moves = isinstance(page, PageRequest) and not adds
    if isinstance(page, PageRequest) and adds:
        # The receipt keeps the first owner so a retry cannot change another queue.
        saved = _page_requests(current).get(page.request)
        if isinstance(saved, PageRequest) and saved.action == "add-to-queue":
            page = replace(page, form_words=saved.form_words)
            _ = previous_page_request(current, page)
            if current.state is not ItemState.QUEUED or current.owner != saved.form_words:
                return current
        else:
            page = replace(page, form_words=_queue_owner(current))
    owner = _queue_owner(current)

    def edit(item: ListItem, _: datetime) -> ListItem:
        _open(item)
        if adds:
            _require_work_buttons(keeper, item)
            if item.state is not ItemState.NEW:
                raise ActionChanged(f"Only a New item can go to the queue here. {identity} is {item.state}.")
        if item.state not in _QUEUE_FROM:
            raise ActionChanged(f"Only a New, Queued or Working item can go to a queue. {item.id} is {item.state}.")
        if _queue_owner(item) != owner:
            raise ActionChanged(f"The owner of {item.id} changed. Try again.")
        # The List checks the request before this edit. Save the order before the receipt.
        if moves:
            _place_in_queue(owner, identity, top=top, repeat=False)
        return replace(item, state=ItemState.QUEUED, work_group="")

    with queue_order.locked(owner):
        result = _change(keeper, identity, edit, lambda item: FieldChange("Updated", {"state": item.state}), source,
                         unread=False, page_action=page)
        queued = result.item
        retry = adds and isinstance(result, UnchangedEdit)
        if not moves and (not retry or queued.state is ItemState.QUEUED and queued.owner == owner):
            _place_in_queue(owner, identity, top=top, repeat=retry)
    return queued


class QueueRowEnd(Enum):
    """How an owner ends a row of its unit queue."""

    OPENED = "the owner opened the work"
    REMOVED = "the owner removed the entry"


QUEUE_ROW_REMOVED = "Removed with /unit:queue clear"


def queue_row_ended(item: ListItem, row: str) -> bool:
    done = list_records.QueueDone(row)
    return any(entry.what == done for entry in reversed(item.log))


def end_queue_row(keeper: staff.StaffId, identity: str, row: str, end: QueueRowEnd, *, owner: staff.StaffId,
                  made: bool, source: str) -> ListItem:
    """Save the Queue done entry and the item change in one write."""
    def edit(item: ListItem, moment: datetime) -> ListItem:
        if item.owner != owner:
            return item
        if end is QueueRowEnd.OPENED and item.state is ItemState.QUEUED:
            return _start_item(keeper, item, {"state": ItemState.WORKING, "eta": working_eta(item.eta)})
        if end is QueueRowEnd.REMOVED and made and item.state in (ItemState.NEW, ItemState.QUEUED):
            return _closed_item(item, moment, QUEUE_ROW_REMOVED, source, NoSchedule.UNSET)
        return item

    # The write of a Task takes the queue lock itself, so do not hold that lock here.
    ended = _change(keeper, identity, edit, list_records.QueueDone(row), source, unread=False,
                    question_move=QuestionMove.CLOSE if end is QueueRowEnd.REMOVED else QuestionMove.OTHER).item
    # A retry repairs the order if the first call stopped after the item write.
    if ended.owner == owner and ended.state is not ItemState.QUEUED:
        _leave_queue(keeper, ended)
    return ended


def _remove_queue_place(owner: staff.StaffId, identity: str) -> None:
    """Remove the item while the caller holds the queue lock."""
    order = queue_order.read(owner)
    if identity in order:
        queue_order.write(owner, tuple(entry for entry in order if entry != identity))


class TargetKeeper(Enum):
    SAME_AS_DRAGGED_ITEM = "the keeper of the item that moves"


def move_before(keeper: staff.StaffId, identity: str, target: str, *,
                target_keeper: staff.StaffId | TargetKeeper = TargetKeeper.SAME_AS_DRAGGED_ITEM,
                request: PageRequest | NoPageRequest = NoPageRequest.ABSENT) -> None:
    """Move a Queued item to just before another Queued item of the same owner."""
    item = list_records.load(keeper, identity)
    owner = _queue_owner(item)

    def move(current: ListItem) -> ListItem:
        folder_owner = keeper if target_keeper is TargetKeeper.SAME_AS_DRAGGED_ITEM else target_keeper
        for row in (current, list_records.load(folder_owner, target)):
            if row.state is not ItemState.QUEUED or _queue_owner(row) != owner:
                raise ActionChanged(f"Both items must be Queued for {owner}. {row.id} is {row.state} for {row.owner}.")
        queue_order.write(owner, queue_order.before(queue_order.read(owner), identity, target))
        return current

    with queue_order.locked(owner):
        if isinstance(request, PageRequest):
            _ = _change(keeper, identity, lambda current, _: move(current), request, PAGE_SOURCE,
                        unread=False, page_action=request)
        else:
            _ = move(item)


class StartItemChanged(Exception):
    """The owner must read the work again before a take."""


class StartExpectation(Enum):
    CURRENT = "start the current item"


def _start_item(keeper: staff.StaffId, item: ListItem, fields: ItemChanges) -> ListItem:
    _open(item)
    if item.state not in _QUEUE_FROM:
        raise ListError(f"Only a New, Queued or Working item can start. {item.id} is {item.state}.")
    changed = _with_item_changes(item, fields)
    changed = _settle_task(keeper, item, changed, requested=fields)
    _require_model_state(item.state, changed, fields)
    validate_item(changed)
    return changed


def start_item(keeper: staff.StaffId, identity: str, changes: ItemChanges, *, source: str,
               page: PageRequest | NoPageRequest = NoPageRequest.ABSENT,
               expected: ListItem | StartExpectation = StartExpectation.CURRENT,
               check: Callable[[ListItem], None] = lambda _: None) -> ListItem:
    """Start work with the ETA and work group. A take must match the item, and the check runs, under the lock."""
    fields: ItemChanges = {}

    def edit(item: ListItem, _: datetime) -> ListItem:
        if isinstance(expected, ListItem) and (
                item != expected or schedule_fields(item.schedule) != schedule_fields(expected.schedule)):
            raise StartItemChanged
        check(item)
        _open(item)
        if isinstance(page, PageRequest):
            if not _new_model(keeper):
                raise _work_button_error(item)
            if item.state not in (ItemState.NEW, ItemState.QUEUED):
                raise ActionChanged(f"Only a New or Queued item can start here. {identity} is {item.state}.")
            if isinstance(item.owner, UnassignedOwner):
                raise ActionChanged(f"{identity} has no owner. Set the owner first.")
            item = with_marks(item, followers.wait_marks(item.marks - {ItemMark.PAUSED}, waits=False))
        if working_question_to_nate(keeper, item):
            raise ListError("You cannot set a question's state directly.")
        task = item_type(item) is ItemType.TASK and _new_model(keeper)
        reset = isinstance(expected, ListItem) or source == PAGE_SOURCE or (task and "eta" not in changes)
        fields.update(_start_fields(changes, reset_eta=reset and isinstance(item.eta, EtaStatus)))
        return _start_item(keeper, item, fields)

    def start_notice(before: ListItem, after: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        assert isinstance(page, PageRequest)
        words = start_words(keeper, after)
        notice = PageFeedback(page.request + "-words", words, action="action-words", form_words=words,
                              recipient=_queue_owner(after), origin=PageNoticeOrigin.STUDIO)
        _ = previous_page_request(before, notice.key())
        return (ItemChange(moment, notice, PAGE_SOURCE),)

    result = _change(keeper, identity, edit, lambda _: FieldChange("Updated", {**fields}), source,
                     page_action=page, follow=start_notice if isinstance(page, PageRequest) else None)
    started = result.item
    if isinstance(owner := started.owner, UnassignedOwner) or started.state is not ItemState.WORKING:
        return started
    if isinstance(page, PageRequest) and isinstance(result, UnchangedEdit):
        notice = action_words_notice(started, page.request)
        if not isinstance(notice, PageFeedback) or notice.recipient != owner:
            return started
    if not (item_type(started) is ItemType.TASK and _new_model(keeper)):
        _leave_queue(keeper, started)
    return started


def _leave_queue(keeper: staff.StaffId, started: ListItem) -> None:
    owner = _queue_owner(started)
    with queue_order.locked(owner):
        current = list_records.load(keeper, started.id)
        if current.owner != owner or current.state is not started.state:
            return
        _remove_queue_place(owner, started.id)


@dataclass(frozen=True)
class QueueRow[QueueEntry: (ListItem, ListSummary)]:
    """One item of an owner's queue read: its part, its place in the Queued part and its mark."""

    item: QueueEntry
    part: ItemState
    place: int | None
    mark: str | None
    top: bool


def owner_queue[QueueEntry: (ListItem, ListSummary)](
    owner: staff.StaffId, items: Iterable[QueueEntry], members: staff.StaffSnapshot,
) -> tuple[QueueRow[QueueEntry], ...]:
    """Read the owner's Working, Queued and New items in that order (List 1103).

    A Question item has no work, so the queue and its counts leave it out (the List producer, 12-01).
    """
    mine = {item.id: item for item in items if item.owner == owner and item_type(item) is not ItemType.QUESTION}
    order = {identity: index for index, identity in enumerate(queue_order.read(owner))}

    def top(item: QueueEntry) -> bool:
        producer = members.by_id(item.producer)
        return producer is not None and isinstance(producer.top_item, staff.TopItem) and producer.top_item.number == item.number

    def rows(state: ItemState) -> list[QueueEntry]:
        return sorted((item for item in mine.values() if item.state is state), key=lambda item: item.number)

    def row(item: QueueEntry, place: int | None = None) -> QueueRow[QueueEntry]:
        mark = next((mark for mark in ItemMark if mark in item.marks), None)
        return QueueRow(item, item.state, place, mark, top(item))

    work = (item for item in rows(ItemState.QUEUED) if item_type(item) is not ItemType.PLAN)
    queued = sorted(work, key=lambda item: (order.get(item.id, len(order)), item.number))
    return (*(row(item) for item in rows(ItemState.WORKING)),
            *(row(item, place) for place, item in enumerate(queued, start=1)),
            *(row(item) for item in rows(ItemState.NEW)))


def queue_json[QueueEntry: (ListItem, ListSummary)](owner: staff.StaffId, rows: Iterable[QueueRow[QueueEntry]]) -> str:
    """The fixed read format of the plan: the view and the org chart counts read it."""
    return json.dumps({"owner": owner, "items": [
        {"id": row.item.id, "title": row.item.title, "state": row.part.value, "place": row.place,
         "work_group": row.item.work_group or None, "mark": row.mark, "top": row.top} for row in rows]},
        ensure_ascii=False)


def queue_text(rows: Iterable[QueueRow[ListItem]]) -> str:
    lines = ["\t".join((row.part.value, str(row.place or ""), row.item.id, row.mark or "", row.item.work_group,
                        row.item.title)) for row in rows]
    return "\n".join(lines) + "\n" if lines else "The queue is empty.\n"


def _unread_log_content(content: LogContent) -> str | dict[str, object]:
    if isinstance(content, LegacyFieldChange):
        return content.note
    return content if isinstance(content, str) else _log_content(content)


def _start_working(item: ListItem, moment: datetime, source: str) -> ListItem:
    entry = ItemChange(moment, WORKING_CHANGE, source)
    return _with_working_eta(replace(item, state=ItemState.WORKING, log=(*item.log, entry)))


_NO_LINKED_CHANGES: frozenset[str] = frozenset()


def _indexed_update_log(item: ListItem, linked_changes: frozenset[str], *,
                        include_question_field_updates: bool = False) -> Iterator[tuple[int, int, ItemChange]]:
    ignore_field_updates = not include_question_field_updates and is_question_type(item)
    positions = tuple(index for index, entry in enumerate(item.log) if not isinstance(entry.what, (TagsChanged, list_records.FormatEvent))
                      and not list_records.is_change_history(entry)
                      and not (ignore_field_updates and staff_field_update(entry.what, entry.source))
                      and not (isinstance(entry.what, ReturnedAnswer) and entry.what.identity.source_key in linked_changes))
    log = tuple(item.log[position] for position in positions)
    for index, entry in enumerate(log):
        if not (own_page_entry(entry) or is_tell_move(log, index)):
            yield positions[index], index, entry


def _update_log(item: ListItem, linked_changes: frozenset[str] = _NO_LINKED_CHANGES, *,
                include_question_field_updates: bool = False) -> list[tuple[int, str, str | dict[str, object], str]]:
    return [(index, entry.time.isoformat(), _unread_log_content(entry.what), entry.source)
            for _, index, entry in _indexed_update_log(item, linked_changes,
                                                       include_question_field_updates=include_question_field_updates)]


def question_row_updates(item: ListItem) -> tuple[tuple[str, str], ...]:
    """Name the visible log entries and the Change replies the row can omit."""
    return tuple((entry.what.identity.source_key if isinstance(entry.what, ReturnedAnswer) else "",
                  hashlib.sha256(json.dumps((entry.time.isoformat(), _unread_log_content(entry.what), entry.source),
                                            ensure_ascii=False).encode()).hexdigest())
                 for _, _, entry in _indexed_update_log(item, _NO_LINKED_CHANGES,
                                                        include_question_field_updates=True))


def question_row_revision(updates: Iterable[tuple[str, str]], linked_changes: frozenset[str]) -> str:
    return hashlib.sha256("".join(digest for key, digest in updates if key not in linked_changes).encode()).hexdigest()


def question_update_fingerprint(item: ListItem, linked_changes: frozenset[str]) -> str:
    """Find List updates that the open Question must show on request."""
    return question_row_revision(question_row_updates(item), linked_changes)


def unread_update(item: ListItem) -> UnreadUpdate | NoUnreadUpdate:
    """Keep an update identity stable when page feedback adds log entries."""
    since = item.unread_at
    if not isinstance(since, datetime):
        return NoUnreadUpdate.ABSENT
    text = json.dumps((since.isoformat(), _update_log(item)), ensure_ascii=False)
    return UnreadUpdate(hashlib.sha256(text.encode()).hexdigest())


def _question_ask_or_park_updates(item: ListItem) -> Iterator[tuple[int, UnreadUpdate | NoUnreadUpdate]]:
    for position, _, entry in reversed(tuple(_indexed_update_log(item, _NO_LINKED_CHANGES))):
        if not isinstance(entry, QuestionAskOrParkChange):
            break
        yield position, entry.seen_update


def question_read_updates(item: ListItem) -> tuple[UnreadUpdate | NoUnreadUpdate, ...]:
    """Give Studio the update fingerprints the server accepts for Mark read."""
    return tuple(dict.fromkeys((unread_update(item), *(seen for _, seen in _question_ask_or_park_updates(item)))))


def published_unread_update(facts: StudioRowFacts) -> UnreadUpdate | NoUnreadUpdate:
    """Read the unread update of a published row. Its display item has no log."""
    fingerprint = facts["question_read_updates"][0]
    return NoUnreadUpdate.ABSENT if fingerprint == NoUnreadUpdate.ABSENT.value else UnreadUpdate(fingerprint)


def _ends_kept_question_updates(event: LogContent) -> bool:
    return (isinstance(event, (MarkedRead, Reopened)) or event in ("Marked read", "Reopened")
            or isinstance(event, FieldChange) and event.action == "Closed")


def question_read_kept_updates(item: ListItem) -> bool:
    """Check if a Question read kept an ask or park unread."""
    if item.question_kind is NoQuestionItem.ORDINARY or not isinstance(item.unread_since, datetime):
        return False
    return _log_kept_question_updates(reversed(item.log))


def _log_kept_question_updates(log: Iterable[ItemChange]) -> bool:
    for change in log:
        event = change.what
        if list_records.is_change_history(change):
            continue
        if isinstance(event, MarkedReadKeepingUpdates):
            return True
        if _ends_kept_question_updates(event):
            break
    return False


def _record_cleared_question_updates(before: ListItem, after: ListItem, moment: datetime) -> ListItem:
    """Record when an edit reads the updates that Mark read kept unread."""
    if (after.unread_since is NoTimestamp.UNSET and question_read_kept_updates(before)
            and after.unread_at is NoTimestamp.UNSET
            and not any(_ends_kept_question_updates(change.what) for change in after.log[len(before.log):])):
        return replace(after, log=(*after.log, ItemChange(moment, MarkedRead(), PAGE_SOURCE)))
    return after


def _clear_unread(item: ListItem) -> ListItem:
    return replace(item, unread_since=NoTimestamp.UNSET)


NEW_ANSWER_REFUSAL = "A new answer arrived. Read it, then press Mark read again."
QUESTION_CHANGED_REFUSAL = "The question changed. Read it, then press Mark read again."


def _question_read_after_update(item: ListItem, seen: UnreadUpdate | NoUnreadUpdate) -> MarkedReadKeepingUpdates:
    """Keep the asks and parks that followed the signed Question update."""
    first_unseen = min((position for position, update in _question_ask_or_park_updates(item) if update == seen),
                       default=len(item.log))
    if first_unseen < len(item.log):
        return MarkedReadKeepingUpdates(first_unseen=first_unseen)
    raise ActionChanged(QUESTION_CHANGED_REFUSAL)


def question_can_mark_read(item: ListItem, unread_answers: frozenset[UnreadAnswerId], *,
                           shown_linked_answer: bool = False) -> bool:
    """Allow acknowledgment of a reply in every question state."""
    return (item.question_kind is not NoQuestionItem.ORDINARY
            and (item.state is ItemState.ANSWERED or bool(unread_answers) or shown_linked_answer))


def question_can_ask_followup(item: ListItem, unread_answers: frozenset[UnreadAnswerId], *,
                              shown_linked_answer: bool = False) -> bool:
    if item.question_kind is QuestionItemKind.TO_NATE and (
            item.state is ItemState.WORKING and not has_open_question_to_nate(item)
            or item.state is ItemState.NEW and _reopened_closed_question(item)):
        return True
    return (item.state in (ItemState.ANSWERED, ItemState.WORKING)
            and question_can_mark_read(item, unread_answers, shown_linked_answer=shown_linked_answer))


def feedback_recipient(item: ListItem) -> staff.StaffId:
    """Send words with a question action to the owner when assigned."""
    if item.question_kind is not NoQuestionItem.ORDINARY and not isinstance(item.owner, UnassignedOwner):
        return item.owner
    return item.producer


def _is_page_change(change: ItemChange) -> bool:
    """Tell if nate made the change on the page. A title or description save keeps the source `nate`."""
    return (is_page_source(change.source) or change.source == CHANGE_VERDICT_SOURCE
            or change.source == "nate" and isinstance(change.what, FieldChange)
            and change.what.fields.keys() <= {"title", "description"})


def _filed_question_waits_for_reply(exchanges: Iterable[list_exchange.FiledExchange]) -> bool:
    return any(exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
               and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN for exchange in exchanges)


def _close_read_question(item: ListItem, moment: datetime, source: str) -> ListItem:
    return _move_question(item, QuestionMove.READ, ItemState.CLOSED, moment, source, closing_words="Read by nate")


def mark_read_after_action(keeper: staff.StaffId, identity: str, shown: ListItem | None,
                           prepare_reply_read: Callable[[ListItem], PreparedReplyRead] | None = None, *,
                           tell: bool = False) -> ListItem | None:
    """Mark the answers and changes that the page showed as read after an action of nate.

    `shown` is the item as the page showed it, or None when the item changed after that.
    An answer that the page did not show stays unread. A different change that it did not show stays unread too,
    but it does not keep the shown answers unread.
    `prepare_reply_read` gives the receipts of the linked Changes. They are saved with the List write lock held.
    """
    def unread(item: ListItem) -> bool:
        return isinstance(item.unread_at, datetime) or bool(unread_reply_times(item)) or ItemMark.NEW_ANSWER in item.marks

    if prepare_reply_read is None and (shown is None or not unread(list_records.load(keeper, identity))):
        return None
    seen = max((change.time for change in shown.log), default=NoTimestamp.UNSET) if shown is not None else NoTimestamp.UNSET
    cutoff: Timestamp = NoTimestamp.UNSET

    def edit(item: ListItem, moment: datetime) -> ListItem:
        nonlocal cutoff
        later = True
        if prepare_reply_read is not None:
            prepared = prepare_reply_read(item)
            prepared.save_changes()
            item = prepared.with_receipts(item)
            later = prepared.later
            if prepared.shown:
                # This write reads only the replies that the page showed.
                cutoff = prepared.cutoff
        replies_known = not later if prepare_reply_read is not None else not item.reviews
        can_close = (tell and replies_known and item.question_kind is not NoQuestionItem.ORDINARY
                     and item.state is ItemState.ANSWERED)
        if not unread(item) and not (can_close and isinstance(cutoff, datetime)):
            return item
        if shown is None or set(unread_reply_times(item)) - set(unread_reply_times(shown)) or any(
                change not in shown.log and not _is_page_change(change) for change in unread_changes(item)):
            return item if later else with_marks(item, item.marks - {ItemMark.NEW_ANSWER})
        cutoff = seen
        if (can_close and shown.state is ItemState.ANSWERED and not list_questions.open_questions(item)
                and not has_open_question_to_nate(item) and not open_asks(item)
                and not has_open_question(item) and not parking_active(item.parked_until, moment)
                and not _filed_question_waits_for_reply(displayed_exchanges(item))):
            return _close_read_question(item, moment, PAGE_SOURCE)
        return with_marks(_clear_unread(item), item.marks - {ItemMark.NEW_ANSWER})

    # Only feedback closes the item here. The feedback can say that a linked change does not work.
    return _change(keeper, identity, edit, MarkedRead(), PAGE_SOURCE, unread=False, reply_cutoff=lambda: cutoff,
                   keep_changes_open=True).item


def mark_read(keeper: staff.StaffId, identity: str, *, source: str,
              update: UnreadUpdate | NoUnreadUpdate | ReadCurrentUpdate = ReadCurrentUpdate.CURRENT,
              page_request: PageRequest | NoPageRequest = NoPageRequest.ABSENT) -> ListItem:
    return mark_read_edit(keeper, identity, source=source, update=update, page_request=page_request).item


@dataclass(frozen=True)
class PreparedReplyRead:
    """Describe the replies at the cutoff and the Change receipts to save."""

    cutoff: Timestamp
    shown: bool
    later: bool
    save_changes: Callable[[], None]
    # The receipts of the changes that this item holds. The save of the item, which has the write lock, keeps them.
    with_receipts: Callable[[ListItem], ListItem] = lambda item: item


def read_investigation_answer(answer: investigation.MovedAnswer) -> None:
    """Use the List read cutoff so a newer answer stays unread."""
    def prepare(item: ListItem) -> PreparedReplyRead:
        times = unread_reply_times(item)
        shown = [times[key] for key in answer.replies if key in times]
        if not shown:
            return PreparedReplyRead(NoTimestamp.UNSET, False, True, lambda: None)
        cutoff = max(shown)
        return PreparedReplyRead(cutoff, True, any(time > cutoff for time in times.values()), lambda: None)

    target = answer.destination
    _ = mark_read_edit(target.keeper, f"L{target.number}", source="nate", update=ReadCurrentUpdate.CURRENT,
                       page_request=NoPageRequest.ABSENT, prepare_reply_read=prepare)


def mark_read_edit(keeper: staff.StaffId, identity: str, *, source: str,
                   update: UnreadUpdate | NoUnreadUpdate | ReadCurrentUpdate,
                   page_request: PageRequest | NoPageRequest,
                   signed_recipient: FeedbackRecipient | ReadCurrentRecipient = ReadCurrentRecipient.CURRENT,
                   prepare_reply_read: Callable[[ListItem], PreparedReplyRead] | None = None
                   ) -> ListEdit:
    """Mark replies through the shown time while the List write lock is held."""
    cutoff: Timestamp = NoTimestamp.UNSET

    recipient = keeper if signed_recipient is LegacyFeedbackRecipient.KEEPER else signed_recipient
    read_event = MarkedRead()

    def edit(item: ListItem, moment: datetime) -> ListItem:
        nonlocal cutoff, read_event
        question = question_item(item) is not NoQuestionItem.ORDINARY
        changed = update is not ReadCurrentUpdate.CURRENT and unread_update(item) != update
        prepared = prepare_reply_read(item) if prepare_reply_read is not None else None
        current = unread_reply_times(item) if prepared is None else {}
        shown = prepared.shown if prepared is not None else bool(current)
        later = prepared is not None and prepared.later
        if question:
            if later:
                raise ActionChanged(NEW_ANSWER_REFUSAL)
            if changed and update is not ReadCurrentUpdate.CURRENT:
                read_event = _question_read_after_update(item, update)
            if not question_can_mark_read(item, frozenset(), shown_linked_answer=shown):
                raise ActionChanged(QUESTION_CHANGED_REFUSAL)
            if isinstance(page_request, PageRequest) and page_request.words:
                if recipient is not ReadCurrentRecipient.CURRENT and recipient not in (
                        item.owner, keeper, feedback_recipient(item)):
                    raise ActionChanged("The question recipient changed. Check it again before sending.")
                console_text.require_fast(page_request.words, "list field", refusal=ListError)
        if prepared is not None:
            prepared.save_changes()
            item = prepared.with_receipts(item)
            if shown:
                cutoff = prepared.cutoff
        elif shown and (question or not changed):
            cutoff = max(moment, max(current.values()))
        if question:
            if item.state is not ItemState.ANSWERED:
                return _clear_unread(item)
            work_open = (has_open_question_to_nate(item)
                         or bool(open_question_ids(item))
                         or _filed_question_waits_for_reply(item.filed_exchanges)
                         or (isinstance(read_event, MarkedReadKeepingUpdates)
                             and (item.parked_until is not NoTimestamp.UNSET or bool(open_asks(item)))))
            if list_questions.open_questions(item) or (item.question_kind is QuestionItemKind.TO_NATE and work_open):
                return _move_question(item, QuestionMove.READ, ItemState.WORKING, moment, source)
            return _close_read_question(item, moment, source)
        if later or (changed and (prepared is None or not shown)):
            return item
        if changed:
            return with_marks(item, item.marks - {ItemMark.NEW_ANSWER})
        read = with_marks(_clear_unread(item), item.marks - {ItemMark.NEW_ANSWER})
        if shown or not isinstance(page_request, PageRequest) or not _waits_for_nate(
                item, parked=parking_active(item.parked_until, moment)):
            return read
        return with_marks(read, read.marks - {ItemMark.NEEDS_ME})
    return _change(keeper, identity, edit, lambda read: MarkedRead() if read.state is ItemState.CLOSED else read_event,
                   source, unread=False, page_action=page_request, question_move=QuestionMove.READ, reply_cutoff=lambda: cutoff,
                   action_words=page_request.words if isinstance(page_request, PageRequest) else "",
                   read_recipient=recipient)


def _save_ask_changes(store: record_store.NumberedRecords, before: ListItem, after: ListItem) -> None:
    """Publish Go changes in order while the caller holds the item lock."""
    if before.asks == after.asks:
        _save(store, after, previous_producer=before.producer)
        return
    previous = {ask.ask_id: ask.state for ask in before.asks}
    changed = tuple(ask for ask in after.asks if ask.kind is AskKind.GO and previous.get(ask.ask_id) != ask.state)
    try:
        _save(store, after, previous_producer=before.producer)
    except AtomicDurabilityUnconfirmed:
        if not changed:
            raise
        try:
            published = list_records.load(store.owner, after.id)
        except (OSError, ValueError) as error:
            raise SavedReadFailed(f"the Go change could not be read again: {error}") from error
        if published.asks != after.asks:
            raise
    if changed:
        notify = cast(Callable[[str, Ask], None], import_module("scripts.production.go_notice").changed)
        for ask in changed:
            notify(f"{after.id}/{ask.ask_id}", ask)


def _other_needs_me_sentence(item: ListItem, what: str, keeper: staff.StaffId, requester: staff.StaffId) -> str:
    """Give the finding when nate reads another question on the item, or an empty string."""
    if ItemMark.NEEDS_ME not in item.marks:
        return ""
    members = staff.snapshot()
    sentence = separate_needs_me_sentence(item, members)
    if not sentence or _same_question(sentence, what):
        return ""
    producer = members.by_id(item.producer)
    name = f" {producer.name}" if producer else ""
    remedy = ("change the sentence with update" if producer_update_allowed(item.producer, producer_scope(keeper, requester))
              else f"ask the item producer{name} to change the sentence")
    return f"Needs me says “{sentence}”. Use the same words in --what or {remedy}."


class _ChoiceAlreadyOpen(Exception):
    def __init__(self, ask: Ask) -> None:
        super().__init__(ask.ask_id)
        self.ask: Ask = ask


@dataclass(frozen=True)
class ChoiceAlreadyOpen:
    ask: Ask


@overload
def add_ask(keeper: staff.StaffId, identity: str, *, kind: AskKind, target: staff.StaffId, what: str, why: str,
            config: bool, requester: staff.StaffId, source: str,
            details: ChoiceDetails) -> AskOpened | ChoiceAlreadyOpen: ...


@overload
def add_ask(keeper: staff.StaffId, identity: str, *, kind: AskKind, target: staff.StaffId, what: str, why: str,
            config: bool, requester: staff.StaffId, source: str,
            details: GoRequestDetails | NoGoDetails = NoGoDetails.LEGACY) -> Ask: ...


def add_ask(keeper: staff.StaffId, identity: str, *, kind: AskKind, target: staff.StaffId, what: str, why: str,
            config: bool, requester: staff.StaffId, source: str,
            details: AskDetails = NoGoDetails.LEGACY) -> Ask | AskOpened | ChoiceAlreadyOpen:
    """Open an ask or return the matching open choice without a write."""
    validate_one_line(what, "--what")
    validate_one_line(why, "--why")
    _ = staff_id(target, "target")
    if kind is AskKind.APPROVAL and isinstance(details, GoRequestDetails):
        raise ListError("an approval cannot have Go request fields")

    def edit(item: ListItem, moment: datetime) -> ListItem:
        _open(item)
        team_owner = isinstance(details, GoRequestDetails) and requester == item.owner == details.team
        choice_owner = kind is AskKind.CHOICE and requester == item.owner
        if requester not in (keeper, item.producer) and not team_owner and not choice_owner:
            if kind is AskKind.CHOICE:
                raise ListError("only the owner, item producer or List producer can open a choice")
            raise ListError("only the item's producer or the List producer can open an ask")
        if kind is AskKind.CHOICE and isinstance(details, ChoiceDetails):
            for existing in open_asks(item):
                if existing.kind is AskKind.CHOICE and _same_question(existing.what, what):
                    raise _ChoiceAlreadyOpen(existing)
        if kind is AskKind.CHOICE and (finding := _other_needs_me_sentence(item, what, keeper, requester)):
            raise ListError(finding)
        ask = Ask(f"A{len(item.asks) + 1}", kind, what, why, target, config, moment, details)
        return replace(item, asks=(*item.asks, ask))
    try:
        opened = _change(keeper, identity, edit, lambda changed: AskOpened(changed.asks[-1]), source).item.asks[-1]
        return AskOpened(opened) if isinstance(details, ChoiceDetails) else opened
    except _ChoiceAlreadyOpen as existing:
        return ChoiceAlreadyOpen(existing.ask)


def can_withdraw_choice(item: ListItem, keeper: staff.StaffId, person: staff.StaffId) -> bool:
    return person in (keeper, item.producer, item.owner)


def withdraw_ask(keeper: staff.StaffId, identity: str, ask_id: str, reason: str, *, caller: staff.StaffRow) -> None:
    """Close an open ask and record the reason under the item lock."""
    reason = reason.strip()
    validate_one_line(reason, "--reason")
    console_text.require(reason, "list field", refusal=ListError)

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if caller.id not in (keeper, item.producer):
            if not can_withdraw_choice(item, keeper, caller.id) or _item_ask(item, ask_id).kind is not AskKind.CHOICE:
                raise ListError("only the item's producer or the List producer can withdraw an ask")
        if not any(ask.ask_id == ask_id for ask in open_asks(item)):
            raise ListError(f"{identity} has no open ask {ask_id}")
        ask = replace(_item_ask(item, ask_id), status=AskWithdrawnState(moment))
        return _close_ask(item, ask, moment)

    def event(changed: ListItem) -> AskWithdrawn:
        return AskWithdrawn(next(ask for ask in changed.asks if ask.ask_id == ask_id), reason)

    _ = _change(keeper, identity, edit, event, caller.name)


def _item_ask(item: ListItem, ask_id: str) -> Ask:
    for ask in item.asks:
        if ask.ask_id == ask_id:
            return ask
    raise ActionChanged(f"{item.id} does not have this request.")


def _replace_ask(item: ListItem, changed: Ask) -> ListItem:
    return replace(item, asks=tuple(changed if ask.ask_id == changed.ask_id else ask for ask in item.asks))


def _same_question(sentence: str, what: str) -> bool:
    return sentence.split() == what.split()


def _close_ask(item: ListItem, ask: Ask, moment: datetime) -> ListItem:
    closed = _replace_ask(item, ask)
    if not _open_sentence(closed) or (ask.kind is AskKind.CHOICE and _same_question(closed.needs_me_sentence, ask.what)):
        closed = replace(closed, needs_me_sentence="")
    if closed.needs_me_sentence and not isinstance(ask.status, AskGiven):
        return closed
    return _clear_settled_mark(closed, parked=parking_active(closed.parked_until, moment))


def _clear_settled_mark(item: ListItem, *, parked: bool) -> ListItem:
    if _waits_for_nate(item, parked=parked):
        return with_marks(item, item.marks - {ItemMark.NEEDS_ME})
    return item


def save_words_recipients(item: ListItem, feedback: PageFeedback) -> PageFeedback:
    """Save the recipients and open choices before the first send."""
    if feedback.typed_words or feedback.origin is PageNoticeOrigin.CLI:
        return feedback
    closed = item.state is ItemState.CLOSED
    if closed and feedback.action not in ("remove", "action-words", "read", "tell"):
        return feedback
    if feedback.action == "action-words":
        request = _page_requests(item).get(feedback.request.removesuffix("-words"))
        if isinstance(request, PageRequest) and request.action == "work-on-now":
            return feedback
    if feedback.action == "remove":
        # A scheduled close can store schedule fields even without typed words.
        words = feedback.words.partition("\n\n")[2]
    elif feedback.action in ("tell", ReportVerdict.NOT_FIXED):
        words = feedback.words
    elif feedback.action in ("action-words", "read", "unpause") or feedback.carries_action_words:
        words = feedback.form_words
    else:
        return feedback
    if not words.strip():
        return feedback
    # A close makes each choice inactive, so a Tell on a closed item goes only to its usual recipients.
    choices = (() if closed and feedback.action == "tell"
               else tuple(ask for ask in open_asks(item) if ask.kind is AskKind.CHOICE))
    if not choices and feedback.action == "tell" and feedback.origin is PageNoticeOrigin.LIST_PAGE:
        return feedback
    targets = tuple(ask.target for ask in choices)
    if choices and closed and feedback.action == "action-words":
        message = new_item_dialog.append_feedback(f"Studio: nate closed item {item.number} with Works.", words)
        feedback = replace(feedback, words=message)
    owner = () if not choices or isinstance(item.owner, UnassignedOwner) else (item.owner,)
    extra = tuple(person for person in dict.fromkeys((*feedback.additional_recipients, *owner, *targets))
                  if person != feedback.recipient)
    members = staff.snapshot()
    names = tuple((person, row.name) for person in (*extra, feedback.recipient)
                  if not isinstance(person, LegacyFeedbackRecipient) and (row := members.by_id(person)) is not None)
    return replace(feedback, typed_words=True, additional_recipients=extra, recipient_names=names,
                   choice_ids=tuple(ask.ask_id for ask in choices))


def choice_feedback_note(item: ListItem, keeper: staff.StaffId, recipient: staff.StaffId,
                         choice_ids: tuple[str, ...]) -> str:
    if item.state is ItemState.CLOSED:
        return ""
    instruction = ("If nate's words answer it, withdraw it with this command."
                   if can_withdraw_choice(item, keeper, recipient)
                   else "If nate's words answer it, ask the item producer to run this command.")
    return "\n\n".join(
        f"A choice is still open on item {item.number}: {ask.what}\n"
        + instruction + "\n"
        + f'{_LAUNCHER} withdraw-ask {item.id} --ask {ask.ask_id} --reason "nate answered in words."\n'
        + "Until then, nate sees the question in Needs me."
        for ask in open_asks(item) if ask.ask_id in choice_ids)


def settled_item(item: ListItem) -> ListItem:
    if item.needs_me_sentence and not _open_sentence(item):
        return _clear_settled_mark(replace(item, needs_me_sentence=""), parked=item.parked_until is not NoTimestamp.UNSET)
    return item


def _open_sentence(item: ListItem) -> str:
    sentence = item.needs_me_sentence.strip()
    if not sentence:
        return ""
    # A later sentence can repeat an earlier choice, even in the same second.
    for entry in reversed(item.log):
        event = entry.what
        if isinstance(event, FieldChange) and "needs_me_sentence" in event.fields:
            break
        if (isinstance(event, (GoGiven, AskWithdrawn)) and event.ask.kind is AskKind.CHOICE
                and _same_question(sentence, event.ask.what)):
            return ""
    return sentence


def separate_needs_me_sentence(item: ListItem, members: staff.StaffSnapshot) -> str:
    """Show an open sentence unless nate can answer it in a choice."""
    sentence = _open_sentence(item)
    if any(ask.kind is AskKind.CHOICE and _same_question(sentence, ask.what) for ask in answerable_asks(item, members)):
        return ""
    return sentence


def give_go(keeper: staff.StaffId, identity: str, ask_id: str, go_id: str, *, source: str, answer: str = "",
            seen: UnreadUpdate | NoUnreadUpdate = NoUnreadUpdate.ABSENT) -> ListEdit:
    """Close the ask and keep the mark while parking is active or another question or answerable ask remains.

    The Go also reads the unread update `seen` that the page showed.

    A choice answer also keeps the mark for a separate sentence.
    A plain Go clears the sentence with the mark. Clearing the mark requests the next step from the producer.
    """
    def edit(item: ListItem, moment: datetime) -> ListItem:
        _open(item)
        ask = _item_ask(item, ask_id)
        if ask.withdrawn and ask.kind is AskKind.CHOICE:
            raise ActionChanged("This question changed. Your answer was not sent.")
        if not ask.is_open:
            raise ActionChanged("This ask is no longer open.")
        if isinstance(ask.details, ChoiceDetails):
            if answer not in ask.details.answers:
                raise ListError("Select an answer to this question.")
            status = ChoiceAnswered(moment, go_id, answer)
        elif answer:
            raise ListError("Only a choice takes an answer.")
        else:
            status = AskGiven(moment, go_id)
        finished = replace(ask, status=status)
        return _close_ask(item, finished, moment)

    def event(changed: ListItem) -> GoGiven:
        return GoGiven(_item_ask(changed, ask_id))

    def reads_update() -> bool:
        return isinstance(seen, UnreadUpdate) and unread_update(before[-1]) == seen

    def stays_unread(changed: ListItem) -> bool:
        if reads_update():
            return False
        # Another open ask or an unread change other than an ask or a Go keeps the item unread.
        if unread_reply_times(changed):
            return True
        return bool(answerable_asks(changed, staff.snapshot())) or any(
            not isinstance(change.what, (AskOpened, GoGiven, GoStateChanged, GoReturned)) for change in unread_changes(changed))

    def working(item: ListItem, changed: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        # As with Mark read, the read comes after the state change, so a later unread walk stops before it.
        read = () if stays_unread(changed) else (ItemChange(moment, MarkedRead(), PAGE_SOURCE),)
        if (not _cleared_needs_me(item, changed)
                or answer and staff.snapshot().by_id(changed.producer) is None):
            return read if reads_update() else ()
        action = "nate answered the question on" if answer else "nate gave the Go on"
        notice = _next_step_notice(keeper, go_next_step_request(go_id), action, changed)
        return (*read, ItemChange(moment, notice, PAGE_SOURCE))
    before: list[ListItem] = []

    def save(item: ListItem, moment: datetime) -> ListItem:
        before.append(item)
        changed = edit(item, moment)
        return with_marks(changed, changed.marks - {ItemMark.NEW_ANSWER}) if reads_update() else changed
    try:
        return _change(keeper, identity, save, event, source, unread=stays_unread, follow=working)
    except AtomicDurabilityUnconfirmed:
        # The new content can be visible. Keep the Go when the saved ask holds this go id.
        try:
            published = list_records.load(keeper, identity)
        except (OSError, ValueError) as error:
            raise SavedReadFailed(f"the Go is saved; the item could not be read again: {error}") from error
        if not any(ask.ask_id == ask_id and ask.go_id == go_id and not ask.is_open for ask in published.asks):
            raise
        return SavedEdit(before[0] if before else published, published)


def _change_go(keeper: staff.StaffId, identity: str, ask_id: str, source: str, *, expected: GoState,
               transition: Callable[[Ask, datetime], AskStatus],
               follow: Callable[[ListItem, ListItem, datetime], tuple[ItemChange, ...]] | None = None,
               seen: UnreadUpdate | NoUnreadUpdate = NoUnreadUpdate.ABSENT) -> Ask:
    """Change the state of a Go. The change also reads the unread update `seen` that the page showed."""
    reads = False

    def edit(item: ListItem, moment: datetime) -> ListItem:
        nonlocal reads
        reads = isinstance(seen, UnreadUpdate) and unread_update(item) == seen
        if expected is GoState.OPEN:
            _open(item)
        ask = _item_ask(item, ask_id)
        if ask.kind is AskKind.CHOICE:
            raise ListError("This request is a choice.")
        if ask.kind is not AskKind.GO:
            raise ListError("This request is an approval.")
        if ask.state is not expected:
            if expected is GoState.OPEN:
                state = ask.state.replace("_", " ")
                raise ActionChanged(f"This request is {state}. Your press needs an open request.")
            raise ActionChanged(f"{ask_id} is {ask.state}; this change requires {expected}")
        changed = replace(ask, status=transition(ask, moment))
        saved = _close_ask(item, changed, moment) if ask.is_open else _replace_ask(item, changed)
        return with_marks(saved, saved.marks - {ItemMark.NEW_ANSWER}) if reads else saved

    def event(item: ListItem) -> GoStateChanged:
        return GoStateChanged(_item_ask(item, ask_id))

    def unread(item: ListItem) -> bool:
        return _item_ask(item, ask_id).is_open or not reads and isinstance(item.unread_since, datetime)

    def entries(before: ListItem, item: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        read = (ItemChange(moment, MarkedRead(), PAGE_SOURCE),) if reads else ()
        return (*read, *(follow(before, item, moment) if follow is not None else ()))

    saved = _change(keeper, identity, edit, event, source, unread=unread, follow=entries)
    return _item_ask(saved.item, ask_id)


def undo_go(keeper: staff.StaffId, identity: str, ask_id: str, go_id: str, *, source: str) -> Ask:
    """Reopen the ask that holds this grant before it starts."""
    def reopen(ask: Ask, moment: datetime) -> AskOpen:
        if not isinstance(ask.status, AskGiven) or ask.status.go_id != go_id:
            raise ListError("the Go id does not match the current grant")
        if moment >= ask.status.closed + GO_UNDO_WINDOW:
            raise ListError("the Go Undo period has ended")
        return AskOpen()
    return _change_go(keeper, identity, ask_id, source, expected=GoState.GIVEN, transition=reopen)


def start_go(keeper: staff.StaffId, identity: str, ask_id: str, go_id: str, *, caller: staff.StaffId) -> Ask:
    """Consume the grant for one step after the Go check verifies the ledger."""
    def start(ask: Ask, moment: datetime) -> GoRunning:
        if ask.target != caller or not isinstance(ask.status, AskGiven) or ask.status.go_id != go_id:
            raise ListError("the Go id does not match the target's current grant")
        if isinstance(ask.details, GoRequestDetails) and moment < ask.status.closed + GO_UNDO_WINDOW:
            raise ListError("the Go Undo period is still open; try again after 10 seconds")
        return GoRunning(ask.status.closed, go_id)
    return _change_go(keeper, identity, ask_id, str(caller), expected=GoState.GIVEN, transition=start)


class GoResultState(StrEnum):
    DONE = "done"
    REFUSED = "refused"


def save_go_result(keeper: staff.StaffId, identity: str, ask_id: str, *, state: GoResultState, result: str,
                   caller: staff.StaffRow) -> Ask:
    """Save one result from the team or the target of the running Go."""
    validate_one_line(result, "Go result")

    def finish(ask: Ask, moment: datetime) -> GoDone | GoRefused:
        _require_go_team(ask, caller)
        if not isinstance(ask.status, GoRunning):
            raise ListError("the Go must be running")
        outcome = GoDone if state is GoResultState.DONE else GoRefused
        return outcome(ask.status.closed, ask.status.go_id, result, moment)

    return _change_go(keeper, identity, ask_id, caller.name, expected=GoState.RUNNING, transition=finish)


# The state of go-result for a Go whose action did not start. The request then waits for its start again.
GO_NOT_STARTED = "not-started"


def require_go_return(ask: Ask, reason: str, *, caller: staff.StaffRow) -> None:
    """Refuse the return of an ask that is not a running Go. An older Go has no running state, so its ledger record decides.

    Only the target ran the check, so only the target knows that no part of the action ran.
    """
    validate_one_line(reason, "Go result")
    if ask.kind is not AskKind.GO:
        raise ListError(f"{ask.ask_id} is an ask of the kind {ask.kind}; only a Go can wait for its start again")
    if caller.id != ask.target:
        target = staff.snapshot().by_id(ask.target)
        raise ListError(f"only {target.name if target is not None else ask.target}, the target of this Go, can return it")
    if not isinstance(ask.status, (GoRunning, AskGiven)):
        raise ListError(f"{ask.ask_id} is {ask.state}; only a running Go can wait for its start again")


def return_go(keeper: staff.StaffId, identity: str, ask_id: str, go_id: str, *, reason: str, caller: staff.StaffRow) -> Ask:
    """Give a Go back to its request after the ledger record is free again. The log keeps the reason."""
    def edit(item: ListItem, _: datetime) -> ListItem:
        ask = _item_ask(item, ask_id)
        require_go_return(ask, reason, caller=caller)
        if ask.go_id != go_id or isinstance(ask.status, AskOpen):
            raise ListError("the Go id does not match the current grant")
        # An older Go keeps its state. Clear the update time so that the save always differs; the save sets it again.
        return replace(_replace_ask(item, replace(ask, status=AskGiven(ask.status.closed, go_id))), updated=NoTimestamp.UNSET)

    saved = _change(keeper, identity, edit, lambda item: GoReturned(_item_ask(item, ask_id), reason), caller.name,
                    unread=lambda item: isinstance(item.unread_since, datetime))
    return _item_ask(saved.item, ask_id)


def _require_go_team(ask: Ask, caller: staff.StaffRow) -> None:
    if caller.id not in (ask.target, ask.team):
        raise ListError("only the Go team or target can change this request")


def close_go_in_tab(keeper: staff.StaffId, identity: str, ask_id: str, *, caller: staff.StaffRow) -> Ask:
    """Close an open request after nate gives the Go in the team tab."""
    def close(ask: Ask, moment: datetime) -> GoClosedInTab:
        _require_go_team(ask, caller)
        return GoClosedInTab(moment)
    return _change_go(keeper, identity, ask_id, caller.name, expected=GoState.OPEN, transition=close)


def close_go_no(keeper: staff.StaffId, identity: str, ask_id: str, *, source: str,
                seen: UnreadUpdate | NoUnreadUpdate = NoUnreadUpdate.ABSENT) -> Ask:
    """Close the request and save the notice for the team in one write. Also read the update `seen` that the page showed."""
    def notify(_before: ListItem, item: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        ask = _item_ask(item, ask_id)
        team = ask.target if isinstance(ask.team, NoGoDetails) else ask.team
        text = (f"nate pressed No on the Go request {ask_id} of {item.id} ({item.title}): {ask.what}\n"
                "Drop this step. Do not do it.")
        notice = PageFeedback(ask_id + "-no", text, action="go-no", recipient=staff.StaffId(team))
        return (ItemChange(moment, notice, PAGE_SOURCE),)

    return _change_go(keeper, identity, ask_id, source, expected=GoState.OPEN,
                      transition=lambda _ask, moment: GoClosedNo(moment), follow=notify, seen=seen)


def log_go_not_delivered(keeper: staff.StaffId, identity: str, go_id: str, recipient: staff.StaffId) -> ListItem:
    """Add the log line that tells nate a Go message did not reach its recipient."""
    def edit(item: ListItem, _: datetime) -> ListItem:
        # The line changes no field. Clear the update time so that the save always differs; the save sets it again.
        return replace(item, updated=NoTimestamp.UNSET)

    def event(changed: ListItem) -> GoNotDelivered:
        ask = next((ask for ask in changed.asks if ask.go_id and ask.go_id == go_id), None)
        if ask is None:
            raise ListError("no closed ask has this go id")
        return GoNotDelivered(ask, recipient)
    return _change(keeper, identity, edit, event, "the List").item


def reply_chip(*, open_question: bool = False, open_followup: bool = False, unread_answer: bool = False,
               parked: bool = False, open_ask: bool = False, question_to_nate: bool = False,
               question_state: ItemState | NoQuestionItem = NoQuestionItem.ORDINARY) -> ReplyChip:
    """Find the Show chip for a question, an ask or an unread reply."""
    if question_state is ItemState.CLOSED:
        return ListChip.ANSWERED if unread_answer else ListChip.CLOSED
    if open_ask:
        return ListChip.ANSWERED if unread_answer else ListChip.NEEDS_ME
    if question_to_nate and not parked:
        return ListChip.QUESTION
    if unread_answer and (parked or not open_followup):
        return ListChip.ANSWERED
    if open_question and not parked:
        return ListChip.ANSWERING
    if question_state is NoQuestionItem.ORDINARY or question_state in (ItemState.ANSWERED, ItemState.DELIVERED):
        return OrdinaryStateChip.FROM_ITEM_STATE
    return ListChip.PARKED if parked else ListChip.ANSWERING


def has_open_question(item: ListItem) -> bool:
    """Check if a List question or a native question item waits for an answer to nate."""
    return (any(question.answer is None for question in active_questions(item))
            or item.state is not ItemState.CLOSED and native_answer_pending(item))


def has_open_question_to_nate(item: ListItem) -> bool:
    """Check if an agent's question waits for nate's answer."""
    if item.conversation is not None and item.conversation.messages:
        return (item.conversation.origin is list_exchange.ConversationOrigin.TO_NATE
                and item.conversation.first not in item.conversation.replies()
                and item.conversation.turn is not list_exchange.ConversationTurn.CLOSED)
    return any(exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
               and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN for exchange in item.filed_exchanges)


def answered_question_to_nate(item: ListItem) -> bool:
    """Check if nate answered the item's native question."""
    return question_item(item) is QuestionItemKind.TO_NATE and any(
        exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
        and isinstance(exchange.answer, list_exchange.ExchangeAnswer) for exchange in question_item_exchanges(item))


def asked_after_park(item: ListItem) -> bool:
    """Tell if nate asked a question after the latest park, and its answer is not read yet.

    That question goes through the answer chips. A park set after the question keeps the item in Parked.
    The log order decides, because the question time and the log time can come from different clocks.
    """
    parked = False
    asked_after: set[str] = set()
    for change in item.log:
        content = change.what
        if (isinstance(content, FieldChange) and content.action == "Parked"
                and content.fields.get("parked_until", NoTimestamp.UNSET) is not NoTimestamp.UNSET):
            parked = True
            asked_after.clear()
        elif isinstance(content, QuestionRequestReceipt):
            asked_after.add(content.question_id)
    if not (parked and asked_after):
        return False
    unread = unread_answer_ids(item)
    return any(question.question_id in asked_after and (question.answer is None or question.question_id in unread)
               for question in active_questions(item))


def native_answer_pending(item: ListItem) -> bool:
    """Check if a working native question item waits for a producer answer to nate."""
    if item.conversation is not None and item.question_kind is not NoQuestionItem.ORDINARY:
        return item.conversation.membership() is list_exchange.ConversationMembership.WAITING
    return item.state is ItemState.WORKING and any(
        exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
        and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN for exchange in question_item_exchanges(item))


def _pending_question_followups(item: ListItem) -> Iterator[list_exchange.FiledExchange | question_record.Question]:
    if item.question_kind is QuestionItemKind.TO_NATE:
        yield from (exchange for exchange in question_item_exchanges(item)
                    if exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
                    and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN)
    followup_ids = {entry.what.question_id for entry in item.log
                    if isinstance(entry.what, QuestionRequestReceipt) and entry.what.followup}
    yield from (question for question in active_questions(item)
                if question.answer is None and question.question_id in followup_ids)


def _waits_for_question_followup(item: ListItem) -> bool:
    return next(_pending_question_followups(item), None) is not None


def waits_for_nate_answer(item: ListItem) -> bool:
    """The prompt waits for nate while no agent owes a follow-up reply."""
    return (item.question_kind is QuestionItemKind.TO_NATE and has_open_question_to_nate(item)
            and not _waits_for_question_followup(item)
            and (item.conversation is None or item.conversation.turn is list_exchange.ConversationTurn.NATE))


def working_question_to_nate(keeper: staff.StaffId, item: ListItem) -> bool:
    return item.state is ItemState.WORKING and waits_for_nate_answer(item) and _new_model(keeper)


def has_open_followup(item: ListItem) -> bool:
    if item.conversation is not None and item.question_kind is not NoQuestionItem.ORDINARY:
        return item.conversation.membership() is list_exchange.ConversationMembership.WAITING
    return (item.state is ItemState.WORKING and item.question_kind is not NoQuestionItem.ORDINARY
            and _waits_for_question_followup(item))


def _followup_refusal(words: str, *recipients: str) -> str:
    members = staff.snapshot()
    names = tuple(dict.fromkeys(member.name if (member := members.by_member_reference(recipient)) else recipient
                                for recipient in recipients))
    who = " or ".join(names)
    question = " ".join(words.split())
    return f"You cannot close this question while nate waits for a follow-up answer. Ask {who} to answer “{question}”."


def _list_keeper_if_set() -> tuple[staff.StaffId, ...]:
    """Name the List producer as one more person to ask; with no usable key, the refusal names only the asker."""
    try:
        return (staff.list_keeper_id(),)
    except staff.ListKeeperUnset:
        return ()


def _staff_question_followup_refusal(item: ListItem | None, keeper: staff.StaffId,
                                     source: update_registration.QuestionRecord) -> str:
    if item is not None and (conversation := item.conversation) is not None:
        replies = conversation.replies()
        for message in reversed(conversation.messages):
            if (message.recipient is not None and message.action is list_exchange.ConversationAction.ASK
                    and message.id not in replies and message.id not in conversation.cancelled):
                return _followup_refusal(message.words, message.recipient, keeper, *_list_keeper_if_set())
        return ""
    pending = source.item.get("followup")
    if item is None:
        return _followup_refusal(pending["text"], pending.get("recipient", source.owner)) if pending is not None else ""
    # The List files native follow-ups in the order of the source pairs.
    replies = {f"followup:{index}": pair["followup"].split()
               for index, pair in enumerate(source.item.get("followups", []), 1)}
    if pending is not None:
        identity = f"followup:{len(replies) + 1}"
        words = pending["text"].split()
        if not any(exchange.exchange_id == identity and exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
                   and exchange.question.split() == words and isinstance(exchange.answer, list_exchange.ExchangeAnswer)
                   for exchange in question_item_exchanges(item)):
            return _followup_refusal(pending["text"], pending.get("recipient", source.owner))
    # Studio saves its own follow-ups and their replies on the List row.
    for ask in _pending_question_followups(item):
        if isinstance(ask, question_record.Question):
            return _followup_refusal(ask.words, ask.recipient_id(keeper), keeper, *_list_keeper_if_set())
        if replies.get(ask.exchange_id) != ask.question.split():
            recipient = ask.answerer
            return _followup_refusal(ask.question, recipient.name if isinstance(recipient, list_exchange.RecordedAnswerer)
                                      else recipient)
    return ""


@contextmanager
def locked_staff_question_followup_check(source_key: str) -> Generator[Callable[[update_registration.QuestionRecord], str]]:
    """Check follow-ups under the lock for the saved List row."""
    reserved = exchange_reservation(source_key)
    if not isinstance(reserved, ExchangeDestination):
        yield partial(_staff_question_followup_refusal, None, staff.StaffId(""))
        return
    keeper = reserved.destination.keeper
    identity = f"L{reserved.destination.number}"
    store = item_store(keeper)
    with store.locked():
        item = None
        if record_store.saved_path_exists(store.path(identity)):
            saved = list_records.load(keeper, identity)
            if saved.native_question == NativeQuestionItem(QuestionItemKind.TO_NATE, source_key):
                item = saved
        yield partial(_staff_question_followup_refusal, item, keeper)


def _marked_for_nate(item: ListItem) -> bool:
    """The mark of a question item stays while its unit answers nate, so the turn of the conversation decides."""
    return ItemMark.NEEDS_ME in item.marks and (
        item.conversation is None or item.question_kind is NoQuestionItem.ORDINARY)


def mark_time(item: ListItem) -> Timestamp:
    """Find the start of the current Needs me mark. Later edits to other marks keep that start."""
    start: Timestamp = NoTimestamp.UNSET
    marked = False
    for event in item.log:
        if isinstance(event.what, FieldChange) and "marks" in event.what.fields:
            active = ItemMark.NEEDS_ME in event.what.fields["marks"]
            if active and not marked:
                start = event.time
            marked = active
    return start


def _mark_request_time(item: ListItem) -> Timestamp:
    """Find the latest start of the Needs me mark or of its sentence."""
    times = [event.time for event in item.log
             if isinstance(event.what, FieldChange) and event.what.fields.get("needs_me_sentence")]
    start = mark_time(item)
    return max((moment for moment in (start, *times) if isinstance(moment, datetime)), default=start)


def nate_waits_for_team(item: ListItem) -> bool:
    """Tell if nate's open question is newer than each ask, mark and question that waits for him.

    Equal words select the open question again, so the time of the last ask counts.
    Needs me, its Go rows and all its counts use this rule. A request after his question shows at once.
    A request with no recorded time also shows.
    """
    if item.published_team_turn is not None:
        return item.published_team_turn
    asked = [moment for question in active_questions(item)
             if question.answer is None and (moment := _stored_moment(question.asked_at)) is not None]
    if item.conversation is not None and item.conversation.turn is not list_exchange.ConversationTurn.CLOSED:
        asked += [message.time for message in item.conversation.waiting() if isinstance(message.time, datetime)]
    exchanges = displayed_exchanges(item)
    asked += [exchange.asked_at for exchange in exchanges
              if exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
              and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN and isinstance(exchange.asked_at, datetime)]
    if not asked:
        return False
    opened = open_question_ids(item)
    asked += [entry.time for entry in item.log
              if isinstance(entry.what, QuestionRequestReceipt) and entry.what.question_id in opened]
    requests: list[Timestamp | list_exchange.TimeNotRecorded] = [ask.opened for ask in open_asks(item)]
    if _marked_for_nate(item):
        requests.append(_mark_request_time(item))
    if has_open_question_to_nate(item):
        requests += [exchange.asked_at for exchange in exchanges
                     if exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
                     and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN]
    newest = max(asked)
    return all(isinstance(moment, datetime) and moment < newest for moment in requests)


def question_needs_nate(item: ListItem) -> bool:
    """Tell if an agent's question waits for nate and he waits for no answer to a later question."""
    return has_open_question_to_nate(item) and not nate_waits_for_team(item)


def answerable_asks(item: ListItem, members: staff.StaffSnapshot) -> tuple[Ask, ...]:
    """Find the asks nate can answer on an open item with a staff target for each ask."""
    if item.state is ItemState.CLOSED:
        return ()
    return tuple(ask for ask in open_asks(item) if members.by_id(ask.target) is not None)


def go_requests(item: ListItem, members: staff.StaffSnapshot) -> tuple[Ask, ...]:
    """Find the open Go requests that wait for nate now. Needs me shows them as rows that stop work now."""
    if nate_waits_for_team(item):
        return ()
    return tuple(ask for ask in answerable_asks(item, members) if ask.kind is AskKind.GO)


def needs_me_asks(item: ListItem, members: staff.StaffSnapshot) -> tuple[Ask, ...]:
    """Find the open asks that wait for nate now and that are not Go requests. These make an item Needs me."""
    if nate_waits_for_team(item):
        return ()
    return tuple(ask for ask in answerable_asks(item, members) if ask.kind is not AskKind.GO)


def needs_nate(item: ListItem, members: staff.StaffSnapshot, *, parked: bool, asked_after_park: bool) -> bool:
    """Use the published parking history and the current question turn for the Needs me filter."""
    if item.state is ItemState.CLOSED or (parked and not asked_after_park) or nate_waits_for_team(item):
        return False
    if needs_me_asks(item, members) or _marked_for_nate(item):
        return True
    if item.conversation is not None:
        return item.conversation.membership() is list_exchange.ConversationMembership.QUESTIONS
    return has_open_question_to_nate(item)


@dataclass(frozen=True)
class StudioCount:
    total: int
    incomplete_list: bool
    saved: int


@dataclass(frozen=True)
class StudioRequestItem:
    keeper: staff.StaffId
    item: ListItem
    asked_after_park: bool
    unread_update: UnreadUpdate | NoUnreadUpdate


def studio_request_items(failures: record_store.RecordReadFailures, *,
                         aliases: dict[Path, list[staff.StaffId]] | None = None) -> list[StudioRequestItem]:
    """Read current rows and decode only records without a usable row."""
    return display_projected_list_records(
        lambda row: StudioRequestItem(row.summary.keeper, row.studio.display, row.studio.facts["asked_after_park"],
                                      published_unread_update(row.studio.facts)),
        lambda keeper, item, _: StudioRequestItem(keeper, settled_item(item), asked_after_park(item), unread_update(item)),
        sources=failures, aliases=aliases)


def _wait_answers(item: ListItem, members: staff.StaffSnapshot) -> set[str]:
    """Name each ask and question that keeps the item in Needs me. An empty name is an answer to the item."""
    waits = {ask.ask_id for ask in needs_me_asks(item, members)}
    questions: set[str] = set()
    if has_open_question_to_nate(item):
        for exchange in displayed_exchanges(item):
            if (exchange.direction is list_exchange.Direction.QUESTION_TO_NATE
                    and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN):
                waits.add(exchange.source_key)
                questions.add(exchange.question.strip())
    sentence = separate_needs_me_sentence(item, members)
    if not waits or ItemMark.NEEDS_ME in item.marks and sentence and sentence not in questions:
        waits.add("")
    return waits


def studio_count(open_actions: int, questions: set[tuple[staff.StaffId, int]], members: staff.StaffSnapshot, *,
                 answers: Mapping[tuple[staff.StaffId, int], frozenset[str]] | None = None) -> StudioCount:
    """Count each action, each Go request and each remaining item that needs nate.

    `answers` names the asks of each item whose saved answer waits. `saved` counts the Go requests and items that they answer.
    """
    folders: dict[Path, list[staff.StaffId]] = {}
    failures = record_store.RecordReadFailures()
    rows = studio_request_items(failures, aliases=folders)
    aliases = {alias: names[0] for names in folders.values() for alias in names[1:]}
    stops = {(aliases.get(keeper, keeper), number) for keeper, number in questions}
    given: dict[tuple[staff.StaffId, int], frozenset[str]] = {}
    for (keeper, number), names in (answers or {}).items():
        place = aliases.get(keeper, keeper), number
        given[place] = given.get(place, frozenset()) | names
    moment = now()
    total, saved = open_actions, 0
    for row in rows:
        item = row.item
        answered = given.get((row.keeper, item.number), frozenset[str]())
        goes = go_requests(item, members)
        total += len(goes)
        saved += sum("" in answered or ask.ask_id in answered for ask in goes)
        if ((row.keeper, item.number) not in stops
                and needs_nate(item, members, parked=parking_active(item.parked_until, moment),
                               asked_after_park=row.asked_after_park)):
            total += 1
            saved += bool(answered) and ("" in answered or _wait_answers(item, members) <= answered)
    return StudioCount(total, bool(failures.unavailable), saved)


def _waits_for_nate(item: ListItem, *, parked: bool) -> bool:
    """Return True for an unparked item that waits for nate with no open question and no ask that nate can answer."""
    return (ItemMark.NEEDS_ME in item.marks and not has_open_question(item)
            and not has_open_question_to_nate(item)
            and not parked and not (open_asks(item) and answerable_asks(item, staff.snapshot())))


def go_next_step_request(go_id: str) -> str:
    """Name the next-step notice of one Go. Its own name gives it a delivery key apart from the Go."""
    return go_id + GO_NEXT_STEP


def _next_step_notice(keeper: staff.StaffId, request: str, done: str, item: ListItem, *, form_words: str = "") -> PageFeedback:
    """Ask the item's producer for the next step and save the producer as the recipient.

    `done` names what nate did, such as "nate read". A Mark read keeps its page words in `form_words`,
    so a retry matches the page request.
    """
    members = staff.snapshot()
    producer = members.by_id(item.producer)
    name = shlex.quote(producer.name if producer is not None else item.producer)
    default_keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
    keeper_option = "" if default_keeper is not None and keeper == default_keeper.id else f" --keeper {shlex.quote(keeper)}"
    words = (f"Studio: {done} item {item.number}, so it is now {item.state.value}. Write its next step: "
             + f"`{_LAUNCHER} update --id {item.id}{keeper_option} --source {name} --next-step \"<step>\"`.")
    return PageFeedback(request, words, action="read",
                        form_words=form_words, recipient=item.producer)


def _page_requests(item: ListItem) -> dict[str, PageActivity]:
    requests: dict[str, PageActivity] = {}
    for entry in item.log:
        content = entry.what
        if isinstance(content, PageActivity):
            identity = content.request if isinstance(content, (PageRequest, PageFeedback)) else content.request.request
            requests[identity] = content
    return requests


def feedback_requests(item: ListItem) -> dict[str, PageFeedback]:
    """Read the latest delivery state for each request from the item log."""
    grants = {ask.go_id for ask in item.asks if ask.go_id}
    return {request: saved for request, saved in _page_requests(item).items() if isinstance(saved, PageFeedback)
            and not (saved.action == "follower-start" and saved.state == "sent")
            and (saved.state == "sent" or (go_id := next_step_go_id(request)) is None or go_id in grants)}


def has_park_receipt(item: ListItem, request: str) -> bool:
    """Check whether this exact Park request saved."""
    saved = _page_requests(item).get(request_id(request))
    return isinstance(saved, (PageRequest, PageFeedback)) and saved.action == "park"


def has_mark_read_receipt(item: ListItem, request: str, words: str) -> bool:
    """Check the saved action and words for this Mark read."""
    return previous_page_request(item, PageRequest(request, "read", words)) is not NoPageRequest.ABSENT


def remove_receipt(item: ListItem, request: str) -> PageRequest | PageFeedback | NoPageRequest:
    """Find the receipt even if Remove saved without a notice."""
    saved = _page_requests(item).get(request_id(request))
    if isinstance(saved, (PageRequest, PageFeedback)) and saved.action == "remove":
        return saved
    return NoPageRequest.ABSENT


def unpark_no_change_reason(item: ListItem, request: str) -> UnparkNoChangeReason:
    """Read the original reason from an Unpark receipt."""
    saved = _page_requests(item).get(request_id(request))
    if isinstance(saved, UnparkNoChangeReceipt):
        return saved.reason
    if isinstance(saved, PageRequest) and saved.action == "unpark":
        # Older receipts do not record why the request made no change.
        return UnparkNoChangeReason.NO_ACTIVE_PARKING
    raise ListError("the List item has no Unpark receipt for this request")


def _action_words_feedback(item: ListItem, request: str, recipient: staff.StaffId, words: str, *,
                           label: str = "feedback", origin: PageNoticeOrigin = PageNoticeOrigin.LIST_PAGE) -> PageFeedback:
    source = "List command" if origin is PageNoticeOrigin.CLI else "Studio"
    message = new_item_dialog.append_feedback(f"{source}: {label} for item {item.number}.", words)
    return PageFeedback(request + "-words", message, state="sent" if origin is PageNoticeOrigin.CLI else "pending",
                        action="action-words", recipient=recipient, form_words=words, origin=origin)


def action_words_notice(item: ListItem, request: str) -> PageFeedback | NoPageRequest:
    """Find the saved words or the existing notice that carries them."""
    notices = feedback_requests(item)
    copy = notices.get(request + "-words")
    if copy is not None and copy.action == "action-words":
        return copy
    notice = notices.get(request)
    if notice is not None and not notice.assignment_notice and notice.has_user_words:
        return notice
    return NoPageRequest.ABSENT


def _publish_priority_words(store: record_store.NumberedRecords, item: ListItem,
                            notice: PageFeedback, previous: PageFeedback | NoPageRequest) -> ListItem:
    source = TOP_PRIORITY_SOURCE if notice.origin is PageNoticeOrigin.CLI else PAGE_SOURCE
    if previous is NoPageRequest.ABSENT:
        log = (*item.log, ItemChange(now(), notice, source))
    else:
        log = tuple(replace(entry, what=notice) if entry.what == previous
                    and (is_page_source(entry.source) or entry.source == source) else entry
                    for entry in item.log)
    changed = replace(item, log=log)
    try:
        _save(store, changed)
    except AtomicDurabilityUnconfirmed:
        changed = list_records.load(store.owner, item.id)
        if feedback_requests(changed).get(notice.request) != notice:
            raise
        sync_folder(store.folder())
    return changed


def _prepare_priority_words(store: record_store.NumberedRecords, item: ListItem,
                            request: str, words: str, *,
                            origin: PageNoticeOrigin = PageNoticeOrigin.LIST_PAGE) -> tuple[ListItem, PageFeedback]:
    notice = _action_words_feedback(item, request, item.producer, words, origin=origin,
                                    label="set top priority" if origin is PageNoticeOrigin.CLI else "feedback")
    key = staff.PriorityRequestKey(change_keys.review_delivery_key(store.path(item.id), item.id, notice.request))
    prepared = replace(save_words_recipients(item, notice), priority=PriorityWordsRequest(PriorityWordsSave.PREPARED, key))
    return _publish_priority_words(store, item, prepared, NoPageRequest.ABSENT), prepared


def _settle_priority_words(store: record_store.NumberedRecords, item: ListItem, notice: PageFeedback,
                           command: staff.ApplyPriorityRequest | staff.RefuseUnappliedPriority) -> PageFeedback:
    priority = notice.priority
    if not isinstance(priority, PriorityWordsRequest) or priority.save is not PriorityWordsSave.PREPARED:
        return notice
    if command is staff.RefuseUnappliedPriority.REQUEST:
        # Keep the prepared record if its writer stopped after replacing the file.
        sync_folder(store.folder())
    try:
        outcome = staff.settle_priority_request(priority.delivery_key, command)
    except OSError:
        if (command is staff.RefuseUnappliedPriority.REQUEST or notice.origin is PageNoticeOrigin.LIST_PAGE
                or has_priority_start(item, notice.request.removesuffix("-words"))):
            # A page save and a start request are repeated. The repeat finishes this write with the same staff receipt.
            raise
        # Resolve a lost writer reply under the same staff transaction lock.
        outcome = staff.settle_priority_request(priority.delivery_key, staff.RefuseUnappliedPriority.REQUEST)
    settled = replace(notice, priority=replace(priority, save=PriorityWordsSave(outcome.value)))
    _ = _publish_priority_words(store, item, settled, notice)
    return settled


def save_priority_words(keeper: staff.StaffId, identity: str, request: str, words: str, *,
                        assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
                        origin: PageNoticeOrigin = PageNoticeOrigin.LIST_PAGE) -> PriorityWordsSubmission:
    """Prepare the words before changing priority."""
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        if origin is PageNoticeOrigin.CLI and item.state is ItemState.CLOSED:
            raise ActionChanged(f"{item.id} is Closed. Only an open item can be the top priority item.")
        if assigned_to is not AllItems.INCLUDED and item.producer != assigned_to:
            raise ListError(f"{item.id} is assigned to another producer")
        previous = action_words_notice(item, request)
        if isinstance(previous, PageFeedback):
            if not picture_links.same_request_words((previous.form_words, words)):
                raise ListError("this request already has different words")
            # The browser and the server repeat a save that stopped before the priority write. A settled refusal stays final.
            if (origin is PageNoticeOrigin.LIST_PAGE and item.state is not ItemState.CLOSED
                    and isinstance(previous.priority, PriorityWordsRequest)
                    and previous.priority.save is PriorityWordsSave.PREPARED
                    and previous.recipient == item.producer):
                apply = staff.ApplyPriorityRequest(item.producer, staff.TopItem(item.number))
                settled = _settle_priority_words(store, item, previous, apply)
                return PriorityWordsSubmission(settled, new_request=True)
            settled = _settle_priority_words(store, item, previous, staff.RefuseUnappliedPriority.REQUEST)
            return PriorityWordsSubmission(settled, new_request=False)
        item, prepared = _prepare_priority_words(store, item, request, words, origin=origin)
        command = (staff.RefuseUnappliedPriority.REQUEST if item.state is ItemState.CLOSED else
                   staff.ApplyPriorityRequest(item.producer, staff.TopItem(item.number),
                                              keep_revision=origin is PageNoticeOrigin.CLI))
        settled = _settle_priority_words(store, item, prepared, command)
        return PriorityWordsSubmission(settled, new_request=True)


def recover_priority_words(keeper: staff.StaffId, identity: str, request: str, *,
                           unprepared: UnpreparedPriorityWords | RefuseUnpreparedPriorityWords = UnpreparedPriorityWords.KEEP_UNKNOWN,
                           wait: bool = False) -> PageFeedback | NoPageRequest:
    """Resolve a priority request under the same lock as the original POST."""
    current = action_words_notice(list_records.load(keeper, identity), request)
    if isinstance(current, PageFeedback) and (not isinstance(current.priority, PriorityWordsRequest)
                                               or current.priority.save is not PriorityWordsSave.PREPARED):
        return current
    if current is NoPageRequest.ABSENT and unprepared is UnpreparedPriorityWords.KEEP_UNKNOWN:
        return current
    store = item_store(keeper)
    with exclusive(store.lock_path(), wait=wait) as locked:
        if locked is LockResult.BUSY:
            return current
        item = list_records.load(keeper, identity)
        notice = action_words_notice(item, request)
        if notice is NoPageRequest.ABSENT:
            if unprepared is UnpreparedPriorityWords.KEEP_UNKNOWN:
                return notice
            item, notice = _prepare_priority_words(store, item, request, unprepared.words)
        return _settle_priority_words(store, item, notice, staff.RefuseUnappliedPriority.REQUEST)


def previous_page_request(
        item: ListItem, request: PageRequest) -> PageActivity | NoPageRequest:
    previous = _page_requests(item).get(request_id(request.request), NoPageRequest.ABSENT)
    if previous is NoPageRequest.ABSENT and item.conversation is not None:
        message = next((message for message in item.conversation.messages
                        if message.local_question and message.request == request.request), None)
        if message is not None:
            previous = QuestionRequestReceipt(PageRequest(message.request, "question", message.words),
                                              message.local_question, bool(message.reply_to))
    if previous is not NoPageRequest.ABSENT:
        if isinstance(previous, PageFeedback) and previous.action == "read":
            # A Mark read notice keeps the page words in form_words.
            key = PageRequest(previous.request, "read", previous.form_words)
        elif isinstance(previous, PageFeedback):
            key = previous.key()
        elif isinstance(previous, PageRequest):
            key = previous
        else:
            key = previous.request
        if key.action == request.action == "park" and request.parked_until is not NoTimestamp.UNSET:
            target = key.parked_until
            if target is NoTimestamp.UNSET:
                recorded = [change.fields.get("parked_until", NoTimestamp.UNSET) for entry in item.log
                            if isinstance(change := entry.what, PageParkingChange) and change.request == key.request]
                if len(recorded) == 1:
                    target = request_parking(recorded[0])
            if target != request.parked_until:
                raise ListError("this request already has a different parking time")
            if not picture_links.same_request_words((key.form_words, request.form_words)):
                raise ListError(list_records.REQUEST_USED_REFUSAL)
        elif key.action == request.action and request.action in ("unpark", "unpause"):
            if not picture_links.same_request_words((key.form_words, request.form_words)):
                raise ListError(list_records.REQUEST_USED_REFUSAL)
        elif not key.matches(request):
            raise ListError(list_records.REQUEST_USED_REFUSAL)
    return previous


def _save_page_request(store: record_store.NumberedRecords, keeper: staff.StaffId,
                       item: ListItem, request: PageRequest) -> ListItem:
    try:
        _save(store, item)
    except AtomicDurabilityUnconfirmed:
        published = list_records.load(keeper, item.id)
        if previous_page_request(published, request) is NoPageRequest.ABSENT:
            raise
        return published
    return item


class NoQuestionAnswerer(StrEnum):
    ABSENT = "absent"


@dataclass(frozen=True)
class NoListKeeper:
    """No current producer row has the List producer ID; the cause names the key and a command."""
    cause: str


@dataclass(frozen=True)
class _QuestionAnswerer:
    """The caller and the active List producer ID, if available."""
    member: staff.StaffRow
    list_keeper: staff.StaffId | NoListKeeper


class ListQuestionRoute(Enum):
    CURRENT = "use the current route for an older form"


ListQuestionSignature = NewType("ListQuestionSignature", str)


@dataclass(frozen=True)
class ListQuestionReceiver:
    recipient: staff.StaffId | question_record.KeeperForUnavailableProducer
    name: str
    followup: bool = False

    @property
    def identity(self) -> staff.StaffId:
        return self.recipient.keeper if isinstance(self.recipient, question_record.KeeperForUnavailableProducer) else self.recipient

    @property
    def signature(self) -> ListQuestionSignature:
        fallback = self.recipient.producer if isinstance(self.recipient, question_record.KeeperForUnavailableProducer) else ""
        route = (self.identity, self.name, fallback)
        signed = (*route, "followup") if self.followup else route
        return ListQuestionSignature(hashlib.sha256(json.dumps(signed).encode()).hexdigest())


@dataclass(frozen=True)
class ListQuestionStore:
    keeper: staff.StaffId
    ask_request: PageRequest | NoPageRequest = NoPageRequest.ABSENT
    answerer: _QuestionAnswerer | NoQuestionAnswerer = NoQuestionAnswerer.ABSENT
    ask_recipient: staff.StaffId | ListQuestionRoute = ListQuestionRoute.CURRENT
    followup: bool = False

    def questions(self, item: str) -> tuple[question_record.Question, ...]:
        current = list_records.load(self.keeper, item)
        if isinstance(self.ask_request, PageRequest):
            # The shared allocator reserves IDs of resolved questions through its answer field.
            archived = tuple(replace(entry.what.question, answer=question_record.Answer(
                "Closed with the item.", entry.time.isoformat()))
                for entry in current.log if isinstance(entry.what, QuestionClosed))
            # Reserve the IDs of questions sent to a different recipient.
            questions = tuple(replace(question, answer=question_record.Answer(
                "Sent to a different recipient.", question.asked_at))
                if question.answer is None and question.words == self.ask_request.words
                and self.ask_recipient is not ListQuestionRoute.CURRENT
                and question.recipient_id(self.keeper) != self.ask_recipient else question
                for question in current.questions)
            return (*questions, *archived)
        return _reply_questions(current)

    def add(self, item: str, question: question_record.Question) -> None:
        # ask_question holds the List lock from the receipt check through this write.
        assert isinstance(self.ask_request, PageRequest)
        current = list_records.load(self.keeper, item)
        self.save_request(replace(current, questions=(*current.questions, question)), self.ask_request, question)

    def save_request(self, item: ListItem, request: PageRequest, question: question_record.Question) -> None:
        moment = now()
        before = item
        if self.followup and item.state in (ItemState.NEW, ItemState.ANSWERED):
            item = _move_question(item, QuestionMove.FOLLOW_UP, ItemState.WORKING, moment, PAGE_SOURCE)
        if self.followup:
            item = with_marks(_clear_unread(item), item.marks - {ItemMark.NEW_ANSWER})
        receipt = ItemChange(moment, QuestionRequestReceipt(request, question.question_id, self.followup), PAGE_SOURCE)
        store = item_store(self.keeper)
        changed = replace(item, log=(*item.log, receipt))
        if before.state is not changed.state:
            changed = _work_change(store, before, changed, moment, PAGE_SOURCE)
        _ = _save_page_request(store, self.keeper, changed, request)

    def require_answerer(self, current: ListItem, question_id: str) -> _QuestionAnswerer:
        question = next((question for question in _reply_questions(current) if question.question_id == question_id), None)
        if question is None or question.answer is not None:
            raise ActionChanged("This item has no open question with that id.")
        answerer = self.answerer
        allowed = (self.keeper, current.owner, *_question_agents(current, question, self.keeper))
        if answerer is NoQuestionAnswerer.ABSENT or answerer.member.id not in (*allowed, answerer.list_keeper):
            raise question_record.AnswerRefused("Only the question recipient, the item producer or the List producer can answer.")
        return answerer

    def set_answer(self, item: str, question_id: str, answer: question_record.Answer) -> None:
        _ = self.require_answerer(list_records.load(self.keeper, item), question_id)
        key = console_text.key_for_identity("reply", f"list/{self.keeper}/{item}/{question_id}")
        # List 2495: an answer to a question of nate is never refused. A failed text saves in its simple form.
        answer = replace(answer, text=console_text.settle(answer.text, "reply", key=key).words)
        store = item_store(self.keeper)
        with locked_store(self.keeper) as locked:
            current = list_records.load(self.keeper, item)
            answerer = self.require_answerer(current, question_id)
            conversation = message_conversation(current, self.keeper)
            if conversation is not None and (target := next(
                    (message for message in conversation.messages if message.local_question == question_id), None)) is not None:
                saved = save_message(
                    self.keeper, item, sender=answerer.member.id, action=list_exchange.ConversationAction.REPLY,
                    words=answer.text, reply_to=target.id, request=f"reply/{question_id}", log_source=answerer.member.name,
                    answered_at=datetime.fromisoformat(answer.answered_at), locked_store=locked)
                if saved is not None:
                    console_text.clear_refusal(key)
                    return
            questions = tuple(replace(saved, answer=answer) if saved.question_id == question_id else saved
                              for saved in _reply_questions(current) if saved.question_id == question_id or saved in current.questions)
            moment = now()
            if current.state is ItemState.CLOSED:
                asked = next(q.asked_at for q in questions if q.question_id == question_id)
                moment = _answer_event_time(current, datetime.fromisoformat(asked), moment)
            entry = ItemChange(moment, QuestionAnswered(question_id), answerer.member.name)
            changed = replace(current, questions=questions, updated=moment, unread_since=moment, log=(*current.log, entry))
            if current.state is not ItemState.CLOSED and isinstance(current.question_kind, QuestionItemKind):
                if current.question_kind is not QuestionItemKind.TO_NATE or not _waits_for_question_followup(changed):
                    if current.question_kind is QuestionItemKind.TO_NATE:
                        changed = _record_marks(changed, changed.marks - {ItemMark.NEEDS_ME}, moment, answerer.member.name)
                    changed = _move_question(changed, QuestionMove.REPLY, ItemState.ANSWERED, moment, answerer.member.name)
            elif changed.state in MARKABLE_STATES:
                changed = _record_marks(changed, changed.marks | {ItemMark.NEW_ANSWER}, moment, answerer.member.name)
            try:
                _save(store, changed)
            except AtomicDurabilityUnconfirmed:
                if list_records.load(self.keeper, item) != changed:
                    raise
        console_text.clear_refusal(key)
        file_exchange = cast(Callable[[staff.StaffId, ListItem], None],
                             import_module("scripts.review_links.answer_sources").file_saved_list)
        file_exchange(self.keeper, changed)


def _check_list_producer_available(member: staff.StaffRow) -> bool:
    try:
        _ = session_pane.session_place(member.current_session)
    except (session_pane.NoSuchTarget, OSError, session_pane.HerdrFailure, ValueError):
        return False
    return True


@dataclass(frozen=True)
class _ListProducerAvailabilityObservation:
    checked_at: float
    available: bool


class _UncheckedListProducer(Enum):
    UNCHECKED = "availability has not been checked"


class _NoListProducerCheck(Enum):
    ABSENT = "no availability check runs"


class _ListProducerSessionAvailability:
    def __init__(self, session: staff.StaffId) -> None:
        self.session: staff.StaffId = session
        self.lock: threading.Lock = threading.Lock()
        self.observation: _ListProducerAvailabilityObservation | _UncheckedListProducer = _UncheckedListProducer.UNCHECKED
        self.running: threading.Event | _NoListProducerCheck = _NoListProducerCheck.ABSENT


def _list_producer_check_wait_seconds() -> float:
    return conf.read_or_repository("review_links", missing_keys_from_repository=True).number(
        "list_producer_check_wait_seconds")


class ListProducerAvailabilityCache:
    """Reuse a recent check for the same producer and session. A slow check does not hold the page."""

    def __init__(self) -> None:
        self._sessions: dict[staff.StaffId, _ListProducerSessionAvailability] = {}
        self._lock: threading.Lock = threading.Lock()

    def check(self, member: staff.StaffRow, *, max_age: float) -> bool:
        with self._lock:
            entry = self._sessions.get(member.id)
            if entry is None or entry.session != member.current_session:
                entry = _ListProducerSessionAvailability(member.current_session)
                self._sessions[member.id] = entry
        with entry.lock:
            observed = entry.observation
            if isinstance(observed, _ListProducerAvailabilityObservation) and monotonic() - observed.checked_at < max_age:
                return observed.available
            finished = entry.running
            if isinstance(finished, _NoListProducerCheck):
                finished = entry.running = threading.Event()
                threading.Thread(target=self._refresh, args=(entry, member, finished),
                                 name="List producer availability", daemon=True).start()
        _ = finished.wait(_list_producer_check_wait_seconds())
        observed = entry.observation
        # Ask checks live availability before it saves, so an unknown producer can show as available here.
        return observed.available if isinstance(observed, _ListProducerAvailabilityObservation) else True

    @staticmethod
    def _refresh(entry: _ListProducerSessionAvailability, member: staff.StaffRow, finished: threading.Event) -> None:
        try:
            entry.observation = _ListProducerAvailabilityObservation(monotonic(), _check_list_producer_available(member))
        finally:
            with entry.lock:
                entry.running = _NoListProducerCheck.ABSENT
            finished.set()


class OrdinaryQuestion(Enum):
    ASK = "ordinary question"


QUESTION_BACK_PREFIX = "question-back/"


@dataclass(frozen=True)
class QuestionBack:
    question_id: str


def open_questions_back(item: ListItem) -> tuple[QuestionRequestReceipt, ...]:
    if not item.agent_questions:
        return ()
    opened = open_question_ids(item)
    return tuple(entry.what for entry in item.log if isinstance(entry.what, QuestionRequestReceipt)
                 and entry.what.question_id in opened and entry.what.request.request.startswith(QUESTION_BACK_PREFIX))


def move_question_back(store: record_store.NumberedRecords, item: ListItem, question_id: str) -> staff.StaffId:
    """Give the open question back to the item's owner."""
    return _give_open_question(store, item, question_id,
                               ListQuestionRouting(staff.snapshot()).question_back_receiver(store.owner, item).identity)


def move_left_question(store: record_store.NumberedRecords, item: ListItem, question_id: str,
                       members: staff.StaffSnapshot) -> staff.StaffId | None:
    """Give the open question of a person who left the staff to the producer, or to the keeper without a producer."""
    receiver = ListQuestionRouting(members).receiver(store.owner, item.producer).identity
    return None if receiver not in members.rows_by_id else _give_open_question(store, item, question_id, receiver)


def _give_open_question(store: record_store.NumberedRecords, item: ListItem, question_id: str, owner: staff.StaffId) -> staff.StaffId:
    """Update the open question and its send intent under the List lock."""
    questions = tuple(replace(q, recipient=owner) if q.question_id == question_id else q for q in item.questions)
    conversation = item.conversation
    if conversation is not None:
        messages = tuple(replace(message, recipient=owner, intent=replace(message.intent, recipient=owner))
                         if message.local_question == question_id and message.intent is not None else message
                         for message in conversation.messages)
        conversation = replace(conversation, messages=messages)
        conversation = replace(conversation, turn=conversation.next_turn())
    _save(store, replace(item, questions=questions, conversation=conversation))
    return owner


class ListQuestionRouting:
    """Use one producer availability check per List read."""

    def __init__(self, members: staff.StaffSnapshot, *,
                 check_available: Callable[[staff.StaffRow], bool] = _check_list_producer_available) -> None:
        self.members: staff.StaffSnapshot = members
        self.producers: dict[staff.StaffId, staff.StaffRow] = {
            row.id: row for row in staff.active(members, "producer")
        }
        self.available: dict[tuple[staff.StaffId, bool], bool] = {}
        self._check_available: Callable[[staff.StaffRow], bool] = check_available

    def receiver(self, keeper: staff.StaffId, producer: staff.StaffId) -> ListQuestionReceiver:
        return self.name_recipient(self._recipient(keeper, producer))

    def followup_receiver(self, keeper: staff.StaffId, producer: staff.StaffId) -> ListQuestionReceiver:
        return replace(self.receiver(keeper, producer), followup=True)

    def item_followup_receiver(self, keeper: staff.StaffId, item: ListItem) -> ListQuestionReceiver:
        owner = keeper if isinstance(item.owner, UnassignedOwner) else item.owner
        return replace(self.name_recipient(self._recipient(keeper, owner, owner=True)), followup=True)

    def question_back_receiver(self, keeper: staff.StaffId, item: ListItem) -> ListQuestionReceiver:
        if isinstance(item.owner, UnassignedOwner):
            raise ActionChanged(f"{keeper}/{item.id} needs an owner for Ask question back.")
        return replace(self.name_recipient(item.owner), followup=isinstance(item.question_kind, QuestionItemKind))

    def ask_receiver(self, keeper: staff.StaffId, item: ListItem, unread_answers: frozenset[UnreadAnswerId], *,
                     shown_linked_answer: bool = False,
                     route: OrdinaryQuestion | QuestionBack = OrdinaryQuestion.ASK) -> ListQuestionReceiver:
        if isinstance(route, QuestionBack):
            if list_questions.question(item, route.question_id) not in list_questions.open_questions(item):
                raise ActionChanged("This question is no longer open.")
            return self.question_back_receiver(keeper, item)
        if question_can_ask_followup(item, unread_answers, shown_linked_answer=shown_linked_answer):
            return self.item_followup_receiver(keeper, item)
        return self.receiver(keeper, item.producer)

    def name_recipient(self, recipient: staff.StaffId | question_record.KeeperForUnavailableProducer
                       ) -> ListQuestionReceiver:
        identity = recipient.keeper if isinstance(recipient, question_record.KeeperForUnavailableProducer) else recipient
        member = self.members.by_id(identity)
        return ListQuestionReceiver(recipient, member.name if member is not None else str(identity))

    def _recipient(self, keeper: staff.StaffId, member: staff.StaffId, *, owner: bool = False
                  ) -> staff.StaffId | question_record.KeeperForUnavailableProducer:
        if member == keeper:
            return keeper
        key = (member, owner)
        if key not in self.available:
            self.available[key] = self._owner_available(member) if owner else self._available(member)
        if self.available[key]:
            return member
        return question_record.KeeperForUnavailableProducer(keeper, member)

    def _owner_available(self, identity: staff.StaffId) -> bool:
        member = self.members.by_id(identity)
        return (member is not None and not isinstance(member.exited, staff.Exited)
                and member in staff.active(self.members, member.kind) and self._check_available(member))

    def _available(self, producer: staff.StaffId) -> bool:
        member = self.producers.get(producer)
        if member is None or isinstance(member.exited, staff.Exited):
            return False
        return self._check_available(member)


def image_list_folder_keeper(identity: str) -> staff.StaffId:
    """Find the List folder that holds this item, including old folders."""
    if re.fullmatch(r"L[1-9][0-9]*", identity) is None:
        raise ListError("Use a List item id such as L324.")
    return _single_list_folder_keeper(identity, tuple(_list_folder_keepers(identity)))


def _list_folder_keepers(identity: str) -> Iterator[staff.StaffId]:
    for path in record_store.owner_state_paths(record_store.list_root(), f"list/{identity}.md", strict=True):
        yield staff.StaffId(path.parent.parent.name)


def _single_list_folder_keeper(identity: str, keepers: Collection[staff.StaffId]) -> staff.StaffId:
    if not keepers:
        raise ListError(f"No List item {identity}.")
    if len(keepers) != 1:
        raise ListError(f"More than one List folder holds {identity}.")
    return next(iter(keepers))


def image_list_keeper(identity: str) -> staff.StaffId:
    """Find the keeper and check that the List item is readable."""
    keeper = image_list_folder_keeper(identity)
    _ = list_records.load(keeper, identity)
    return keeper


def _image_answer_receipt(item: ListItem, key: str) -> ImageAnswerChange | None:
    return next((entry for entry in reversed(item.log)
                 if isinstance(entry, ImageAnswerChange) and entry.key == key), None)


def image_answer_producer(item: ListItem, key: str) -> staff.StaffId:
    """Use the producer saved with this answer when it has a List receipt."""
    receipt = _image_answer_receipt(item, key)
    return item.producer if receipt is None else receipt.producer


def _request_design_again(item: ListItem, fields: LogFields) -> ListItem:
    changed = list_design.ask_again(item)
    if changed.design != item.design:
        fields["design"] = changed.design
    return changed


def save_image_answer(keeper: staff.StaffId, identity: str, key: str, words: str, *,
                      image_id: str, approved: bool,
                      prepare: Callable[[staff.StaffId], None] | None = None) -> staff.StaffId:
    """Save the answer before delivery. Return the producer for this answer."""
    _ = request_id(key)
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        receipt = _image_answer_receipt(item, key)
        if prepare is not None:
            prepare(item.producer if receipt is None else receipt.producer)
        if receipt is not None:
            sync_folder(store.folder())
            return receipt.producer
        moment = now()
        producer = staff.snapshot().by_id(item.producer)
        producer_name = producer.name if producer is not None else item.producer
        changes: ItemChanges = {}
        # A Delivered report waits for Works or Not fixed.
        awaits_check = item.state is ItemState.DELIVERED and isinstance(list_records.ask_report(item), ListReport)
        keeps_delivery = item.state is ItemState.DELIVERED and (approved or awaits_check)
        if item.state is ItemState.DELIVERED and not keeps_delivery:
            changes["state"] = ItemState.WORKING
            if (eta := working_eta(item.eta)) != item.eta:
                changes["eta"] = eta
        state = changes.get("state", item.state)
        # The producer has no work to do if the item stays Delivered or Closed.
        if state not in (ItemState.DELIVERED, ItemState.CLOSED):
            changes["next_step"] = f"{producer_name}: {_IMAGE_ANSWER_NEXT_STEP}{image_id}"
        _require_question_move(item, QuestionMove.OTHER, state)
        picture = re.compile(r"(?<![a-z0-9])" + re.escape(image_id) + r"(?![a-z0-9])", re.IGNORECASE)
        closed_go = GoClosedInTab(moment) if approved else GoClosedNo(moment)
        asks = tuple(replace(ask, status=closed_go if isinstance(ask.details, GoRequestDetails) else AskGiven(moment, key))
                     if ask.is_open and ask.kind is not AskKind.CHOICE and (picture.search(ask.what) or picture.search(ask.why)) else ask
                     for ask in item.asks)
        # A picture answer has no List reply cutoff.
        has_unread_replies = bool(unread_reply_times(item))
        changed = replace(item if has_unread_replies else _clear_unread(item), asks=asks)
        marks = changed.marks - {ItemMark.NEEDS_ME}
        if not has_unread_replies:
            marks -= {ItemMark.NEW_ANSWER}
        changed = with_marks(changed, marks)
        log = item.log
        fields: LogFields = {**changes, **_mark_log_fields(item, changed)}
        if not approved:
            changed = _request_design_again(changed, fields)
        if fields:
            log = (*log, ItemChange(moment, FieldChange("Updated", fields), IMAGE_ANSWER_SOURCE))
        if not has_unread_replies and item.unread_since is not NoTimestamp.UNSET:
            log = (*log, ItemChange(moment, MarkedRead(), IMAGE_ANSWER_SOURCE))
        answer = ImageAnswerChange(moment, words, IMAGE_ANSWER_SOURCE, key, item.producer)
        changed = replace(_with_item_changes(changed, changes), updated=moment, log=(*log, answer))
        _save_ask_changes(store, item, _work_change(store, item, changed, moment, IMAGE_ANSWER_SOURCE))
        return answer.producer


def save_feedback(keeper: staff.StaffId, identity: str, feedback: PageFeedback) -> PageFeedback:
    """Save pending feedback and its state, mark or design changes in one locked write."""
    if not feedback.words.strip() or feedback.state != "pending":
        raise ListError("Enter a new request with feedback words.")
    store = item_store(keeper)
    with store.locked():
        item = list_records.load(keeper, identity)
        request = feedback.key()
        previous = previous_page_request(item, request)
        if isinstance(previous, PageFeedback):
            return previous
        if isinstance(previous, PageRequest):
            raise ListError("this request has no feedback to deliver")
        moment = now()
        before = item
        if ((feedback.action == "tell" or feedback.start_message)
                and item.question_kind is NoQuestionItem.ORDINARY
                and not isinstance(list_records.ask_report(item), ListReport)):
            if item.state is ItemState.DELIVERED:
                item = _start_working(item, moment, PAGE_SOURCE)
            elif ItemMark.NEEDS_ME in item.marks:
                item = with_marks(item, item.marks - {ItemMark.NEEDS_ME})
        fields = _mark_log_fields(before, item)
        if feedback.action == "tell" and item_type(item) is ItemType.PLAN:
            item = _request_design_again(item, fields)
        if fields:
            event = ItemChange(moment, FieldChange("Updated", fields), PAGE_SOURCE)
            item = replace(item, log=(*item.log, event))
        feedback = save_words_recipients(item, feedback)
        changed = replace(item, updated=moment, log=(*item.log, ItemChange(moment, feedback, PAGE_SOURCE)))
        if before.state is not changed.state:
            changed = _work_change(store, before, changed, moment, PAGE_SOURCE)
        validate_item(changed)
        _ = _save_page_request(store, keeper, changed, request)
        return feedback


def notice_replaced(item: ListItem, notice: PageFeedback) -> bool:
    """Keep the first request order even when a later log entry records a failed send."""
    if notice.action == "follower-start":
        return item.state is ItemState.CLOSED
    if notice.action not in ("park", "unpark") or notice.has_user_words:
        return False
    # The command line can park or unpark with no page request.
    if (item.parked_until is NoTimestamp.UNSET) == (notice.action == "park"):
        return True
    for request, action in reversed(_page_requests(item).items()):
        if request == notice.request:
            return False
        if isinstance(action, (PageFeedback, PageRequest)) and action.action in ("park", "unpark"):
            return True
    return False


def deliver_feedback(keeper: staff.StaffId, identity: str, request: str,
                     send: Callable[[ListItem, PageFeedback], PageFeedback], *, retry_words: bool = False,
                     wait: bool = False) -> None:
    """Claim one request in this process and release the List lock before sending.

    With `wait`, a second call returns after the running send saved its result.
    """
    store = item_store(keeper)
    claim = store.path(identity), request
    with feedback_claims_lock:
        running = feedback_claims.get(claim)
        if running is None:
            feedback_claims[claim] = threading.Event()
    if running is not None:
        if wait:
            _ = running.wait()
        return
    try:
        with store.locked():
            item = list_records.load(keeper, identity)
            feedback = feedback_requests(item).get(request)
        if feedback is None or not feedback.can_deliver():
            return
        words_retry = retry_words and feedback.carries_action_words
        if not (feedback.state == "pending"
                or (feedback.state == "alerted" and (feedback.retry_after_alert or words_retry
                                                      or feedback.action is ReportVerdict.NOT_FIXED))
                or (words_retry and feedback.action_words_unconfirmed)):
            return
        if notice_replaced(item, feedback):
            result = replace(feedback, state="sent", failed_recipients=(), alerted_to="")
        else:
            result = send(item, feedback)
        if result == feedback:
            return
        with store.locked():
            current = list_records.load(keeper, identity)
            latest = feedback_requests(current).get(request)
            if latest is None:
                return
            # The delivery result keeps the latest words after cleanup.
            if replace(latest, words=feedback.words, form_words=feedback.form_words) != feedback:
                return
            if latest.action == "follower-start" and result.state == "sent" and _new_model(keeper):
                _save(store, replace(current, log=tuple(replace(entry, what=result) if entry.what == latest else entry
                                                        for entry in current.log)))
                return
            if latest.action == "follower-start" and result.state == "sent" or latest.assignment_notice:
                # Remove the pending notice so the original edit remains the last event.
                _save(store, replace(current, log=tuple(entry for entry in current.log if entry.what != latest)))
                return
            result = replace(result, words=latest.words, form_words=latest.form_words)
            moment = now()
            if result.typed_words and result.state == "sent" and not result.action_words_unconfirmed:
                result = replace(result, delivered_at=moment)
            if (result.typed_words or result.state == "pending" or latest.studio_save_notice or latest.automatic_message
                    or latest.action in (ReportVerdict.NOT_FIXED, "unpause", "not-applied")):
                log = tuple(replace(entry, what=result) if entry.what == latest else entry for entry in current.log)
            else:
                log = (*current.log, ItemChange(moment, result, PAGE_SOURCE))
            _save(store, replace(current, updated=moment, log=log))
    finally:
        with feedback_claims_lock:
            feedback_claims.pop(claim).set()


def feedback_notice_time(item: ListItem) -> Timestamp:
    """Keep the feedback notice until the next writer adds a log entry."""
    for entry in reversed(item.log):
        if list_records.is_change_history(entry):
            continue
        if not is_page_source(entry.source):
            break
        if isinstance(entry.what, PageFeedback) and entry.what.state == "pending" and entry.what.can_deliver() and not entry.what.assignment_notice:
            return entry.time
    return NoTimestamp.UNSET


def waiting_tell(item: ListItem) -> list_records.ItemChange | None:
    """Find the latest saved Tell, until a writer other than a page adds a log entry."""
    if item.state is ItemState.CLOSED:
        return None
    for entry in reversed(item.log):
        if list_records.is_change_history(entry):
            continue
        if not is_page_source(entry.source):
            return None
        if isinstance(entry.what, PageFeedback) and entry.what.action == "tell":
            return entry
    return None


def tell_waits(item: ListItem) -> bool:
    """Tell if saved words of nate wait for the producer."""
    return item.published_tell_waits if item.published_tell_waits is not None else waiting_tell(item) is not None


@dataclass(frozen=True)
class DeliveredTell:
    """List 680: nate's Tell words reached their recipient at this time."""

    feedback: PageFeedback
    since: datetime


def delivered_tell(item: ListItem) -> DeliveredTell | None:
    """Find the waiting Tell when it reached its recipient."""
    entry = waiting_tell(item)
    if entry is None or not isinstance(entry.what, PageFeedback) or entry.what.state != "sent":
        return None
    delivered = entry.what.delivered_at
    return DeliveredTell(entry.what, delivered if isinstance(delivered, datetime) else entry.time)


def order(item: ListItem | ListSummary) -> tuple[bool, bool, float, int]:
    """Put user decisions first, unread updates next, and early checks before late checks."""
    return (ItemMark.NEEDS_ME not in item.marks, not isinstance(item.unread_since, datetime),
            item.next_check.timestamp() if isinstance(item.next_check, datetime) else float("inf"), item.number)


EFFICIENCY_TAG = Tag("efficiency")
_MOVE_NO_SENTENCE = "Needs me without a sentence (item 912 gives them)"
_MOVE_NO_PERSON = "Working without an owner or an ETA (its producer moves it to New, Blocked or Paused)"
_MOVE_NO_NUMBERS = "Blocked without item numbers"
_MOVE_EFFICIENCY = "Efficiency without the tag efficiency"
_MOVE_FREE_TAGS = "Tags that go away"


def _item_identities(store: record_store.NumberedRecords) -> list[str]:
    return sorted((path.stem for path in store.folder().iterdir() if path.suffix == ".md" and store.valid_id(path.stem)),
                  key=lambda stem: int(stem[1:]))


def _move_line(item: ListItem, members: staff.StaffSnapshot) -> str:
    producer = members.by_id(item.producer)
    return f"{item.id} ({producer.name if producer is not None else item.producer}) {item.title}"


def model_move_plan(keeper: staff.StaffId, members: staff.StaffSnapshot) -> str:
    """Say what the item model move (item 941) changes on each record. Write nothing."""
    store = item_store(keeper)
    renames: dict[str, int] = {}
    checks: dict[str, list[str]] = {heading: [] for heading in (
        _MOVE_NO_SENTENCE, _MOVE_NO_PERSON, _MOVE_NO_NUMBERS, _MOVE_EFFICIENCY, _MOVE_FREE_TAGS)}
    for identity in _item_identities(store):
        fields, _ = store.read(identity)
        item = list_records.load(keeper, identity)
        stored = fields.get("state", "")
        if stored in LEGACY_STATES:
            rename = f"{stored} -> {item.state.value}"
            renames[rename] = renames.get(rename, 0) + 1
        if item.state is ItemState.CLOSED:
            continue
        line = _move_line(item, members)
        free = [tag.text for tag in item.tags if tag != EFFICIENCY_TAG]
        for heading, applies in (
                (_MOVE_NO_SENTENCE, ItemMark.NEEDS_ME in item.marks and not item.needs_me_sentence),
                (_MOVE_NO_PERSON, item.state is ItemState.WORKING and working_without_person(item)),
                (_MOVE_NO_NUMBERS, ItemMark.BLOCKED in item.marks and not item.blocked_by),
                (_MOVE_EFFICIENCY, any(report.kind is ReportKind.EFFICIENCY for report in list_records.item_reports(item))
                 and EFFICIENCY_TAG not in item.tags),
                (_MOVE_FREE_TAGS, bool(free))):
            if applies:
                checks[heading].append(line + (f" [{', '.join(free)}]" if heading == _MOVE_FREE_TAGS else ""))
    lines = ["Item model move: dry run. No record changes.", "State renames:"]
    lines.extend(f"  {rename}: {count}" for rename, count in renames.items())
    if not renames:
        lines.append("  none")
    for heading, entries in checks.items():
        lines.append(f"{heading}: {len(entries)}")
        lines.extend("  " + entry for entry in entries)
    return "\n".join(lines) + "\n"


TYPE_MOVE_SOURCE = "item type move"
OWNER_MOVE_SOURCE = "owner-move"


def type_move(keeper: staff.StaffId, members: staff.StaffSnapshot, *, write: bool) -> str:
    """Give each item with no type its most likely type (items 941 and 753). Write only with write."""
    moves: list[tuple[ListItem, ItemType]] = []
    for identity in _item_identities(item_store(keeper)):
        item = list_records.load(keeper, identity)
        if recorded_item_type(item) is NoItemType.ABSENT:
            moves.append((item, likely_type(item.title)))
    for item, kind in moves if write else ():
        def pick(current: ListItem, _moment: datetime, kind: ItemType = kind) -> ListItem:
            return replace(current, item_type=kind)

        _ = _change(keeper, item.id, pick, FieldChange("Updated", {"item_type": kind}), TYPE_MOVE_SOURCE, unread=False)
    heading = "items changed." if write else "items change. Dry run: no record changes."
    lines = [f"Item type move: {len(moves)} {heading}"]
    for kind in list_records.OFFERED_TYPES:
        entries = [_move_line(item, members) for item, chosen in moves if chosen is kind]
        if entries:
            lines.append(f"{kind.value}: {len(entries)}")
            lines.extend("  " + entry for entry in entries)
    return "\n".join(lines) + "\n"


def _cli_owner_move(members: staff.StaffSnapshot, assignments: Sequence[str], *, write: bool) -> None:
    showrunners = staff.active(members, "showrunner")
    targets: dict[staff.StaffId, staff.StaffRow] = {}
    for assignment in assignments:
        removed, _, target = assignment.partition("=")
        if not removed or not target:
            raise ListError("Use --to REMOVED_ID=SHOWRUNNER.")
        row = members.resolve_member_reference(target)
        if (not isinstance(row, staff.StaffRow) or row not in showrunners
                or isinstance(row.exited, staff.Exited) or row.id in members.pending_retire):
            raise ListError(f"{target}: choose a live showrunner.")
        targets[staff_id(removed, "removed owner")] = row
    for entry in list_records.scan_list_records():
        item = entry.item
        owner = item.owner
        if isinstance(owner, UnassignedOwner) or members.page_name(owner, unavailable=""):
            continue
        target_row = targets.get(owner)
        destination = "no target" if target_row is None else f"{target_row.name} ({target_row.id})"
        if write and target_row is not None and not move_owner(
                entry.keeper, item.id, owner, target_row.id, source=OWNER_MOVE_SOURCE):
            destination += " (owner changed before the move)"
        title = item.title if len(item.title) <= 80 else item.title[:77] + "..."
        print(f"{item.id}  {item.state}  {title}  {owner} -> {destination}")


def mark_move(keeper: staff.StaffId, *, write: bool) -> str:
    """Convert old wait states under the List lock."""
    store = item_store(keeper)
    lines: list[str] = []
    with store.locked() if write else nullcontext():
        for identity in _item_identities(store):
            fields, body = store.read(identity)
            old = fields["state"]
            if old not in LegacyWaitState and old not in ("Waiting for nate", ItemState.ANSWERED):
                continue
            item = read_item(store, identity, fields, body)
            if item.state == old:
                continue
            marks = ordered_marks(item.marks)
            lines.append(f"{identity}  {old} -> {item.state}  {', '.join(marks) or 'No mark'}")
            if write:
                fields.update(state=item.state.value, marks=json.dumps(marks))
                if not item.needs_me_sentence:
                    _ = fields.pop("needs_me_sentence", None)
                log_fields: LogFields = {"state": item.state, "marks": item.marks}
                if words := item.needs_me_sentence:
                    log_fields["needs_me_sentence"] = words
                event = ItemChange(now(), FieldChange("Updated", log_fields), "mark-move")
                _write_projected_list_item(store, identity, fields, body.removesuffix("\n") + "\n" + _stored_log_line(event))
    return "\n".join(lines) + "\n" if lines else "unchanged\n"


def _cli_eta_move(keeper: staff.StaffId, members: staff.StaffSnapshot, *, write: bool) -> int:
    """Run one ETA move at a time. A preview takes no write lock."""
    root = record_store.state_root()
    with exclusive(root / ".list-eta-move.lock") if write and root.is_dir() else nullcontext():
        return _run_eta_move(keeper, members, root, write=write)


def _run_eta_move(keeper: staff.StaffId, members: staff.StaffSnapshot, root: Path, *, write: bool) -> int:
    keepers = [keeper]
    if root.is_dir():
        keepers.extend(staff.StaffId(path.name) for path in sorted(root.iterdir())
                       if path.is_dir() and not path.is_symlink())
    requests: dict[staff.StaffId, list[tuple[ScannedListRow, EtaMoveRequest]]] = {}
    changes: list[str] = []
    failed = False
    seen: set[Path] = set()

    def scan(store: record_store.NumberedRecords, identity: str) -> None:
        fields, body = store.read(identity)
        old = fields.get("eta", "")
        may_need_eta = (old in (EtaStatus.NOT_ASKED, EtaStatus.PENDING, EtaStatus.DELIVERED)
                        and read_stored_state(fields.get("state", "")) in
                        (ItemState.WORKING, ItemState.ANSWERED, *LegacyWaitState))
        if old not in LegacyEtaWord and not may_need_eta and "eta_move_request" not in fields:
            return
        item = read_item(store, identity, fields, body)
        eligible = (item.state is ItemState.WORKING and isinstance(item.eta, EtaStatus)
                    and ItemMark.PAUSED not in item.marks)
        request = item.eta_move_request if eligible else EtaMoveRequest.ABSENT
        needs_eta = item.state is ItemState.WORKING and working_eta(item.eta) != item.eta
        convert = (old in LegacyEtaWord and item.state is not ItemState.CLOSED) or needs_eta
        if convert and eligible:
            request = (EtaMoveRequest.CHECK_WAIT
                       if old == LegacyEtaWord.WAITING_FOR_NATE and ItemMark.NEEDS_ME not in item.marks
                       else EtaMoveRequest.NAME_ETA)
        if convert:
            fields.update(eta=EtaStatus.NO_ETA_YET, eta_kind="time or status")
            event = ItemChange(now(), FieldChange("Updated", {"eta": EtaStatus.NO_ETA_YET}), "List 2233 ETA move")
            body = body.removesuffix("\n") + "\n" + _stored_log_line(event)
        if write and (convert or request != item.eta_move_request):
            if request is EtaMoveRequest.ABSENT:
                _ = fields.pop("eta_move_request", None)
            else:
                fields["eta_move_request"] = request
            _write_projected_list_item(store, identity, fields, body)
        if convert:
            label = identity if store.owner == keeper else f"{store.owner}/{identity}"
            changes.append(f"{label}  {old} -> {EtaStatus.NO_ETA_YET}")
        if request is not EtaMoveRequest.ABSENT:
            owner = members.by_id(item.owner) if not isinstance(item.owner, UnassignedOwner) else None
            recipient = item.producer if owner is None or owner.awaits_legacy_removal else owner.id
            requests.setdefault(recipient, []).append((ScannedListRow(store.owner, item), request))

    for current in keepers:
        store = item_store(current)
        physical = list_folder_identity(current)
        if physical in seen or not physical.is_dir():
            continue
        seen.add(physical)
        try:
            with store.locked() if write else nullcontext():
                for identity in _item_identities(store):
                    try:
                        scan(store, identity)
                    except (OSError, ListError) as error:
                        print(f"the_list: ETA move skipped {current}/{identity}. {error}", file=sys.stderr)
                        failed = True
        except (OSError, ListError) as error:
            print(f"the_list: ETA move for {current} stopped. {error}", file=sys.stderr)
            failed = True
    print("ETA move." if write else "ETA move: dry run. No record changes or messages.")
    print("\n".join(changes) or "unchanged")
    for recipient, items in requests.items():
        member = members.by_id(recipient)
        name = member.name if member is not None else str(recipient)
        name_eta: list[str] = []
        check_wait: list[str] = []
        for row, request in items:
            item = row.item
            labels = check_wait if request is EtaMoveRequest.CHECK_WAIT else name_eta
            label = item.id if row.keeper == keeper else f"{row.keeper}/{item.id}"
            command = start_eta_command(row.keeper, item.id)
            assign = "\nAssign an owner first." if item.owner is UnassignedOwner.NOT_RECORDED else ""
            labels.append(f"{label} {item.title}{assign}\n`{command}`")
        lines: list[str] = []
        if name_eta:
            lines.extend(("name an ETA", *name_eta))
        if check_wait:
            lines.extend(("this item said Waiting for nate: if it waits for a word of nate, "
                          + "file the question on the item; if not, name an ETA", *check_wait))
        words = "\n".join(lines)
        print(f"\nRequest for {name}\n{words}", flush=True)
        if not write:
            continue
        if member is None or member.awaits_legacy_removal:
            print(f"the_list: ETA move request for {name} remains pending. No active staff row can receive it.",
                  file=sys.stderr)
            continue
        try:
            _ = _send_assignment_notice(member, words, accept_deferred=True)
        except (OSError, ListError, subprocess.SubprocessError) as error:
            print(f"the_list: ETA move request for {name} failed. {error}", file=sys.stderr)
            failed = True
            continue
        for row, request in items:
            store = item_store(row.keeper)
            try:
                with store.locked():
                    fields, body = store.read(row.item.id)
                    if fields.get("eta_move_request") == request:
                        del fields["eta_move_request"]
                        _write_projected_list_item(store, row.item.id, fields, body)
            except (OSError, ListError) as error:
                print(f"the_list: could not clear the ETA move request for {row.keeper}/{row.item.id}. {error}",
                      file=sys.stderr)
                failed = True
    return int(failed)


def _cli_item_eta(item: ListItem, state: ItemState) -> str:
    if ItemMark.PAUSED in item.marks:
        return "—"
    return eta_text(working_eta(item.eta) if state is ItemState.WORKING else item.eta)


def table(keeper: staff.StaffId, *, include_closed: bool = False, include_parked: bool = False) -> str:
    return _format_table(records(keeper, include_closed=include_closed, tolerate_read_errors=True),
                         staff.snapshot(), include_parked=include_parked)


def _format_table(items: Sequence[ListItem], record: staff.StaffSnapshot, *, include_parked: bool,
                  show_latest_status: bool = False) -> str:
    moment = now()
    today = moment.astimezone(user_zone()) if show_latest_status else moment
    visible = [item for item in items if include_parked or not parking_active(item.parked_until, moment)]
    visible.sort(key=order)
    columns = ("#", "Owner", "Producer", "Item", "State", "Next step", "ETA", "Update")
    if show_latest_status:
        columns += ("Latest status",)
    lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
    for item in visible:
        owner = record.by_id(item.owner) if not isinstance(item.owner, UnassignedOwner) else None
        state = _state_with_marks(item)
        if item.state is not ItemState.CLOSED:
            for ask in open_asks(item):
                if isinstance(ask.details, ChoiceDetails):
                    state += f" · {ask.what} ({' / '.join(ask.details.answers)})"
        if item.state is ItemState.SCHEDULED and isinstance(item.schedule, ScheduledRun):
            state += " · Starts " + schedule_time_text(item.schedule.start)
        elif item.state is ItemState.SCHEDULED and isinstance(item.schedule, ScheduledSeries):
            state += " · Starts " + schedule_time_text(item.schedule.first.start)
            state += " · " + item.schedule.describe()
            next_run = item.schedule.next_run()
            state += " · next " + schedule_time_text(next_run.run.start) if isinstance(next_run, SeriesRun) else " · no runs remain"
        if item.state != ItemState.CLOSED and isinstance(item.next_check, datetime):
            state += "; " + ("check overdue " if item.next_check < moment else "check ") + item.next_check.isoformat()
        if item.state != ItemState.CLOSED and isinstance(item.next_check, CheckCondition):
            state += "; check: " + item.next_check.text
        if item.parked_until is ParkUntilDelivered.DELIVERED:
            state += "; parked until delivered"
        elif isinstance(item.parked_until, datetime) and item.parked_until > moment:
            state += "; parked until " + parking_date(item.parked_until, user_zone())
        producer = record.by_id(item.producer)
        cells = (str(item.number), owner.name if owner is not None else item.owner,
                 producer.name if producer is not None else item.producer, item.title, state,
                 item.next_step, _cli_item_eta(item, item.state), "●" if isinstance(item.unread_since, datetime) else "—")
        if show_latest_status:
            status = item.latest_status
            status_time = item.latest_status_time
            if status and isinstance(status_time, datetime):
                status += " · " + list_time(status_time, today)
            cells += (status,)
        lines.append("| " + " | ".join(" ".join(cell.split()).replace("|", "\\|") for cell in cells) + " |")
    return "\n".join(lines)


def producer_id(members: staff.StaffSnapshot, reference: str) -> staff.StaffId:
    """Resolve a producer name or fixed staff id; refuse every other staff row."""
    matches = [row for row in staff.active(members, "producer") if reference in (row.id, row.name)]
    if len(matches) != 1:
        raise ListError("producer must name one producer staff row by name or staff id")
    return matches[0].id


# Each text option with a length limit: its limit in the_list.conf, and its unit in a refusal.
_LIMITED_TEXTS = {
    "title": ("--title", "max_chars.title", "characters"),
    "latest_status": ("--latest-status", "max_chars.latest_status", "characters"),
    "next_step": ("--next-step", "max_chars.next_step", "characters"),
    "description": ("--description", "max_chars.latest_status", "characters"),
    "evidence": ("--evidence", "max_chars.evidence_line", "characters per line"),
    "add_evidence": ("--add-evidence", "max_chars.evidence_line", "characters per line"),
}


def text_limit_words(*fields: str) -> str:
    """Name the length limit of each text field, or of the given fields, for a refusal (List 2474).

    A correction can make another field longer, so a List refusal names every limit. A limit that cannot be read
    is left out: these words add no refusal.
    """
    settings = conf.read_or_repository("the_list", missing_keys_from_repository=True)
    limits: list[str] = []
    for field in fields or _LIMITED_TEXTS:
        option, key, unit = _LIMITED_TEXTS[field]
        with suppress(conf.Unusable):
            limits.append(f"{option} {settings.value(key, conf.positive_whole, recover_invalid=False)} {unit}")
    return f"Keep the length limits: {', '.join(limits)}." if limits else ""


def _cli_text_limit_failures(changes: ItemChanges, add_evidence: str, *, saved_title: str | None) -> dict[str, str]:
    """Return the length refusal of each field over its limit. A title is checked only when it changes."""
    failures: dict[str, str] = {}
    if ((title := changes.get("title")) is not None and title != saved_title
            and (failure := title_limit_failure(title, page=False))):
        failures["title"] = failure
    lengths: list[tuple[str, int]] = []
    for field, value in (("latest_status", changes.get("latest_status")), ("next_step", changes.get("next_step")),
                         ("description", changes.get("description"))):
        if value is not None:
            lengths.append((field, len(value)))
    if "evidence" in changes:
        lengths.append(("evidence", max(map(len, changes["evidence"].splitlines()), default=0)))
    if add_evidence:
        lengths.append(("add_evidence", len(add_evidence)))
    if not lengths:
        return failures
    settings = conf.read("the_list")
    for field, length in lengths:
        option, key, unit = _LIMITED_TEXTS[field]
        limit = settings.origin(key, conf.positive_whole)
        if not isinstance(limit, conf.UsableLiveValue):
            raise ListError(f"{option} needs a valid {key} in {settings.source}")
        if length > limit.value:
            failures[field] = f"{option} limit is {limit.value} {unit}. write it for nate: two short sentences"
    return failures


def _cli_state(value: str) -> str:
    if value in LegacyWaitState or value in (ItemMark.NEW_ANSWER, "Waiting for nate"):
        word = ItemMark.NEEDS_ME.value if value == "Waiting for nate" else value
        raise argparse.ArgumentTypeError(f'Use --mark "{word}".')
    return ItemState.SCHEDULED.value if value == "scheduled" else value


def _cli_mark_edit(args: argparse.Namespace) -> MarkEdit:
    return MarkEdit(frozenset(cast(list[ItemMark] | None, args.mark) or ()),
                    frozenset(cast(list[ItemMark] | None, args.clear_mark) or ()))


# List 1114: nate, Dec 1: "tasks should be able to have anyone as their owner". The Studio already takes these kinds.
OWNER_KINDS: tuple[staff.Kind, ...] = ("showrunner", "unit", "producer")
OWNER_REFUSAL = "owner must name a showrunner, unit or producer staff id"


def _cli_changes(args: argparse.Namespace, members: staff.StaffSnapshot) -> ItemChanges:
    options = cast(dict[str, object], vars(args))
    changes: ItemChanges = {}
    text_fields: tuple[Literal["title", "unit", "next_step", "latest_status", "evidence", "done_when",
                               "needs_me_sentence"], ...] = (
        "title", "unit", "next_step", "latest_status", "evidence", "done_when", "needs_me_sentence")
    for key in text_fields:
        value = options.get(key)
        if isinstance(value, str):
            changes[key] = value
    description = options.get("description")
    if isinstance(description, str):
        changes["description"] = _description_text(description)
    owner_id = options.get("owner")
    if isinstance(owner_id, str):
        if owner_id in UnassignedOwner:
            changes["owner"] = UnassignedOwner(owner_id)
        else:
            owner = members.by_id(staff.StaffId(owner_id))
            if owner is None or owner.kind not in OWNER_KINDS:
                raise ListError(OWNER_REFUSAL)
            changes["owner"] = owner.id
    producer = options.get("producer")
    if isinstance(producer, str):
        changes["producer"] = producer_id(members, producer)
    kind = options.get("item_type")
    if isinstance(kind, str):
        changes["item_type"] = read_item_type(kind)
    state, next_check, eta, requested = (options.get(key) for key in ("state", "next_check", "eta", "requested_by"))
    if isinstance(state, str):
        changes["state"] = ItemState(state)
    if isinstance(next_check, str):
        changes["next_check"] = next_check_value(next_check)
    earliest = options.get("not_before")
    if isinstance(earliest, str) and earliest != "none":
        changes["not_before"] = scheduled_time(earliest)
    if isinstance(eta, str):
        changes["eta"] = _cli_eta(eta)
    if isinstance(requested, str):
        changes["requested_by"] = read_requester(requested)
    blocked_by, related_to = options.get("blocked_by"), options.get("related_to")
    if isinstance(blocked_by, list):
        dependencies: list[ItemDependency] = []
        for text in cast(list[str], blocked_by):
            number, condition = text.split(":", 1)
            dependencies.append(ItemDependency(int(number.removeprefix("L").removeprefix("#")), condition))
        changes["blocked_by"] = tuple(dependencies)
    if isinstance(related_to, list):
        changes["related_to"] = tuple(int(text.removeprefix("L").removeprefix("#")) for text in cast(list[str], related_to))
    return changes


def _cli_review_texts(changes: ItemChanges, add_evidence: str) -> list[tuple[str, str]]:
    fields = [
        ("title", changes.get("title", "")), ("next_step", changes.get("next_step", "")),
        ("latest_status", changes.get("latest_status", "")), ("evidence", changes.get("evidence", "")),
        ("done_when", changes.get("done_when", "")), ("add_evidence", add_evidence),
        ("needs_me_sentence", changes.get("needs_me_sentence", "")), ("description", changes.get("description", "")),
    ]
    eta, next_check = changes.get("eta"), changes.get("next_check")
    if isinstance(eta, EtaDescription):
        fields.append(("eta", eta.text))
    if isinstance(next_check, CheckCondition):
        fields.append(("next_check", next_check.text))
    fields.extend((f"blocked_by/{dependency.number}", dependency.condition) for dependency in changes.get("blocked_by", ()))
    return fields


_SETTINGS_MARK = "settings:"


def _draft_marks(record: Path) -> set[str]:
    """Read the marks of a draft. A parallel call can remove the file, so a missing file has no marks."""
    with suppress(FileNotFoundError):
        return set(record.read_text(encoding="utf-8").split())
    return set()


def _lock_add_drafts(folder: Path) -> AbstractContextManager[LockResult]:
    """Lock all add drafts of one caller."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return exclusive(folder.with_suffix(".lock"))


@dataclass(frozen=True)
class NewItemDraft:
    """The refusal draft of one new item, and the file that lets the next call of its caller find it.

    The title tells one item from another. A call with another title can be an edit of a refused item or a
    different item. It takes the shared texts. The earlier draft keeps its settings until they expire.
    """
    key: review.QuestionKey
    record: Path
    marks: frozenset[str]
    # The draft that holds the refusal: this draft, or an earlier one with another title.
    refused_key: review.QuestionKey
    refused_record: Path
    refusals: tuple[review.QuestionKey, ...]

    def keep(self) -> None:
        """Keep the draft after a refusal, so that the edited call uses its one refusal."""
        try:
            with _lock_add_drafts(self.record.parent):
                refused_at = now().timestamp()
                marks = {f"{mark.partition('@')[0]}@{refused_at}" if mark.startswith(_SETTINGS_MARK) else mark
                         for mark in _draft_marks(self.record) | self.marks}
                write_text_atomic(self.record, "\n".join(sorted(marks)) + "\n", new_file_mode=0o600)
                if self.refused_record != self.record:
                    console_text.keep_refusal(console_text.draft_field_key(self.key, "title"))
                    self._take_marks()
        except OSError as error:
            print(f"Could not keep the List add draft. {error}", file=sys.stderr)

    def forget(self, review_keys: list[review.QuestionKey]) -> None:
        """Clear the refusal of this item after its save. The refusal of an item with another title stays."""
        with suppress(OSError), _lock_add_drafts(self.record.parent):
            if self.refused_record != self.record:
                self._take_marks()
                return
            for key in review_keys:
                console_text.clear_refusal(key)
            self.record.unlink(missing_ok=True)

    def _take_marks(self) -> None:
        """Take only shared texts. Remove the earlier draft when no text stays."""
        left = _draft_marks(self.refused_record) - {mark for mark in self.marks if not mark.startswith(_SETTINGS_MARK)}
        if any(not mark.startswith(_SETTINGS_MARK) for mark in left):
            write_text_atomic(self.refused_record, "\n".join(sorted(left)) + "\n", new_file_mode=0o600)
            return
        for key in console_text.draft_field_refusals(self.refused_key):
            console_text.clear_refusal(key)
        self.refused_record.unlink(missing_ok=True)


def _new_item_draft(keeper: staff.StaffId, caller: staff.StaffId | list_exchange.Nate, changes: ItemChanges,
                    add_evidence: str) -> NewItemDraft:
    """Find the refused draft that this add edits, or start a new draft (List 2474).

    The same title comes first, then the same status, then another shared text, then equal settings.
    """
    from scripts.notify import review

    settings = tuple(str(changes.get(name, "")) for name in ("owner", "unit", "item_type", "requested_by", "related_to"))
    settings_mark = _SETTINGS_MARK + review.question_part_digest(("settings", *settings))
    texts = {field[0]: review.question_part_digest(field) for field in _cli_review_texts(changes, add_evidence) if field[1].strip()}
    marks = frozenset({settings_mark, *texts.values()})
    folder = review.state_path() / "console-refusals" / "new-items" / review.question_part_digest(("list-field", keeper, caller))

    def key(record: Path) -> review.QuestionKey:
        return console_text.draft_key("list-field", keeper, "new", caller, record.name)

    saved: list[tuple[Path, set[str]]] = []
    config = conf.read_or_repository("the_list", missing_keys_from_repository=True)
    cutoff = (now() - timedelta(minutes=config.whole("refused_add.settings_keep_minutes"))).timestamp()
    with _lock_add_drafts(folder):
        for path in sorted(folder.glob("[!.]*")):
            with suppress(OSError, ValueError):
                kept: set[str] = set()
                for mark in _draft_marks(path):
                    if not mark.startswith(_SETTINGS_MARK):
                        kept.add(mark)
                    else:
                        # Old settings marks have no refusal time.
                        setting, _, refused_at = mark.partition("@")
                        if not refused_at:
                            continue
                        moment = float(refused_at)
                        if not math.isfinite(moment):
                            raise ValueError("Invalid refusal time")
                        if moment > cutoff:
                            kept.add(setting)
                saved.append((path, kept))
        title, status = ({digest for name, digest in texts.items() if name == field} for field in ("title", "latest_status"))
        record = next((path for path, kept in saved if title & kept), folder / review.question_part_digest(sorted(marks)))
        refused = next((path for wanted in (title, status, set(texts.values()), {settings_mark})
                        for path, kept in saved if wanted & kept), record)
        refused_key = key(refused)
        refusals = tuple(console_text.draft_field_refusals(refused_key))
        return NewItemDraft(key(record), record, marks, refused_key, refused, refusals)


def _review_cli_fields(draft: NewItemDraft | review.QuestionKey, changes: ItemChanges, add_evidence: str = "", *,
                       saved_title: str | None = None) -> list[review.QuestionKey]:
    """Refuse a call one time at most, with all findings at once. Return the keys to clear after a save.

    After one refusal, skip the sentence limit and the model. Keep all other checks (List 2474).
    A call that sends a field with an earlier refusal gets no model review. A save clears the
    refusals of the fields it sends, so a refused field that a later call omits passes when it comes back.
    A new item clears every refusal of its draft.
    The refusal ends with one line that names each length limit and each fixed rule, so the corrected call can keep them.
    """
    fields = _cli_review_texts(changes, add_evidence)
    limits = _cli_text_limit_failures(changes, add_evidence, saved_title=saved_title)
    draft_key = draft.refused_key if isinstance(draft, NewItemDraft) else draft
    sent = [(name, words, console_text.draft_field_key(draft_key, name)) for name, words in fields if words.strip()]
    keys = [key for _, _, key in sent]
    if isinstance(draft, NewItemDraft):
        spent = bool(draft.refusals)
        keys.extend(draft.refusals)
    else:
        spent = bool(console_text.draft_field_refusals(draft))
    reasons: list[str] = []
    # Check every field so a refusal in this call does not hide feedback for later fields.
    for name, words, key in sent:
        limit = limits.get(name, "")
        outcome = (console_text.check_corrected_list_field(words) if spent else
                   console_text.check(words, "list field", key=key, caller_refused=bool(limit)))
        if found := " ".join(filter(None, (limit, console_text.refusal_reason(outcome, "list field", name_fixed_rules=False)))):
            reasons.append(f"{name}: {found}")
    if reasons:
        # The command prints the refusal on one line, so the last finding ends before the limits start.
        findings = "\n".join(reasons)
        end = "" if findings.endswith((".", "?", "!")) else "."
        raise ListError("\n".join(filter(None, (findings + end, text_limit_words(), console_text.FIXED_RULES))))
    return keys


def _cli_schedule_edits(args: argparse.Namespace) -> ScheduleChanges:
    options = cast(dict[str, object], vars(args))
    edits: ScheduleChanges = {}
    start, words, rule = options.get("start"), options.get("do"), options.get("repeat")
    if isinstance(start, str):
        edits["start"] = scheduled_time(start)
    if isinstance(words, str):
        edits["words"] = words
    if isinstance(rule, str):
        edits["repeat"] = repeat_rule.parse(rule) if rule else RemoveRepeat.KEEP_ONE_RUN
    return edits

def _skip_unreadable(_keeper: staff.StaffId, _identity: str) -> bool:
    return True


def _cli_answer_keepers(args: argparse.Namespace, record: staff.StaffSnapshot, caller: staff.StaffRow
                        ) -> tuple[staff.StaffId | NoListKeeper, staff.StaffId]:
    """Return the List producer and the producer whose List has the item."""
    answer_keeper = _active_list_keeper(record)
    return answer_keeper, _record_keeper(answer_keeper, caller.id, cast(str, args.id), cast(staff.StaffId | None, args.keeper),
                                         policy=_KeeperRouting.CALLER_FIRST)


def _cli_answer(args: argparse.Namespace, record: staff.StaffSnapshot, caller: staff.StaffRow) -> int:
    """Save an answer. A refusal gives the words back, with each command that can save them."""
    try:
        # The save of a question on a change prints its own reason.
        if _save_cli_answer(args, record, caller) == 0:
            return 0
    except new_item_answer.AnswerNotOnList as error:
        print(f"the_list: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 1
    except (ValueError, staff.StaffRefused, OSError) as error:
        print(f"the_list: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
    commands: tuple[str, ...] | None = None
    # The refusal must show its words, also when the item cannot be read.
    with suppress(ValueError, staff.StaffRefused, OSError):
        _, keeper = _cli_answer_keepers(args, record, caller)
        commands = _answer_commands(keeper, list_records.load(keeper, cast(str, args.id)), cast(str, args.question))
    print(new_item_answer.refused_answer(cast(str, args.text), commands), file=sys.stderr)
    return 1


def _answer_commands_without_caller(args: argparse.Namespace) -> tuple[str, ...]:
    """Return the commands that can save the words. When the item cannot be read, return the command that was refused."""
    identity, question, keeper = cast(str, args.id), cast(str, args.question), cast(staff.StaffId | None, args.keeper)
    with suppress(ValueError, staff.StaffRefused, OSError):
        place = keeper or list_producer_row(staff.snapshot()).id
        return _answer_commands(place, list_records.load(place, identity), question)
    return (question_answer_command(keeper, identity, question),)


def _save_cli_answer(args: argparse.Namespace, record: staff.StaffSnapshot, caller: staff.StaffRow) -> int:
    identity, question = cast(str, args.id), cast(str, args.question)
    answer_keeper, keeper = _cli_answer_keepers(args, record, caller)
    answerer = _QuestionAnswerer(caller, answer_keeper)
    text = new_item_answer.checked_text(cast(str, args.text), cast(str, args.new_item), keeper=keeper)
    item = list_records.load(keeper, identity)
    if (change := _change_of_question(item, question)) is not None:
        answer_change = cast(Callable[[list[str]], int], import_module("scripts.review_links.change_page").main)
        return answer_change(["answer-question", "--item", change, "--question", question, "--text", text])
    if (report := _named_report(item, question)) is not None:
        _require_open_wait(report, question)
        _ = answer_native_question(keeper, item, report, text, caller, record)
        print(f"answered {item.id}")
        return 0
    native = next((native for native in native_questions(item) if native.question.question_id == question), None)
    listed = next((row for row in _reply_questions(item) if row.question_id == question), None)
    native_saved = listed_saved = f"answered {item.id}"
    if native is not None and listed is not None:
        # The two questions have the same ID, so the output names the one that got the answer.
        native_saved += f': the question from New item, "{native.question.words}"'
        listed_saved += f': the List question, "{listed.words}"'
    native_first = (native is not None and native in waiting_native_questions(item)
                    and caller in _question_answerers(keeper, item, native, record))
    if item.conversation is not None and not native_first:
        prior = next((message for message in item.conversation.messages
                      if message.request == f"reply/{question}"), None)
        key = console_text.key_for_identity("reply", f"list/{keeper}/{identity}/{question}")
        if prior is not None and prior.sender == caller.id and prior.words == console_text.saved_form(text, key):
            print(listed_saved)
            return 0
    # An agent on the New item route answers that question first. An archived List question also accepts an answer.
    can_answer = listed is not None and listed.answer is None
    if native is not None and (native_first or not can_answer
                               or _repeats_native_answer(keeper, item, native, text, caller)):
        _ = answer_native_question(keeper, item, native, text, caller, record)
        print(native_saved + (f". A List question with the ID {question} is still open. "
                              + "Answer it with the same command and other words." if question in open_question_ids(item) else ""))
        return 0
    result = question_answers.answer(ListQuestionStore(keeper, answerer=answerer), identity, question, text)
    if isinstance(result, question_answers.AnswerRefused):
        raise ListError(_answer_refusal(item, question, result.reason))
    print(listed_saved)
    return 0


def _cli_queue(args: argparse.Namespace, record: staff.StaffSnapshot, caller: staff.StaffRow) -> int:
    """Run queue, move or start for any staff session; the log names the caller."""
    list_keeper = record_store.list_keeper_row(conf.read_or_repository("console"), record, ListError)
    identity = _cli_item_id(cast(str, args.id))
    keeper = _record_keeper(list_keeper.id, caller.id, identity, cast(staff.StaffId | None, args.keeper),
                            policy=_KeeperRouting.CONFIGURED)
    command = cast(str, args.command)
    if command == "take":
        take = cast(Callable[[staff.StaffId, str, staff.StaffRow], str],
                    import_module("scripts.production.owner_work").take_output)
        print(take(keeper, identity, caller))
        return 0
    if command == "question-withdraw":
        question_id = cast(str, args.question)
        _ = withdraw_question(keeper, identity, caller, question_id, cast(str, args.reason))
        print(f"withdrew {question_id} on {identity}")
        return 0
    if command in ("question", "found-work"):
        words, request = cast(str, args.words), cast(str, args.request)
        if command == "question":
            work = cast(str, args.work)
            if work not in ("waits", "continues"):
                raise ListError("Choose waits or continues.")
            q = ask_question(keeper, identity, caller, words, waits=work == "waits", request=request)
        else:
            value, separator, reason = cast(str, args.recommend).partition(":")
            if not separator or not reason.strip():
                raise ListError("Give the recommendation and its reason.")
            try:
                target = ItemType(cast(str, args.item_type))
                choice = list_records.FoundWorkAnswer(value)
            except ValueError as error:
                raise ListError("Choose a valid found work type and recommendation.") from error
            subject = list_records.FoundWork(cast(str, args.title), words, cast(str, args.done_when),
                                             target, choice, reason.strip())
            q = found_work(keeper, identity, caller, subject, request=request)
        print(f"asked {q.question_id} on {identity}")
        return 0
    if command.startswith("design-"):
        run = cast(str, args.run)
        if command == "design-ready":
            if finish_design(keeper, identity, run):
                print("ready")
            else:
                print("unchanged: " + list_design.value(list_records.load(keeper, identity)))
            return 0
        if command == "design-take":
            _ = take_design(keeper, identity, caller.id, run)
        else:
            _ = restart_design(keeper, identity, caller.id, cast(str, args.ended), run)
        print(f"started {run}")
        return 0
    if command == "queue":
        item = queue_item(keeper, identity, top=cast(bool, args.top), source=caller.name)
        print(f"{identity} Queued for {item.owner}")
    elif command == "move":
        target = _cli_item_id(cast(str, args.before))
        move_before(keeper, identity, target)
        print(f"{identity} before {target}")
    else:
        changes: ItemChanges = {}
        if (eta := cast(str | None, args.eta)) is not None:
            changes["eta"] = _cli_eta(eta)
        if (group := cast(str | None, args.work_group)) is not None:
            changes["work_group"] = group
        item = start_item(keeper, identity, changes, source=caller.name)
        print(f"{identity} {item.state.value}")
    return 0


def _cli_item_id(text: str) -> str:
    """Accept an item number with or without its L prefix."""
    return f"L{text}" if text.isascii() and text.isdecimal() else text


_assignment_request: ContextVar[str] = ContextVar("assignment_request", default="")


def _send_assignment_notice(recipient: staff.StaffRow, text: str, *, urgent: bool = False,
                            accept_deferred: bool = False, once_key: str = "") -> AssignmentDelivery | PendingAssignment | AssignmentFailure:
    """An urgent notice passes the recipient's review hold at once."""
    once_key = once_key or _assignment_request.get()
    if once_key.startswith("list-follower:"):
        send = cast(Callable[[staff.StaffId, str, str], AssignmentDelivery | PendingAssignment | AssignmentFailure],
                    import_module("scripts.review_links.list_page").send_start_notice)
        return send(recipient.id, text, once_key)
    if urgent and once_key:
        review_send_options = cast(Callable[[str, str], tuple[str, ...]],
                                   import_module("scripts.review_links.change_page").review_send_options)
        delivery = review_send_options(once_key, recipient.id)
    else:
        delivery = ("--key", once_key, "--once-per-key") if once_key else ()
    remaining = operation_deadline.remaining()
    result = session_send.send_words(text, "--to", recipient.id, "--recipient-kind", recipient.kind,
                                     "--from", list_sender_name(staff.snapshot()), *delivery, urgent=urgent,
                                     timeout=None if math.isinf(remaining) else remaining)
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if (isinstance(outcome, send_result.ConfirmedSendOutcome)
            and (outcome.header.outcome in ("sent", "kept", "skipped")
                 or accept_deferred and outcome.header.outcome in ("queued", "held", "pending"))):
        return AssignmentDelivery.ACCEPTED
    raise ListError((result.stderr or result.stdout).strip() or "message delivery failed")


def _question_close_notice_due(item: ListItem,
                               close: update_registration.ListQuestionWithdrawal,
                               asker: staff.StaffId) -> bool:
    return asker != close.caller and item.closed == close.closed_at


def _question_close_notice_receipt(reservation: Path, closed_at: datetime) -> tuple[Path, str]:
    return reservation.with_suffix(".close-notice"), f"list-question-close:{reservation.name}:{closed_at.isoformat()}"


def _saved_question_close_notice(receipt: Path, once_key: str) -> bool:
    with suppress(FileNotFoundError):
        return receipt.read_text(encoding="utf-8").strip() == once_key
    return False


def _question_close_notice_pending(item: ListItem, reservation: Path, close: update_registration.ListQuestionWithdrawal,
                                   asker: staff.StaffId, members: staff.StaffSnapshot) -> bool:
    if not _question_close_notice_due(item, close, asker) or members.by_id(asker) is None:
        return False
    receipt, once_key = _question_close_notice_receipt(reservation, close.closed_at)
    with suppress(FileNotFoundError):
        _ = receipt.with_suffix(".close-notice-pending").stat()
        return True
    return not _saved_question_close_notice(receipt, once_key)


def _notify_question_asker(item: ListItem, reservation: Path,
                           close: update_registration.ListQuestionWithdrawal,
                           asker: staff.StaffId | list_exchange.Nate, members: staff.StaffSnapshot) -> None:
    if isinstance(asker, list_exchange.Nate) or not _question_close_notice_due(item, close, asker):
        return
    recipient = members.by_id(asker)
    if recipient is None:
        return
    asker_name = recipient.name
    caller = members.by_id(close.caller)
    caller_name = caller.name if caller is not None else close.caller
    receipt, once_key = _question_close_notice_receipt(reservation, close.closed_at)
    pending = receipt.with_suffix(".close-notice-pending")
    with ExitStack() as locks:
        try:
            _ = locks.enter_context(exclusive(receipt.with_suffix(".close-notice.lock")))
            sent = _saved_question_close_notice(receipt, once_key)
            if not sent:
                # Keep the journal until the notice receipt directory is durable.
                write_bytes_atomic(pending, (once_key + "\n").encode(), mode=0o600)
                message = (f"{caller_name} withdrew the question on List item {item.number}: {item.title}\n"
                           f"{_withdrawal_source(close, members)}'s closing words:\n{item.closing_words}")
                _ = _send_assignment_notice(recipient, message, once_key=once_key)
        except (ListError, OSError, subprocess.SubprocessError, UnicodeError) as error:
            details = " ".join(str(error).splitlines())
            raise ListError(f"{item.id} close is saved. Repeat the close to send only the notice to {asker_name}. "
                            + details) from error
        try:
            if sent:
                sync_folder(receipt.parent)
            else:
                write_text_atomic(receipt, once_key + "\n", new_file_mode=0o600)
            _clear_exchange_journal(pending)
        except OSError as error:
            raise ListError(f"{item.id} was closed. Could not save the notice receipt for {asker_name}. {error}") from error


def _assignment_targets(item: ListItem, keeper: staff.StaffId, caller: staff.StaffId | list_exchange.Nate, members: staff.StaffSnapshot
                        ) -> Iterator[tuple[str, ItemOwner, staff.StaffRow | None, str]]:
    producer = next((row for row in staff.active(members, "producer") if row.id == item.producer), None)
    owner = next((row for kind in ("showrunner", "unit") for row in staff.active(members, kind) if row.id == item.owner),
                 None)
    producer_owner = any(row.id == item.owner for row in staff.active(members, "producer"))
    showrunner = ("The item has no assigned showrunner." if owner is None
                  else f"Its showrunner is {owner.name}." if base_kind(owner.kind) == "showrunner" else f"Its owner is {owner.name}.")
    item_text = f"item {item.number}: {item.title}"
    options = _producer_options(keeper, scheduled=item.state is ItemState.SCHEDULED)
    update_options = ", ".join(f"`{option}`" for option in options)
    source = shlex.quote(producer.name if producer is not None else item.producer)
    notices = (
        ("producer", item.producer, producer, f"You are the producer of {item_text}. {showrunner}\n"
         + f"Run `{_LAUNCHER} list --all --latest-status` to read it. "
         + f"Run `{_LAUNCHER} update --id {item.id} --source {source}` to update it. Use any of {update_options}."),
        ("showrunner", item.owner, owner, f"The saved assignment for {item_text} needs a new producer."
         if producer is None else f"{producer.name} is the producer of {item_text}. "
         + f"Send design questions on this item to {producer.name}."),
    )
    for role, reference, recipient, message in notices:
        if role == "producer" and item.producer == caller:
            continue
        if role == "showrunner" and producer_owner:
            continue
        yield role, reference, recipient, message


def _producer_notices(item: ListItem, keeper: staff.StaffId, caller: staff.StaffId | list_exchange.Nate,
                      members: staff.StaffSnapshot) -> tuple[PageFeedback, ...]:
    if item.producer == keeper:
        return ()
    return tuple(PageFeedback(secrets.token_hex(16), message, recipient=recipient.id,
                              action="producer-assignment" if role == "producer" else "owner-assignment")
                 for role, _, recipient, message in _assignment_targets(item, keeper, caller, members) if recipient is not None)


def deliver_assignment(keeper: staff.StaffId, identity: str, notice: PageFeedback, members: staff.StaffSnapshot) -> None:
    """Send the saved words with the same key after a restart."""
    def send(item: ListItem, saved: PageFeedback) -> PageFeedback:
        target = saved.recipient_id(keeper)
        if saved.action == "scheduled-assignment":
            from scripts.production import producer_map

            owner = members.by_id(item.owner) if not isinstance(item.owner, UnassignedOwner) else None
            current = target == item.producer or (owner is not None and producer_map.showrunner_of(owner, members).id == target)
        else:
            current = target == (item.producer if saved.action == "producer-assignment" else item.owner)
        if saved.action == "start-assignment" and item.state is not ItemState.WORKING:
            current = False
        if not current:
            return replace(saved, state="sent")
        recipient = members.by_id(target)
        if recipient is None:
            raise ListError("the recipient has no current staff row")
        words = saved.words
        if saved.action == "producer-assignment" and recipient not in staff.active(members, "producer"):
            raise ListError(_NO_CURRENT_PRODUCER_ROW)
        if saved.action == "owner-assignment":
            if not any(recipient in staff.active(members, kind) for kind in ("showrunner", "unit")):
                raise ListError("the owner has no current showrunner or unit staff row")
            if not any(row.id == item.producer for row in staff.active(members, "producer")):
                words = f"The saved assignment for item {item.number}: {item.title} needs a new producer."
        token = _assignment_request.set(saved.request)
        try:
            if saved.action == "scheduled-assignment":
                _ = _send_assignment_notice(recipient, words, urgent=True)
            else:
                _ = _send_assignment_notice(recipient, words)
        finally:
            _assignment_request.reset(token)
        return replace(saved, state="sent")

    deliver_feedback(keeper, identity, notice.request, send)


def notify_producer_assignment(item: ListItem, previous_producer: staff.StaffId, keeper: staff.StaffId, *,
                               caller: staff.StaffId | list_exchange.Nate) -> int:
    """Send the notices for a saved producer assignment."""
    if item.producer in (keeper, previous_producer):
        return 0
    notify_producer = item.producer != caller
    try:
        members = staff.snapshot()
    except (ValueError, staff.StaffRefused, OSError) as error:
        unsent = "The producer and showrunner notices were" if notify_producer else "The showrunner notice was"
        raise ListError(f"{item.id} was saved. {unsent} not sent. {error}") from error
    status = 0
    for role, reference, recipient, message in _assignment_targets(item, keeper, caller, members):
        try:
            if recipient is None:
                if role == "producer":
                    raise ListError(_NO_CURRENT_PRODUCER_ROW)
                if isinstance(reference, UnassignedOwner):
                    raise ListError("the item has no assigned showrunner")
                raise ListError("the owner has no current showrunner or unit staff row")
            action = "producer-assignment" if role == "producer" else "owner-assignment"
            saved = next((entry.what for entry in reversed(item.log) if isinstance(entry.what, PageFeedback)
                          and entry.what.action == action and entry.what.recipient == reference), None)
            if saved is None:
                _ = _send_assignment_notice(recipient, message)
            else:
                deliver_assignment(keeper, item.id, saved, members)
        except (ListError, OSError, subprocess.SubprocessError, UnicodeError) as error:
            details = " ".join(str(error).splitlines())
            print(f"the_list: {item.id} was saved. The {role} notice to {reference} failed. {details}", file=sys.stderr)
            status = 1
    return status


class _GoalArguments(argparse.Namespace):
    action: str = ""
    item: str = ""
    blocked: str = ""
    faster: str = ""
    keeper: staff.StaffId | None = None


def _set_goal(producer: staff.StaffId, identity: str, *, keeper: staff.StaffId) -> str:
    with item_store(keeper).locked(), goal.locked(producer):
        saved = goal.load(producer)
        item = list_records.load(keeper, identity)
        if item.producer != producer:
            raise ListError(f"{item.id} is assigned to another producer.")
        if saved is goal.NoGoal.UNSET or not _same_list_item(saved["keeper"], saved["item"], keeper, item.id):
            saved = goal.GoalRecord(keeper=keeper, item=item.id, blocked="", faster="", noted_at="")
        goal.write_goal(producer, saved)
        return goal.save(producer, saved, _goal_status(item))


def _refresh_goal(producer: staff.StaffId, *, note: tuple[str, str] | None = None) -> str:
    with goal.locked(producer):
        saved = goal.load(producer)
        if saved is goal.NoGoal.UNSET:
            if note is not None:
                raise ListError(saved.value)
            goal.clear_card(producer)
            return saved.value
        item = list_records.load(saved["keeper"], saved["item"])
        if item.producer != producer:
            if note is not None:
                raise ListError(f"{item.id} is assigned to another producer.")
            return goal.save(producer, saved, goal.ItemAvailability.UNAVAILABLE)
        if note is not None:
            blocked, faster = note
            validate_one_line(blocked, "Blocked by")
            validate_one_line(faster, "Faster if")
            saved["blocked"] = blocked.strip()
            saved["faster"] = faster.strip()
            saved["noted_at"] = now().isoformat(timespec="seconds")
            goal.write_goal(producer, saved)
        return goal.save(producer, saved, _goal_status(item))


@admitted
def goal_main(argv: list[str] | None = None) -> int:
    """Run the producer's main goal command."""
    parser = argparse.ArgumentParser(description=goal.__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    mark = actions.add_parser("set", help="mark one List item as your main goal")
    _ = mark.add_argument("item", help="the List item ID, such as L1")
    _ = mark.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + _CALLER_FIRST_HELP)
    _ = actions.add_parser("card", help="refresh and print your main goal card")
    note = actions.add_parser("note", help="write the blocker and what can make work faster")
    _ = note.add_argument("--blocked", required=True, help="what blocks the main goal")
    _ = note.add_argument("--faster", required=True, help="what can make work faster")
    args = parser.parse_args(argv, namespace=_GoalArguments())
    try:
        members = staff.snapshot()
        producer = members.by_current_session(staff.caller_identity())
        if producer is None or producer not in staff.active(members, "producer"):
            raise ListError("Run this command in a producer session.")
        if args.action == "set":
            keeper = _record_keeper(_active_list_keeper(members), producer.id, args.item, args.keeper,
                                    policy=_KeeperRouting.CALLER_FIRST)
            card = _set_goal(producer.id, args.item, keeper=keeper)
        elif args.action == "note":
            card = _refresh_goal(producer.id, note=(args.blocked, args.faster))
        else:
            card = _refresh_goal(producer.id)
        print(card)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"goal: {error}", file=sys.stderr)
        return 1
    return 0


_KEEPER_HELP = "the staff ID of the record keeper"
_CALLER_FIRST_HELP = " (defaults to your folder if it holds the item, else the List producer's)"


class _KeeperRouting(StrEnum):
    CALLER_FIRST = "caller-first"
    CONFIGURED = "configured"


def _active_list_keeper(members: staff.StaffSnapshot) -> staff.StaffId | NoListKeeper:
    """Give the List producer ID, or keep the cause for a refusal that needs the default route."""
    try:
        return list_producer_row(members).id
    except ListError as error:
        return NoListKeeper(str(error))


def _record_keeper(list_keeper: staff.StaffId | NoListKeeper, caller: staff.StaffId, identity: str,
                   chosen: staff.StaffId | None, *, policy: _KeeperRouting) -> staff.StaffId:
    """Select the List folder for the command.

    The locked write checks the caller against the saved record.
    """
    if chosen is not None:
        if not item_store(chosen).folder().is_dir():
            raise ListError(f"no List folder for keeper {chosen}")
        return chosen
    if policy is _KeeperRouting.CALLER_FIRST:
        own = item_store(caller)
        if own.valid_id(identity) and os.path.lexists(own.path(identity)):
            return caller
    if isinstance(list_keeper, NoListKeeper):
        raise ListError(f"Default List routing needs the List producer: {list_keeper.cause} Or pass --keeper <staff id>.")
    return list_keeper


def _parser(prog: str, argv: list[str]) -> argparse.ArgumentParser:
    if argv[:1] == ["update"]:
        options = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        _ = options.add_argument("--keeper", type=staff.StaffId)
        selected, _ = options.parse_known_args(argv[1:])
        chosen = cast(staff.StaffId | None, selected.keeper)
        return _parser_for_keeper(prog, chosen)
    return _parser_for_keeper(prog, None)


def _parser_for_keeper(prog: str, chosen: staff.StaffId | None) -> argparse.ArgumentParser:
    keepers = (chosen,) if chosen else _list_keeper_if_set()
    model = list_settings.read_model(folder(keepers[0])) if keepers else list_settings.Model.OLD
    return _model_parser(prog, model)


def _add_answer_options(answer: argparse.ArgumentParser, *, required: bool) -> None:
    _ = answer.add_argument("id", nargs=None if required else "?", default="", help="the List item ID, such as L1")
    _ = answer.add_argument("--question", required=required, default="", help="the question ID, such as Q1")
    _ = answer.add_argument("--text", required=required, default="", help="the answer to show on The List")
    _ = answer.add_argument(new_item_answer.NEW_ITEM_OPTION, default="", help=new_item_answer.NEW_ITEM_HELP)
    _ = answer.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + _CALLER_FIRST_HELP)


@cache
def _model_parser(prog: str, model: list_settings.Model) -> argparse.ArgumentParser:
    """Keep separate command choices for each model."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    scheduled = commands.add_parser("fire-scheduled", help="send the due scheduled run notices (the user unit runs it)")
    _ = scheduled.add_argument("--interval-seconds", type=float, required=True, help="the Herdr upkeep interval")
    confirm = commands.add_parser("confirm", help="confirm the current scheduled run")
    _ = confirm.add_argument("--id", required=True)
    _ = confirm.add_argument("--run", default="", help="the run ID in the start message")
    answer = commands.add_parser("answer", help="save an answer to a List question")
    _add_answer_options(answer, required=True)
    ask = commands.add_parser("ask", help="ask nate for a choice, a Go or an approval")
    _ = ask.add_argument("id", help="the List item ID, such as L1")
    _ = ask.add_argument("--kind", required=True, choices=[kind.value for kind in AskKind],
                         help="go: only when work stops until the answer; approval: work continues; choice: a question with 2 to 4 answers")
    _ = ask.add_argument("--target", required=True, help="the staff ID of the session that needs the answer")
    _ = ask.add_argument("--what", required=True, help="the question or the change that needs approval")
    _ = ask.add_argument("--why", required=True, help="why the session needs nate's word")
    _ = ask.add_argument("--answer", action="append", help="repeat for 2 to 4 choice buttons. The first is primary.")
    _ = ask.add_argument("--then", help="say what happens after the choice")
    _ = ask.add_argument("--config", action="store_true", help="the change is a settings.json, CLAUDE.md or config change")
    _ = ask.add_argument("--team", help="the staff ID of the team that needs the Go")
    _ = ask.add_argument("--stops", help="for a Go: the exact work that stops until the answer")
    _ = ask.add_argument("--command", dest="go_command", help="the refused command and reason on one line")
    for name in ("go-result", "go-close-in-tab"):
        go = commands.add_parser(name)
        _ = go.add_argument("id", help="the List item ID, such as L1")
        _ = go.add_argument("ask", help="the ask ID, such as A1")
        if name == "go-result":
            _ = go.add_argument("--state", required=True, choices=[*GoResultState, GO_NOT_STARTED],
                                help="not-started: no part of the action ran, so the Go stays valid")
            _ = go.add_argument("--result", required=True, help="the result or refusal on one line")
    _ = commands.add_parser("move-review-bugs", help="move open Review bugs to the List")
    _ = commands.add_parser("move-review-waits", help="move Waiting and Validating Review records to the List")
    _ = commands.add_parser("model-move", help="dry run: say what the item model move changes; write nothing")
    type_move_command = commands.add_parser("type-move", help="give each item with no type its most likely type")
    _ = type_move_command.add_argument("--write", action="store_true", help="save the types; without it, write nothing")
    owner_move_command = commands.add_parser("owner-move", help="find List items whose owner has no staff row")
    _ = owner_move_command.add_argument("--to", action="append", default=[], metavar="REMOVED_ID=SHOWRUNNER",
                                        help="name a showrunner for a removed owner")
    _ = owner_move_command.add_argument("--write", action="store_true", help="move the items that have a target")
    marks_move_command = commands.add_parser("mark-move", help="convert old wait states to marks")
    _ = marks_move_command.add_argument("--write", action="store_true", help="save the marks")
    eta_move_command = commands.add_parser("eta-move", help="convert retired ETA words to No ETA yet")
    _ = eta_move_command.add_argument("--write", action="store_true", help="save the ETAs and send the requests")
    withdrawal = commands.add_parser("withdraw-ask", help="withdraw an open List ask")
    _ = withdrawal.add_argument("id", help="the List item ID, such as L1")
    _ = withdrawal.add_argument("--ask", required=True, help="the ask ID, such as A1")
    _ = withdrawal.add_argument("--reason", required=True, help="why the ask is no longer needed")
    top = commands.add_parser("top-priority", allow_abbrev=False,
                              help="show, set, or clear a producer's top priority item")
    _ = top.add_argument("--id", help="the List item ID, such as L1")
    _ = top.add_argument("--clear", action="store_true", help="clear the named top priority item")
    _ = top.add_argument("--user-words", help="the words nate used to ask for this change")
    tag = commands.add_parser("tag", help="add or remove a tag")
    _ = tag.add_argument("--id", required=True)
    _ = tag.add_argument("--source")
    tag_action = tag.add_mutually_exclusive_group(required=True)
    _ = tag_action.add_argument("--add")
    _ = tag_action.add_argument("--remove")
    _ = commands.add_parser("tags", help="list tags and open item counts")
    queue = commands.add_parser("queue", help="put an item in its owner's queue, or read an owner's queue")
    _ = queue.add_argument("id", nargs="?", help="the List item ID; omit it with --owner")
    _ = queue.add_argument("--top", action="store_true", help="put the item at the top of the queue")
    _ = queue.add_argument("--owner", type=staff.StaffId, help="read this owner's Working, Queued and New items")
    _ = queue.add_argument("--json", action="store_true", help="print the read as JSON")
    queue.set_defaults(work_read=model is list_settings.Model.NEW)
    if model is list_settings.Model.NEW:
        take = commands.add_parser("take", help="take a ready item from your work")
        _ = take.add_argument("id")
        take.set_defaults(keeper=None)
    move = commands.add_parser("move", help="move a Queued item before another item in the same queue")
    _ = move.add_argument("id")
    _ = move.add_argument("--before", required=True, help="the Queued item that comes after it")
    start = commands.add_parser("start", help="start a New or Queued item: it goes to Working")
    _ = start.add_argument("id")
    _ = start.add_argument("--eta", help="the ETA, if the item has none")
    _ = start.add_argument("--work-group", help="the tip branch; items in one tip share it")
    for action, ask_help, flags in (
            ("question", "ask nate a question on an item", ("words", "work", "request")),
            ("found-work", "ask nate about found work while the plan is written; after development starts, file a New item",
             ("title", "words", "done-when", "item-type", "recommend", "request")),
            ("question-withdraw", "end your question on an item", ("question", "reason"))):
        ask_command = commands.add_parser(action, help=ask_help)
        _ = ask_command.add_argument("id")
        _ = ask_command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP)
        for flag in flags:
            _ = ask_command.add_argument("--" + flag, required=True)
    for action in ("design-take", "design-restart", "design-ready"):
        design = commands.add_parser(action)
        _ = design.add_argument("--id", required=True)
        _ = design.add_argument("--run", required=True)
        _ = design.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP)
        if action == "design-restart":
            _ = design.add_argument("--ended", required=True)
    for command in (queue, move, start):
        _ = command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + " (defaults to the List producer's)")
    for name in ("add", "update", "deliver", "not-fixed", "park", "unpark", "close", "reopen", "mark-read",
                 "clean-evidence", "link", "unlink", "list"):
        command = commands.add_parser(name)
        if name != "list":
            _ = command.add_argument("--source", required=name not in ("update", "deliver", "not-fixed"))
        if name in ("link", "unlink"):
            _ = command.add_argument("id")
            _ = command.add_argument("--review", dest="reviews", action="append", type=ReviewByShownId, default=[])
            _ = command.add_argument("--review-key", dest="reviews", action="append", type=ReviewByKey, default=[],
                                     help="use exact keys to remove links from a Closed item" if name == "unlink" else None)
        elif name == "update" and model is list_settings.Model.NEW:
            target = command.add_mutually_exclusive_group(required=True)
            _ = target.add_argument("--id")
            _ = target.add_argument("id", nargs="?", default=argparse.SUPPRESS)
            _ = command.add_argument("--not-before", help="ISO time with an offset or [IANA zone], or none")
        elif name not in ("add", "list", "clean-evidence"):
            _ = command.add_argument("--id", required=True)
        if name == "update":
            _ = command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP
                                     + ". Producers and the List producer must supply --keeper for a legacy item. "
                                     + "Owner updates refuse --keeper. They try a unique legacy folder "
                                     + "if the item is absent from the configured List folder.")
        elif name in ("deliver", "not-fixed"):
            _ = command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + " (defaults to the List producer's)")
        if name == "not-fixed":
            _ = command.add_argument("--words", required=True, help="nate's words, quoted as he said them")
            _ = command.add_argument("--reason", required=True,
                                     help="one sentence: where nate said it and why the item is not fixed")
        if name == "deliver":
            _ = command.add_argument("--how", required=True, help="one sentence: what nate can now do")
            _ = command.add_argument("--where", required=True, help="one sentence: the page, command or machine")
            _ = command.add_argument("--proof", default="",
                                     help="one sentence: the one real use that proved it; without it the item stays "
                                          + "Working as live, not proved yet")
        if name in ("add", "update"):
            _ = command.add_argument("--title", required=name == "add")
            _ = command.add_argument("--owner", required=name == "add", help="a showrunner, unit or producer staff ID")
            _ = command.add_argument("--producer")
            for key in ("unit", "next-check", "eta", "next-step", "latest-status", "evidence", "add-evidence", "done-when"):
                _ = command.add_argument("--" + key)
            _ = command.add_argument("--needs-me-sentence", help=(
                'Say what nate does in one sentence. When the answers are fixed, use "ask --kind choice".'))
            offered = list_workflows.offered_types(model)
            _ = command.add_argument("--item-type", required=name == "add", choices=[kind.value for kind in offered])
            _ = command.add_argument("--state", type=_cli_state,
                                     choices=[state.value for state in ItemState if state is not ItemState.CLOSED])
            _ = command.add_argument("--mark", choices=list_records.OFFERED_MARKS, type=ItemMark, action="append")
            _ = command.add_argument("--clear-mark", choices=list_records.OFFERED_MARKS, type=ItemMark, action="append")
            _ = command.add_argument("--start", help="ISO time with an offset or [IANA zone]")
            _ = command.add_argument("--do", help="At that time, do this")
            _ = command.add_argument("--repeat", help="RFC 5545 rule, or empty to remove the repeat")
            _ = command.add_argument("--requested-by", metavar="nate|STAFF_ID")
            _ = command.add_argument("--blocked-by", nargs="*")
            _ = command.add_argument("--related-to", nargs="*")
        if name in ("update", "park", "close"):
            _ = command.add_argument("--scope", type=ScheduleScope,
                                     choices=(ScheduleScope.THIS, ScheduleScope.FOLLOWING, ScheduleScope.ALL),
                                     default=ScheduleScope.UNSPECIFIED)
        if name == "update":
            _ = command.add_argument("--description", help="the description shown in Studio")
        if name == "add":
            _ = command.add_argument("--number", type=int)
        elif name == "park":
            _ = command.add_argument("--until", required=True, help="a date, a time with a UTC offset, or delivered")
        elif name == "close":
            _ = command.add_argument("--words", required=True)
        elif name == "list":
            _ = command.add_argument("--all", action="store_true")
            _ = command.add_argument("--include-parked", action="store_true")
            _ = command.add_argument("--latest-status", action="store_true", help="show the latest status column")
            _ = command.add_argument("--tag", action="append", default=[], help="require this tag on each result")
    return parser


def _cli_go_details(args: argparse.Namespace, kind: AskKind, record: staff.StaffSnapshot) -> AskDetails:
    team, stops = cast(str | None, args.team), cast(str | None, args.stops)
    command = cast(str | None, args.go_command)
    answers, then = cast(list[str] | None, args.answer), cast(str | None, args.then)
    if kind is AskKind.CHOICE:
        if team is not None or stops is not None or command is not None:
            raise ListError("a choice cannot use --team, --stops or --command")
        return ChoiceDetails(tuple(answers or ()), then or "")
    if answers is not None or then is not None:
        raise ListError("only a choice can use --answer or --then")
    if team is None and stops is None and command is None:
        return NoGoDetails.LEGACY if kind is AskKind.GO else NoGoDetails.APPROVAL
    if kind is AskKind.APPROVAL:
        raise ListError("an approval cannot use --team, --stops or --command")
    if team is None or stops is None:
        raise ListError("use --team and --stops together for a Go request")
    team_id = staff_id(team, "Go team")
    if record.by_id(team_id) is None:
        raise ListError("--team must name a staff id")
    return GoRequestDetails(team_id, stops, command or "")


def _ask_findings(ask: Ask) -> str:
    """Give the findings of the fixed rules that the text check of the question does not make."""
    findings: list[str] = []
    try:
        list_records.validate_ask(ask)
    except ListError as error:
        findings.append(str(error))
    if isinstance(ask.details, ChoiceDetails):
        findings.extend(console_text.fast_refusal(line, "list field") for line in (*ask.details.answers, ask.details.then))
    return "\n".join(filter(None, findings))


def _accepted_ask_lines(asks: Iterable[Ask]) -> frozenset[str]:
    """Give each line of an earlier ask in each place that a new ask can use it (List 2237)."""
    texts = {text for ask in asks for text in (ask.what, ask.why, ask.stops) if text}
    return frozenset(f"{place}{text}" for text in texts for place in ("## ", "", "- Wait: ")) | {"Choices:"}


def _cli_open_ask(args: argparse.Namespace, record: staff.StaffSnapshot, keeper: staff.StaffId, caller: staff.StaffRow,
                  kind: AskKind, details: AskDetails) -> None:
    identity = _cli_item_id(cast(str, args.id))
    target = staff.StaffId(cast(str, args.target))
    if record.by_id(target) is None:
        raise ListError("--target must name a staff id")
    what, why = cast(str, args.what), cast(str, args.why)
    key = console_text.draft_key("list-ask", keeper, identity, caller.id, kind, target)
    context = f"{why}\n\nChoices:\n- Wait: {details.stops}" if isinstance(details, GoRequestDetails) else why
    item = list_records.load(keeper, identity)
    findings = [_ask_findings(Ask("A1", kind, what, why, target, False, now(), details))]
    already_open = any(ask.kind is AskKind.CHOICE and _same_question(ask.what, what) for ask in open_asks(item))
    if kind is AskKind.CHOICE and not already_open:
        findings.append(_other_needs_me_sentence(item, what, keeper, caller.id))
    console_text.require(context, "question", identity=key, title=what, refusal=ListError, keep_title=True,
                         caller_findings="\n".join(filter(None, findings)), accepted_lines=_accepted_ask_lines(item.asks))
    result = add_ask(keeper, identity, kind=kind, target=target, what=what, why=why, config=cast(bool, args.config),
                     requester=caller.id, source=caller.name, details=details)
    opened = result if isinstance(result, Ask) else result.ask
    suffix = ""
    if isinstance(result, ChoiceAlreadyOpen):
        suffix = ", already open"
        if opened.target != target:
            suffix += " to " + record.page_name(opened.target)
        if isinstance(opened.details, ChoiceDetails) and (opened.target != target or opened.details != details):
            suffix += ", " + " / ".join(opened.details.answers)
    console_text.clear_refusal(key)
    print(f"{identity} {opened.ask_id}{suffix}")


def _check_cli_source_and_evidence(source: str | None, add_evidence: str | None) -> None:
    if source is not None and source_without_clock(source) != source:
        raise ListError("Omit the clock time from --source because the tool adds the time.")
    if add_evidence is not None:
        validate_one_line(add_evidence, "evidence to add")


def list_sender_name(record: staff.StaffSnapshot) -> str:
    """Give the List producer's name for a sender label; a message still goes when no row is found.

    The fallback label writes one anomaly line with the cause.
    """
    try:
        return list_producer_row(record).name
    except ListError as error:
        print(f"anomaly: the sender label is \"the List producer\": {error}", file=sys.stderr)
        return "the List producer"


def list_producer_row(record: staff.StaffSnapshot) -> staff.StaffRow:
    """The List producer by the rule of staff.active: a row with an exit record counts.

    Scheduled runs, confirm, answer, goal set and the sender label use this rule (List 3016).
    """
    try:
        keeper = staff.list_keeper_id()
    except staff.ListKeeperUnset as error:
        raise ListError(str(error)) from error
    rows = [row for row in staff.active(record, "producer") if row.id == keeper]
    if not rows:
        raise ListError(f"No current producer row has the List producer ID {keeper} from {staff.LIST_KEEPER_KEY}. "
                        + f"Check the row with: {staff.row_check(keeper)}")
    return rows[0]


def _cli_owner_update(args: argparse.Namespace, record: staff.StaffSnapshot, caller: ListOwnerUpdateCaller) -> None:
    options = cast(dict[str, object], vars(args))
    identity = _cli_item_id(cast(str, args.id))
    keeper = record_store.list_keeper_row(conf.read_or_repository("console"), record, ListError).id
    if not record_store.saved_path_exists(item_store(keeper).path(identity)):
        keepers = {list_folder_identity(candidate): candidate for candidate in _list_folder_keepers(identity)}
        keeper = _single_list_folder_keeper(identity, keepers.values())
    keeper = _index_keeper(keeper)
    item = list_records.load(keeper, identity)
    _check_owner_update_fields(keeper, item, (key for key, value in options.items()
                                              if key not in {"command", "id"} and value is not None
                                              and value is not ScheduleScope.UNSPECIFIED))
    changes = _cli_changes(args, record)
    # Each caller has its own refusal, so the save of another caller does not clear it (List 2474).
    review_keys = _review_cli_fields(console_text.draft_key("list-field", keeper, identity, caller.member.id), changes,
                                     saved_title=item.title)
    _ = _update(keeper, identity, changes, source=caller.member.name, assigned_to=caller,
                schedule_edits={}, delivery=DeliveryRule.FIXED, state_rules=StateRules.MODEL, members=record,
                remove_not_before=options.get("not_before") == "none")
    for key in review_keys:
        console_text.clear_refusal(key)


def _top_priority_state(keeper: staff.StaffId, item: ListItem) -> ItemState:
    if item_type(item) is ItemType.PLAN and _new_model(keeper):
        links, _ = folder_projection_links(keeper)
        return links.plans.state(item, links.references.get)
    return item.state


def _print_top_priority(item: ListItem, state: ItemState, record: staff.StaffSnapshot) -> None:
    owner = record.by_id(item.owner) if not isinstance(item.owner, UnassignedOwner) else None
    status = " ".join(item.latest_status.splitlines()) or "—"
    print(f"{item.id} {item.title}", f"State: {state.value}", f"ETA: {_cli_item_eta(item, state)}",
          f"Owner: {owner.name if owner is not None else item.owner}", f"Latest status: {status}", sep="\n")


class _NoReadableTopPriorityItem(Enum):
    ABSENT = "no readable row for the saved top priority number"


def _find_saved_top_priority(identity: str, producer: staff.StaffId) -> ScannedListRow | _NoReadableTopPriorityItem:
    """Find the producer's row or return the first row with the saved number."""
    first: ScannedListRow | _NoReadableTopPriorityItem = _NoReadableTopPriorityItem.ABSENT
    try:
        owners = sorted(record_store.state_root().iterdir())
    except OSError:
        return first
    seen: set[Path] = set()
    zone = kept_zone()
    for owner in owners:
        try:
            if not stat.S_ISDIR(owner.lstat().st_mode):
                continue
            keeper = staff.StaffId(owner.name)
            physical = list_folder_identity(keeper)
            if physical in seen:
                continue
            seen.add(physical)
            item = _load(item_store(keeper), identity, zone)
        except (OSError, ValueError, RecursionError):
            continue
        if item.producer == producer:
            return ScannedListRow(keeper, item)
        if isinstance(first, _NoReadableTopPriorityItem):
            first = ScannedListRow(keeper, item)
    return first


def _show_saved_top_priority(caller: staff.StaffRow, record: staff.StaffSnapshot) -> None:
    if isinstance(priority := caller.top_item, staff.NoTopItem):
        print(f"{caller.name} has no top priority item.")
        return
    identity = f"L{priority.number}"
    row = _find_saved_top_priority(identity, caller.id)
    if isinstance(row, _NoReadableTopPriorityItem):
        print(f"Cannot load {caller.name}'s top priority item {identity}.")
        return
    item = row.item
    if item.producer != caller.id:
        producer = record.by_id(item.producer)
        name = producer.name if producer is not None else item.producer
        print(f"{caller.name}'s top priority item {identity} now belongs to {name}.")
        return
    state = _top_priority_state(row.keeper, item)
    if state is ItemState.CLOSED:
        print(f"{caller.name}'s top priority item {identity} is Closed.")
        return
    _print_top_priority(item, state, record)


def _cli_add(args: argparse.Namespace, record: staff.StaffSnapshot, session: str, *,
             source: str, add_evidence: str | None) -> int:
    filer: staff.StaffRow | list_exchange.Nate = list_exchange.Nate.USER
    if session:
        if record.by_current_session(session) is None:
            raise ListError("the current session has no staff row")
        caller = staff.resolve_native_owner(record, session)
        family = "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"
        if not (isinstance(caller, staff.LegacyOwner)
                or isinstance(caller, staff.StaffOwner) and caller.family == family):
            raise ListError("the current session has no current owner proof")
        filer = caller.row

    list_producer = record_store.list_keeper_row(conf.read_or_repository("console"), record, ListError).id
    caller_id = filer.id if isinstance(filer, staff.StaffRow) else filer
    assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED
    keeper = record_store.list_keeper_row(conf.read_or_repository("console"), record, ListError).id
    changes = _resolve_unit_change(_cli_changes(args, record), record)
    title = cast(str, args.title)
    if changes.get("state") is ItemState.DELIVERED:
        raise ListError(DELIVER_COMMAND)
    number = cast(int | None, args.number)
    if isinstance(filer, staff.StaffRow) and base_kind(filer.kind) == "producer" and filer.id != list_producer:
        if changes.get("producer", filer.id) != filer.id:
            raise ListError(f"To add an item, use --producer {filer.name} or your staff ID.")
        assigned_to = filer.id
        changes["producer"] = filer.id
        source = filer.name
    if number is not None and caller_id != list_producer:
        raise ListError("only the List producer can choose an item number")
    owner = changes.get("owner")
    if owner is None:
        raise ListError(OWNER_REFUSAL)
    draft = _new_item_draft(keeper, caller_id, changes, add_evidence or "")
    try:
        review_keys = _review_cli_fields(draft, changes, add_evidence or "")
    except ListError:
        draft.keep()
        raise
    if add_evidence is not None:
        changes["evidence"] = _append_evidence(changes.get("evidence", ""), add_evidence)
    schedule_edits = _cli_schedule_edits(args)
    if (schedule_edits and "state" not in changes and changes.get("item_type") in (ItemType.TASK, ItemType.SCHEDULED)
            and _new_model(keeper)):
        changes["state"] = ItemState.SCHEDULED
    if schedule_edits or changes.get("state") is ItemState.SCHEDULED:
        if changes.get("state") is not ItemState.SCHEDULED:
            raise ListError("use --state Scheduled with schedule fields")
        schedule = _schedule_edit(NoSchedule.UNSET, schedule_edits, ScheduleScope.UNSPECIFIED, now(),
                                  repeat_zone=RepeatInSelectedRunZone.KEEP)
        validate_schedule(schedule)
        _check_series_limit(schedule)
        changes["schedule"] = schedule
        _say_schedule(schedule)
    default_requester = (RequestedBy.NATE if caller_id is list_exchange.Nate.USER
                         else filing_requester(caller_id, record))

    def notices(item: ListItem) -> tuple[PageFeedback, ...]:
        assignment = _producer_notices(item, keeper, caller_id, record)
        if item_type(item) is ItemType.TASK and item.state is ItemState.WORKING and _new_model(keeper):
            member = record.by_id(_queue_owner(item))
            producer_notice = item.producer != keeper and item.owner == item.producer and item.producer != caller_id
            if member is not None and not producer_notice and (item.producer == keeper or base_kind(member.kind) == "producer"):
                start = PageFeedback(f"list-start:{keeper}:{item.id}", f"Start {item.id}: {item.title}",
                                     action="start-assignment", recipient=member.id)
                return (start, *assignment)
        return assignment

    item = add(keeper, title, owner=owner, source=source,
               assignment_notices=notices,
               number=number if number is not None else NextNumber.AVAILABLE, changes=changes,
               assigned_to=assigned_to, state_rules=StateRules.MODEL, mark_edit=_cli_mark_edit(args),
               requested_by=changes.pop("requested_by", default_requester))
    draft.forget(review_keys)
    print(item.id)
    for notice in feedback_requests(item).values():
        if notice.action == "start-assignment":
            deliver_assignment(keeper, item.id, notice, record)
    return notify_producer_assignment(item, keeper, keeper, caller=caller_id)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["fire-scheduled"]:
        return _local_main(argv)
    return staff.record_command(__file__, argv, _local_main, returned=_returned_answer(argv))


def _returned_answer(argv: list[str]) -> str:
    """Return the words of an answer and its command, for a run on the Mac that gets no reply from natedev.

    The command itself reports a wrong option, so this gives no error.
    """
    if argv[:1] != ["answer"]:
        return ""
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    _ = parser.add_argument("-h", "--help", action="store_true")
    _add_answer_options(parser, required=False)
    try:
        args, _ = parser.parse_known_args(argv[1:])
    except argparse.ArgumentError:
        return ""
    words, identity, question = cast(str, args.text), cast(str, args.id), cast(str, args.question)
    if cast(bool, args.help) or not words:
        return ""
    return new_item_answer.returned_words(words, (question_answer_command(
        cast(staff.StaffId | None, args.keeper), identity, question),) if identity and question else None)


def _local_main(argv: list[str]) -> int:
    parser = _parser(os.path.basename(sys.argv[0]), argv)
    args = parser.parse_args(argv)
    if cast(str, args.command) == "fire-scheduled":
        with admission.operation(wait=False) as entered:
            if entered is admission.Admission.STOPPED:
                return 0
            return _run_command(parser, argv, args)
    return _after_admission(parser, argv, args)


@admitted
def _after_admission(parser: argparse.ArgumentParser, argv: list[str], args: argparse.Namespace) -> int:
    chosen = cast(staff.StaffId | None, args.keeper) if cast(str, args.command) == "update" else None
    current = _parser_for_keeper(parser.prog, chosen)
    # The cache gives the same parser until the model changes.
    return _run_command(current, argv, args if current is parser else current.parse_args(argv))


def _run_command(parser: argparse.ArgumentParser, argv: list[str], args: argparse.Namespace) -> int:
    name = cast(str, args.command)
    top_priority_id = cast(str | None, args.id) if name == "top-priority" else None
    top_priority_words = cast(str | None, args.user_words) if name == "top-priority" else None
    if name in ("link", "unlink") and not cast(list[ReviewByShownId | ReviewByKey], args.reviews):
        parser.error("use --review or --review-key")
    if name == "top-priority" and (top_priority_id is not None or cast(bool, args.clear)) and argv[1:2] != ["--id"]:
        parser.error("top-priority set or clear requires --id as the first argument")
    try:
        if top_priority_id is not None and (top_priority_words is None or not top_priority_words.strip()):
            raise ListError("top-priority --id needs --user-words: the words nate used to ask for this change.")
        source = cast(str | None, getattr(args, "source", None))
        add_evidence = cast(str | None, getattr(args, "add_evidence", None))
        if name != "update":
            _check_cli_source_and_evidence(source, add_evidence)
        if name == "fire-scheduled":
            fire_scheduled(timedelta(seconds=cast(float, args.interval_seconds)))
            return 0
        record = staff.snapshot()
        if name == "owner-move":
            _cli_owner_move(record, cast(list[str], args.to), write=cast(bool, args.write))
            return 0
        if name == "queue":
            owner, item_id, as_json = (cast(staff.StaffId | None, args.owner), cast(str | None, args.id),
                                       cast(bool, args.json))
            if owner is not None:
                if item_id is not None or cast(bool, args.top):
                    parser.error("queue --owner reads a queue; it takes no item and no --top")
                if cast(bool, args.work_read):
                    work_queue = cast(Callable[[staff.StaffId, staff.StaffSnapshot, bool], str],
                                      import_module("scripts.production.owner_work").queue_output)
                    print(work_queue(owner, record, as_json))
                    return 0
                rows = owner_queue(owner, (row.item for row in list_records.scan_list_records(skip_unreadable=_skip_unreadable)),
                                   record)
                print(queue_json(owner, rows) if as_json else queue_text(rows), end="\n" if as_json else "")
                return 0
            if item_id is None or as_json:
                parser.error("queue takes an item ID, or --owner to read a queue")
        session = staff.runtime_id() if name == "withdraw-ask" else staff.caller_identity()
        if name == "add":
            assert source is not None
            return _cli_add(args, record, session, source=source, add_evidence=add_evidence)
        caller = record.by_current_session(session) if session or name != "withdraw-ask" else None
        if caller is None:
            raise ListError("the current session has no staff row")
        if name == "confirm":
            keeper = list_producer_row(record).id
            identity = cast(str, args.id)
            confirm_scheduled(keeper, identity, caller, run_key=cast(str, args.run))
            print(f"confirmed {identity}")
            return 0
        if name in ("queue", "move", "start", "take", "question", "found-work", "question-withdraw", "design-take", "design-restart", "design-ready"):
            return _cli_queue(args, record, caller)
        if name == "update":
            if uses_owner_update(caller):
                _cli_owner_update(args, record, ListOwnerUpdateCaller(caller))
                return 0
            _check_cli_source_and_evidence(source, add_evidence)
        if base_kind(caller.kind) != "producer" and name not in ("answer", "ask", "withdraw-ask", "close", "go-result", "go-close-in-tab"):
            raise ListError("the current session must be a producer")
        if name == "top-priority" and top_priority_id is None:
            _show_saved_top_priority(caller, record)
            return 0
        if name == "answer":
            return _cli_answer(args, record, caller)
        if name == "go-result" and cast(str, args.state) == GO_NOT_STARTED:
            # The server owns the ledger, so this works from each machine and from a session that cannot write there.
            identity, ask_id = _cli_item_id(cast(str, args.id)), cast(str, args.ask)
            give_back = cast(Callable[[str, str, str, staff.StaffId], str],
                             import_module("scripts.review_links.go_check").give_back)
            print(f"{identity} {ask_id} {give_back(identity, ask_id, cast(str, args.result), caller.id)}")
            return 0
        list_keeper = record_store.list_keeper_row(conf.read_or_repository("console"), record, ListError)
        list_producer = keeper = list_keeper.id
        if name == "ask":
            kind = AskKind(cast(str, args.kind))
            details = _cli_go_details(args, kind, record)
            if base_kind(caller.kind) != "producer" and not isinstance(details, (GoRequestDetails, ChoiceDetails)):
                raise ListError("the current session must be a producer")
            _cli_open_ask(args, record, keeper, caller, kind, details)
            return 0
        if name == "withdraw-ask":
            identity, ask_id = _cli_item_id(cast(str, args.id)), cast(str, args.ask)
            withdraw_ask(keeper, identity, ask_id, cast(str, args.reason), caller=caller)
            print(f"withdrew {identity} {ask_id}")
            return 0
        if name in ("go-result", "go-close-in-tab"):
            identity, ask_id = _cli_item_id(cast(str, args.id)), cast(str, args.ask)
            if name == "go-result":
                saved = save_go_result(keeper, identity, ask_id, state=GoResultState(cast(str, args.state)),
                                       result=cast(str, args.result), caller=caller)
            else:
                saved = close_go_in_tab(keeper, identity, ask_id, caller=caller)
            print(f"{identity} {ask_id} {saved.state}")
            return 0
        # Only the List producer updates every field of every item, in each keeper's folder.
        assigned_to = producer_scope(list_producer, caller.id)
        if name == "model-move":
            if caller.id != list_producer:
                raise ListError(f"only the List producer can run {name}")
            print(model_move_plan(keeper, record), end="")
            return 0
        if name == "type-move":
            if caller.id != list_producer:
                raise ListError(f"only the List producer can run {name}")
            print(type_move(keeper, record, write=cast(bool, args.write)), end="")
            return 0
        if name == "mark-move":
            if caller.id != list_producer:
                raise ListError(f"only the List producer can run {name}")
            print(mark_move(keeper, write=cast(bool, args.write)), end="")
            return 0
        if name == "eta-move":
            if caller.id != list_producer:
                raise ListError(f"only the List producer can run {name}")
            return _cli_eta_move(keeper, record, write=cast(bool, args.write))
        if name in ("move-review-bugs", "move-review-waits"):
            if caller.id != list_producer:
                raise ListError(f"only the List producer can run {name}")
            if name == "move-review-bugs":
                destinations = move_review_bugs(record)
            else:
                from scripts.review_links import review_link

                destinations = move_review_waits(review_link.review_root(), record)
            for destination in destinations:
                print(f"moved to List item {destination.number}")
            return 0
        if name in ("list", "tags"):
            include_closed = name == "list" and cast(bool, args.all)
            if assigned_to is AllItems.INCLUDED:
                items = records(keeper, include_closed=include_closed, tolerate_read_errors=True)
                incomplete = False
            else:
                read = _producer_records(keeper, assigned_to, include_closed=include_closed)
                items = read.items
                incomplete = read.incomplete
            if name == "tags":
                counts = tag_counts(items)
                for saved_tag in sorted(counts, key=lambda entry: entry.text):
                    print(f"{saved_tag.text}\t{counts[saved_tag]}")
            else:
                tags = [Tag(text) for text in cast(list[str], args.tag)]
                if tags:
                    items = select_by_tags(items, tags)
                print(_format_table(items, record, include_parked=include_closed or cast(bool, args.include_parked),
                                    show_latest_status=cast(bool, args.latest_status)))
            if incomplete:
                raise ListError("The List results are incomplete. Could not read every record.")
            return 0
        if name == "tag":
            if assigned_to is AllItems.INCLUDED:
                if source is None:
                    parser.error("tag requires --source for the List producer")
            else:
                if caller.awaits_legacy_removal:
                    raise ListError(f"{caller.name}: retired producer. Choose an active producer.")
                source = caller.name
            addition = cast(str | None, args.add)
            change_tag = add_tag if addition is not None else remove_tag
            value = Tag(addition if addition is not None else cast(str, args.remove))
            _ = change_tag(keeper, cast(str, args.id), value, source=source, assigned_to=assigned_to)
            return 0
        schedule_scope = cast(ScheduleScope, getattr(args, "scope", ScheduleScope.UNSPECIFIED))
        if name == "update":
            identity = _cli_item_id(cast(str, args.id))
            keeper = _record_keeper(list_keeper.id, caller.id, identity, cast(staff.StaffId | None, args.keeper),
                                    policy=_KeeperRouting.CONFIGURED)
            if assigned_to is not AllItems.INCLUDED:
                options = cast(dict[str, object], vars(args))
                _check_producer_update_fields(keeper, (key for key, value in options.items()
                                              if value is not None and key not in {"command", "id", "keeper", "source"}
                                              and value is not ScheduleScope.UNSPECIFIED))
            reassigns = cast(str | None, args.producer) is not None or cast(str | None, args.owner) is not None
            if keeper != list_keeper.id and reassigns:
                raise ListError("move the item to the List producer's List before you change its producer or owner")
            if assigned_to is AllItems.INCLUDED and source is None:
                parser.error("update requires --source for the List producer")
            mark_edit = _cli_mark_edit(args)
            if ItemMark.PAUSED in mark_edit.clear_marks:
                source = caller.name
            changes = _cli_changes(args, record)
            draft = console_text.draft_key("list-field", keeper, identity, caller.id)
            saved_title = list_records.load(keeper, identity).title if "title" in changes else None
            review_keys = _review_cli_fields(draft, changes, add_evidence or "", saved_title=saved_title)
            scope = AllItems.INCLUDED if assigned_to is AllItems.INCLUDED else caller
            changed = _update(keeper, identity, changes, source=source or "",
                              assignment_notices=lambda item: _producer_notices(item, keeper, caller.id, record),
                              add_evidence=add_evidence or "", assigned_to=scope, schedule_edits=_cli_schedule_edits(args),
                              schedule_scope=schedule_scope, say_schedule=True, delivery=DeliveryRule.FIXED,
                              state_rules=StateRules.MODEL, mark_edit=mark_edit, members=record,
                              remove_not_before=cast(str | None, getattr(args, "not_before", None)) == "none")
            for key in review_keys:
                console_text.clear_refusal(key)
            _send_unpause_notice(keeper, changed)
            if isinstance(changed, UnchangedEdit):
                return 0
            return notify_producer_assignment(changed.item, changed.before.producer, keeper, caller=caller.id)
        if name == "deliver":
            identity = _cli_item_id(cast(str, args.id))
            keeper = _record_keeper(list_keeper.id, caller.id, identity, cast(staff.StaffId | None, args.keeper),
                                    policy=_KeeperRouting.CONFIGURED)
            facts = DeliveryFacts(cast(str, args.how), cast(str, args.where), cast(str, args.proof))
            if assigned_to is not AllItems.INCLUDED:
                delivered = deliver(keeper, identity, facts, source=source or "", assigned_to=caller)
            elif source is None:
                parser.error("deliver requires --source for the List producer")
            else:
                delivered = deliver(keeper, identity, facts, source=source)
            print(f"{identity} {delivered.item.state.value}")
            return 0
        if name == "not-fixed":
            identity = _cli_item_id(cast(str, args.id))
            keeper = _record_keeper(list_keeper.id, caller.id, identity, cast(staff.StaffId | None, args.keeper),
                                    policy=_KeeperRouting.CONFIGURED)
            words, reason = cast(str, args.words), cast(str, args.reason)
            if assigned_to is not AllItems.INCLUDED:
                reopened = not_fixed(keeper, identity, words, reason, source=source or "", assigned_to=caller)
            elif source is None:
                parser.error("not-fixed requires --source for the List producer")
            else:
                reopened = not_fixed(keeper, identity, words, reason, source=source)
            print(f"{identity} {reopened.state.value}")
            return 0
        if top_priority_id is not None:
            identity = _cli_item_id(top_priority_id)
            assert top_priority_words is not None
            if cast(bool, args.clear):
                item = clear_top_priority(keeper, identity, assigned_to=assigned_to, user_words=top_priority_words)
                producer = record.by_id(item.producer)
                producer_name = producer.name if producer is not None else item.producer
                print(f"{producer_name} has no top priority item.")
            else:
                saved = save_priority_words(keeper, identity, secrets.token_hex(16), top_priority_words,
                                            assigned_to=assigned_to, origin=PageNoticeOrigin.CLI)
                if not saved.notice.can_deliver():
                    raise ListError(f"{identity}: the top priority change did not save")
                item = list_records.load(keeper, identity)
                _print_top_priority(item, _top_priority_state(keeper, item), record)
            return 0
        if assigned_to is not AllItems.INCLUDED and name not in ("park", "unpark", "close", "reopen"):
            raise ListError(f"only the List producer can run {name}")
        assert source is not None
        if name == "clean-evidence":
            changed, unchanged = clean_evidence(keeper, source=source)
            print(f"{changed} changed; {unchanged} unchanged")
        elif name in ("link", "unlink"):
            identity = cast(str, args.id)
            selections = cast(list[ReviewByShownId | ReviewByKey], args.reviews)
            current = list_records.load(keeper, identity)
            uses_shown_id = any(isinstance(selection, ReviewByShownId) for selection in selections)
            if name == "unlink" and uses_shown_id:
                _require_open_for_shown_unlink(current)
            from scripts.production import change_routing
            from scripts.review_links import review_items, review_link

            known: dict[str, review_items.ReviewItem] = {}
            previous = change_routing.unrouted_alert_policy
            change_routing.set_unrouted_alert_policy(change_routing.UnroutedAlertPolicy.LOG_ONLY)
            try:
                if uses_shown_id:
                    # A shown ID can match several keys. Reuse this scan for mixed selections.
                    known = {item.key: item for item in review_items.read(review_link.review_root(), members=record)}
                elif name == "link":
                    for selection in selections:
                        key = selection.value
                        if key not in current.reviews and key not in known:
                            matches = review_items.records_by_key(review_link.review_root(), key, record)
                            known.update((item.key, item) for item in matches)
            finally:
                change_routing.set_unrouted_alert_policy(previous)
            resolved: list[str] = []
            for selection in selections:
                if isinstance(selection, ReviewByKey):
                    if (name == "link" and selection.value not in current.reviews and selection.value not in known
                            and not _stored_proposal_key(selection, record)):
                        raise ListError("unknown review key: " + selection.value)
                    resolved.append(selection.value)
                    continue
                matches = [item for item in known.values() if item.id == selection.value]
                if len(matches) > 1:
                    choices = ", ".join(f"{item.key} ({item.type.value})" for item in matches)
                    raise ListError(f"ambiguous review id: {selection.value}; {choices}")
                if not matches:
                    if name == "link" and (key := _stored_proposal_key(selection, record)):
                        resolved.append(key)
                        continue
                    hint = (f"; use --review-key {selection.value}"
                            if name == "unlink" and selection.value in current.reviews else "")
                    raise ListError(f"unknown review id: {selection.value}{hint}")
                match, = matches
                if name == "unlink" and match.key not in current.reviews:
                    raise ListError(f"review id is not linked to this item: {selection.value}")
                resolved.append(match.key)
            if name == "link":
                _transfer_changes(keeper, identity, resolved)
                _ = link(keeper, identity, resolved, source=source)
            else:
                _ = _unlink_reviews(keeper, identity, resolved, source=source, open_only=uses_shown_id)
        elif name == "park":
            _ = park(keeper, cast(str, args.id), parking_value(cast(str, args.until)), source=source,
                     assigned_to=assigned_to, schedule_scope=schedule_scope)
        elif name == "unpark":
            _ = unpark(keeper, cast(str, args.id), source=source, assigned_to=assigned_to)
        elif name == "close":
            words = cast(str, args.words)
            console_text.require(words, "list field", refusal=ListError)
            close_access = ListCloseCaller(caller, all_items=assigned_to is AllItems.INCLUDED)
            closed = close(keeper, cast(str, args.id), words, source=source,
                           assigned_to=close_access, schedule_scope=schedule_scope)
            if closed.state is ItemState.CLOSED and closed.closing_words != words:
                print(f"{closed.id} closed with saved words:\n{closed.closing_words}")
        elif name == "reopen":
            identity = cast(str, args.id)
            current = list_records.load(keeper, identity)
            _ = reopen(keeper, identity, source=caller.name if is_question_type(current) else source,
                       assigned_to=assigned_to)
        else:
            _ = mark_read(keeper, cast(str, args.id), source=source)
        return 0
    except (ValueError, staff.StaffRefused, OSError, UnicodeError) as error:
        print(f"the_list: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        if name == "answer":
            # _cli_answer gives the words back itself. This answer was refused before that.
            print(new_item_answer.refused_answer(cast(str, args.text), _answer_commands_without_caller(args)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
