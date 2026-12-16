"""Keep The List as numbered records under morty's fixed staff ID."""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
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
import threading
import zlib
from bisect import bisect_right
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, fields as data_fields, replace
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from enum import Enum, StrEnum
from functools import cache, cached_property, partial
from heapq import merge
from importlib import import_module
from itertools import chain, dropwhile, islice, takewhile
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic
from typing import BinaryIO, IO, TYPE_CHECKING, ClassVar, Literal, Never, NewType, Protocol, TypedDict, cast
from unicodedata import category
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if __name__ == "__main__":
    # The CLI and decision recorder must use the same List classes.
    sys.modules["scripts.production.the_list"] = sys.modules[__name__]

from scripts.agents import remote, staff_record, worker_lifecycle
from scripts.console_text import check as console_text
from scripts.lib import conf, operation_deadline, process_group
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, prepared_replacement, sync_folder, write_bytes_atomic, write_locked_atomic, write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.user_zone import shown_time, user_zone, zone_label
from scripts.message import send_budget, send_result, session_send
from scripts.production import issues, list_exchange, new_item_answer
from scripts.production import delivery_state, goal, investigation, queue_order, record_store, repeat_rule, session_pane, staff
from scripts.production import update_registration
from scripts.review_links import list_draft, new_item_dialog, page_frame, picture_links, question_path, question_record
from scripts.review_links import question_answers, review_keys as change_keys
from scripts.review_links.validation_log import LegacyValidationLog, ValidationLogStart
from scripts.production.development_roles import base_kind


if TYPE_CHECKING:
    from scripts.notify import review
    from scripts.production import change_routing
    from scripts.review_links import review_submissions


class ListError(ValueError):
    """The item cannot accept the requested operation."""


class ParkingDeadlinePassed(ListError):
    """The request has a parking deadline that has passed."""


class ScheduleSelectionChanged(ListError):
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


class ItemState(StrEnum):
    NEW = "New"
    # List 1103: the item has an owner and a place in that owner's queue.
    QUEUED = "Queued"
    WORKING = "Working"
    ANSWERED = "Answered"
    SCHEDULED = "Scheduled"
    DELIVERED = "Delivered"
    CLOSED = "Closed"


class ListChip(StrEnum):
    """Item 941: one Show chip for each state, and Parked for the hidden items."""

    ALL = "all"
    NEW = "new"
    WORKING = "working"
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


class ItemMark(StrEnum):
    NEEDS_ME = "Needs me"
    NEW_ANSWER = "New answer"
    BLOCKED = "Blocked"
    PAUSED = "Paused"


MARKABLE_STATES = frozenset({ItemState.NEW, ItemState.QUEUED, ItemState.WORKING})
WAIT_MARKS = frozenset({ItemMark.NEEDS_ME, ItemMark.BLOCKED, ItemMark.PAUSED})
NO_ITEM_MARKS: frozenset[ItemMark] = frozenset()


class LegacyWaitState(StrEnum):
    NEEDS_ME = "Needs me"
    BLOCKED = "Blocked"
    PAUSED = "Paused"


class ReportKind(StrEnum):
    BUG = "Bug"
    ENHANCEMENT = "Enhancement"
    INVESTIGATION = "Investigation"
    CHANGE = "Change"
    VALIDATION = "Validation"
    QUESTION = "Question"
    PROPOSAL = "Proposal"
    EFFICIENCY = "Efficiency"
    TASK = "Task"


class ListDecision(StrEnum):
    """Name what a List write tells the source record of an efficiency or proposal item."""

    DECLINED = "declined"
    APPROVED = "approved"


# decision_items imports the List, so the List finds it by its module name.
DECISION_ITEMS = "scripts.review_links.decision_items"
DECISION_REPORTS = (ReportKind.EFFICIENCY, ReportKind.PROPOSAL)


class ItemType(StrEnum):
    """Item 941: each item has exactly one type."""

    BUG = "Bug"
    ENHANCEMENT = "Enhancement"
    INVESTIGATION = "Investigation"
    PROPOSAL = "Proposal"
    QUESTION = "Question"
    TASK = "Task"


class NoItemType(Enum):
    """The record or title supplies no type."""

    ABSENT = "no type"


# A failed change is a Bug and a validation is a Task (morty, item 941).
TYPE_BY_REPORT = {ReportKind.BUG: ItemType.BUG, ReportKind.ENHANCEMENT: ItemType.ENHANCEMENT,
                  ReportKind.INVESTIGATION: ItemType.INVESTIGATION, ReportKind.CHANGE: ItemType.BUG,
                  ReportKind.VALIDATION: ItemType.TASK, ReportKind.QUESTION: ItemType.QUESTION,
                  ReportKind.PROPOSAL: ItemType.PROPOSAL, ReportKind.EFFICIENCY: ItemType.PROPOSAL,
                  ReportKind.TASK: ItemType.TASK}


class NoReportScope(StrEnum):
    NATIVE_RECORD = ""


@dataclass(frozen=True)
class ListReport:
    """Keep the report and the current key of its evidence."""

    kind: ReportKind
    evidence_key: str
    words: str
    submission_scope: str | NoReportScope = NoReportScope.NATIVE_RECORD
    validation_log: ValidationLogStart | LegacyValidationLog = LegacyValidationLog.MOVE_MARKER
    original_evidence_key: str = ""


class NoListReport(Enum):
    ABSENT = "ordinary List item"


class ReportRetry(Enum):
    KEEP = "keep the filed report"
    UPDATE = "update the report before the action saves"


_CHANGE_VERDICT_NOTE = "Does not work for "
_CHANGE_VERDICT_MULTILINE_NOTE = "Does not work (multiline) for "
_CHANGE_VERDICT_SOURCE = "nate via Review"


ReportVerdict = page_frame.VerdictAction


@dataclass(frozen=True)
class RepairRevision:
    """Identify the repair and instructions that nate saw."""

    digest: str


class NoRepairRevision(Enum):
    ABSENT = "the item has no repair to check"


class RequestedBy(StrEnum):
    NATE = "nate"
    DWIGHT = "dwight"


SessionRequester = NewType("SessionRequester", str)
type ListRequester = RequestedBy | staff.StaffId | SessionRequester


def requester_for(member: staff.StaffRow) -> ListRequester:
    if member.name in RequestedBy:
        return RequestedBy(member.name)
    return member.id


@dataclass(frozen=True)
class ReviewByShownId:
    """Select a review through its shown ID, which can be ambiguous."""

    value: str


@dataclass(frozen=True)
class ReviewByKey:
    """Select a review through an exact key."""

    value: str


class NoTimestamp(StrEnum):
    UNSET = ""


Timestamp = datetime | NoTimestamp


ParkUntilDelivered = question_path.UntilDelivered
Parking = question_path.LaterValue | NoTimestamp


class EtaStatus(StrEnum):
    NOT_ASKED = "Not asked"
    PENDING = "Pending"
    NO_ETA_YET = "No ETA yet"
    DELIVERED = "Delivered"


class LegacyEtaWord(StrEnum):
    """Identify the retired ETA words in records and logs."""

    NO_TIME_YET = "No time yet"
    WAITING_FOR_NATE = "Waiting for nate"
    PAUSED = "Paused"


class NoRetiredEta(Enum):
    ABSENT = "no retired ETA"


@dataclass(frozen=True)
class RetiredEta:
    word: LegacyEtaWord
    kind: Literal["text", "time or status"]


class EtaMoveRequest(StrEnum):
    ABSENT = ""
    NAME_ETA = "name an ETA"
    CHECK_WAIT = "check what the item waits for"


@dataclass(frozen=True)
class EtaRange:
    earliest: datetime
    latest: datetime


@dataclass(frozen=True)
class EtaDescription:
    text: str


@dataclass(frozen=True)
class CheckCondition:
    text: str


class UnassignedOwner(StrEnum):
    NATE = "nate"
    NOT_RECORDED = "Not recorded"


ItemOwner = staff.StaffId | UnassignedOwner
NextCheck = Timestamp | CheckCondition
Eta = datetime | date | EtaRange | EtaStatus | EtaDescription


@dataclass(frozen=True)
class ItemDependency:
    number: int
    condition: str


_EMPTY_TAG_LIST_TEXT = "none"


def tag_character_error(text: str) -> str:
    for character in text:
        kind = category(character)
        if kind == "Cc":
            return "a tag cannot contain a control character"
        if kind == "Cs":
            return "a tag cannot contain a lone surrogate"
    return ""


@dataclass(frozen=True)
class Tag:
    text: str

    def __post_init__(self) -> None:
        _line(self.text, "tag")
        error = tag_character_error(self.text)
        if error:
            raise ListError(error)
        if "," in self.text:
            raise ListError("a tag cannot contain a comma")
        # List 2517: a tag name has no '#'. The page shows '#' before it, so a stored '#gpuhana' reads as 'gpuhana'.
        normalized = " ".join(self.text.lower().split()).lstrip("#").lstrip()
        if not normalized:
            raise ListError("a tag needs a name after '#'")
        if normalized == _EMPTY_TAG_LIST_TEXT:
            raise ListError("'none' is reserved for an empty tag list")
        object.__setattr__(self, "text", normalized)


@dataclass(frozen=True)
class ItemChange:
    time: datetime
    what: LogContent
    source: str


@dataclass(frozen=True)
class ImageAnswerChange(ItemChange):
    what: str
    key: str
    producer: staff.StaffId


@dataclass(frozen=True)
class UnreadUpdate:
    """Identify the unread update that a feedback request can mark read."""

    fingerprint: str


class NoUnreadUpdate(StrEnum):
    ABSENT = ""


@dataclass(frozen=True)
class QuestionAskOrParkChange(ItemChange):
    """An ask or park and the Question update that preceded it."""

    seen_update: UnreadUpdate | NoUnreadUpdate


class ReadCurrentUpdate(StrEnum):
    CURRENT = "current update"


@dataclass(frozen=True)
class PageRequest:
    """Identify the action and its input for a retry."""

    request: str
    action: Literal["tell", "remove", "park", "unpark", "read", "question", "scheduled-assignee", "action-words",
                    "unlink-item", "undo-unlink-item", "link-order", "link-item", "sequence-add", "sequence-unlink",
                    "start-delay", "edit-title", "edit-description", "unpause", ReportVerdict.WORKS, ReportVerdict.NOT_FIXED]
    words: str
    form_words: str = ""
    parked_until: Parking = NoTimestamp.UNSET

    def matches(self, submitted: PageRequest) -> bool:
        return (self.request == submitted.request and self.action == submitted.action
                and self.parked_until == submitted.parked_until
                and picture_links.same_request_words((self.words, submitted.words), (self.form_words, submitted.form_words)))


class NoPageRequest(StrEnum):
    ABSENT = ""


@dataclass(frozen=True)
class QuestionRequestReceipt:
    request: PageRequest
    question_id: str
    followup: bool = False


class UnparkNoChangeReason(StrEnum):
    EXPIRED = "expired"
    NO_ACTIVE_PARKING = "no_active_parking"


@dataclass(frozen=True)
class UnparkNoChangeReceipt:
    request: PageRequest
    reason: UnparkNoChangeReason


class LegacyFeedbackRecipient(StrEnum):
    KEEPER = ""


type FeedbackRecipient = staff.StaffId | LegacyFeedbackRecipient


class ReadCurrentRecipient(Enum):
    CURRENT = "current recipient"


class NoAdditionalRecipient(Enum):
    ABSENT = "absent"


class PageNoticeOrigin(StrEnum):
    LIST_PAGE = "List page"
    STUDIO = "Studio"
    CLI = "CLI"


class PriorityWordsSave(StrEnum):
    PREPARED = "prepared"
    SAVED = staff.PriorityRequestOutcome.SAVED.value
    NOT_SAVED = staff.PriorityRequestOutcome.NOT_SAVED.value


@dataclass(frozen=True)
class PriorityWordsRequest:
    save: PriorityWordsSave
    delivery_key: staff.PriorityRequestKey


class NoPriorityWordsRequest(Enum):
    ABSENT = "no priority request"


@dataclass(frozen=True)
class PageFeedback:
    request: str
    words: str
    state: Literal["pending", "sent", "alerted"] = "pending"
    alerted_to: str = ""
    read_update: UnreadUpdate | NoUnreadUpdate = NoUnreadUpdate.ABSENT
    action: Literal["tell", "remove", "park", "unpark", "read", "unpause", "scheduled-assignee", "action-words",
                    ReportVerdict.NOT_FIXED] = "tell"
    form_words: str = ""
    parked_until: Parking = NoTimestamp.UNSET
    recipient: FeedbackRecipient = LegacyFeedbackRecipient.KEEPER

    additional_recipient: staff.StaffId | NoAdditionalRecipient = NoAdditionalRecipient.ABSENT
    origin: PageNoticeOrigin = PageNoticeOrigin.LIST_PAGE
    carries_action_words: bool = False
    action_words_unconfirmed: bool = False
    priority: PriorityWordsRequest | NoPriorityWordsRequest = NoPriorityWordsRequest.ABSENT

    def can_deliver(self) -> bool:
        return self.priority is NoPriorityWordsRequest.ABSENT or self.priority.save is PriorityWordsSave.SAVED

    @property
    def studio_save_notice(self) -> bool:
        return ((self.action == "action-words" and self.origin is PageNoticeOrigin.CLI)
                or (self.action in ("park", "unpause") and self.origin is PageNoticeOrigin.STUDIO)
                or (self.action == "read" and next_step_go_id(self.request) is None
                    and (self.origin is PageNoticeOrigin.STUDIO or bool(self.form_words.strip()))))

    def key(self) -> PageRequest:
        return PageRequest(self.request, self.action, self.words, self.form_words, self.parked_until)

    def recipient_id(self, keeper: staff.StaffId) -> staff.StaffId:
        return keeper if self.recipient is LegacyFeedbackRecipient.KEEPER else self.recipient

    def recipient_ids(self, keeper: staff.StaffId) -> tuple[staff.StaffId, ...]:
        recipient = self.recipient_id(keeper)
        extra = self.additional_recipient
        if extra is NoAdditionalRecipient.ABSENT or extra == recipient:
            return (recipient,)
        return recipient, extra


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


class AskKind(StrEnum):
    GO = "go"
    APPROVAL = "approval"


ASK_ID = re.compile(r"A[1-9][0-9]*")
GO_UNDO_WINDOW = timedelta(seconds=10)


class GoState(StrEnum):
    OPEN = "open"
    GIVEN = "given"
    RUNNING = "running"
    DONE = "done"
    REFUSED = "refused"
    CLOSED_IN_TAB = "closed_in_tab"
    CLOSED_NO = "closed_no"
    WITHDRAWN = "withdrawn"


class NoGoDetails(Enum):
    APPROVAL = "approval ask"
    LEGACY = "Go ask without team details"


@dataclass(frozen=True)
class GoRequestDetails:
    team: staff.StaffId
    stops: str
    command: str = ""


@dataclass(frozen=True)
class AskOpen:
    state: ClassVar[GoState] = GoState.OPEN


@dataclass(frozen=True)
class AskGiven:
    closed: datetime
    go_id: str
    state: ClassVar[GoState] = GoState.GIVEN


@dataclass(frozen=True)
class GoRunning:
    closed: datetime
    go_id: str
    state: ClassVar[GoState] = GoState.RUNNING


@dataclass(frozen=True)
class GoResult:
    closed: datetime
    go_id: str
    result: str
    result_at: datetime


@dataclass(frozen=True)
class GoDone(GoResult):
    state: ClassVar[GoState] = GoState.DONE


@dataclass(frozen=True)
class GoRefused(GoResult):
    state: ClassVar[GoState] = GoState.REFUSED


@dataclass(frozen=True)
class GoClosedInTab:
    closed: datetime
    state: ClassVar[GoState] = GoState.CLOSED_IN_TAB


@dataclass(frozen=True)
class GoClosedNo:
    closed: datetime
    state: ClassVar[GoState] = GoState.CLOSED_NO


@dataclass(frozen=True)
class AskWithdrawnState:
    closed: datetime
    state: ClassVar[GoState] = GoState.WITHDRAWN


type AskStatus = AskOpen | AskGiven | GoRunning | GoDone | GoRefused | GoClosedInTab | GoClosedNo | AskWithdrawnState


@dataclass(frozen=True)
class Ask:
    """Name one action that waits for nate's Go or Approved on the List page."""

    ask_id: str
    kind: AskKind
    what: str
    why: str
    target: staff.StaffId
    config: bool
    opened: datetime
    details: GoRequestDetails | NoGoDetails = NoGoDetails.LEGACY
    status: AskStatus = AskOpen()

    def __post_init__(self) -> None:
        if self.kind is AskKind.APPROVAL and self.details is NoGoDetails.LEGACY:
            object.__setattr__(self, "details", NoGoDetails.APPROVAL)

    @property
    def state(self) -> GoState:
        return self.status.state

    @property
    def team(self) -> staff.StaffId | NoGoDetails:
        return self.details.team if isinstance(self.details, GoRequestDetails) else self.details

    @property
    def stops(self) -> str:
        return self.details.stops if isinstance(self.details, GoRequestDetails) else ""

    @property
    def command(self) -> str:
        return self.details.command if isinstance(self.details, GoRequestDetails) else ""

    @property
    def closed(self) -> Timestamp:
        return NoTimestamp.UNSET if isinstance(self.status, AskOpen) else self.status.closed

    @property
    def go_id(self) -> str:
        return self.status.go_id if isinstance(self.status, (AskGiven, GoRunning, GoResult)) else ""

    @property
    def result(self) -> str:
        return self.status.result if isinstance(self.status, GoResult) else ""

    @property
    def result_at(self) -> Timestamp:
        return self.status.result_at if isinstance(self.status, GoResult) else NoTimestamp.UNSET

    @property
    def withdrawn(self) -> bool:
        return isinstance(self.status, AskWithdrawnState)

    @property
    def is_open(self) -> bool:
        return isinstance(self.status, AskOpen)


LIST_POST_MAX_BYTES = 100_000
PAGE_SOURCE = "nate via Studio"
TOP_PRIORITY_SOURCE = "nate via top-priority"
# Log lines saved before List 503 name the Studio by its old name. They keep that name.
PAGE_SOURCES = (PAGE_SOURCE, "nate via List")
_IMAGE_ANSWER_SOURCE = "nate via Images"
_IMAGE_ANSWER_NEXT_STEP = "act on nate's answer to picture "
_LEGACY_RECEIPT = "List request receipt: "
_LEGACY_FEEDBACK = "Feedback to morty: "
_TAG_CHANGE_NOTE = "Tags: "
feedback_claims: set[tuple[Path, str]] = set()
feedback_claims_lock = threading.Lock()


class NoSchedule(StrEnum):
    UNSET = ""


@dataclass(frozen=True)
class ScheduledRun:
    start: datetime
    words: str
    start_feedback: str = ""


@dataclass(frozen=True)
class SkippedRun:
    words: str


@dataclass(frozen=True)
class RunException:
    number: int
    run: ScheduledRun | SkippedRun


class UseRuleEnd(StrEnum):
    RULE = "use the repeat rule"


@dataclass(frozen=True)
class RetainedFollowingRuns:
    numbers: frozenset[int]


@dataclass(frozen=True)
class ScheduledSeries:
    """Keep the run numbers and allowance across edits."""

    first: ScheduledRun
    rule: repeat_rule.RepeatRule
    run_allowance: int
    run_number_offset: int = 0
    exceptions: tuple[RunException, ...] = ()
    runs_used: int = 0
    finished_runs: frozenset[int] = frozenset()
    following_runs: RetainedFollowingRuns | UseRuleEnd = UseRuleEnd.RULE

    @property
    def skipped_runs(self) -> frozenset[int]:
        return frozenset(entry.number for entry in self.exceptions if isinstance(entry.run, SkippedRun))

    def finish_runs(self, numbers: Iterable[int]) -> ScheduledSeries:
        """Record finished runs after delivery or recovery."""
        requested = tuple(numbers)
        if any(type(number) is not int for number in requested):
            raise ListError("a run number must be an integer")
        new = frozenset(requested) - self.finished_runs - self.skipped_runs
        if not new:
            return self
        unissued = set(new)
        for run in self.runs():
            unissued.discard(run.number)
            if not unissued:
                break
        if unissued:
            raise ListError(f"the series did not issue run {min(unissued)}")
        return replace(self, finished_runs=self.finished_runs | new, runs_used=self.runs_used + len(new))

    def pending_count(self, end: repeat_rule.RunCount) -> int:
        settled = self.finished_runs | self.skipped_runs
        if isinstance(self.following_runs, RetainedFollowingRuns):
            return len(self.following_runs.numbers - settled)
        used = sum(self.run_number_offset < number <= self.run_number_offset + end.count for number in settled)
        return end.count - used

    def validate_run_times(self) -> None:
        instants: set[datetime] = set()
        for slot in self._slots():
            instant = slot.run.start.astimezone(UTC)
            if instant in instants:
                raise ListError("another run already uses this time")
            instants.add(instant)

    def _slots(self) -> Generator[SeriesRun]:
        exceptions = {entry.number: entry.run for entry in self.exceptions}
        settled = self.finished_runs | self.skipped_runs
        remaining = max(0, self.run_allowance - self.runs_used)
        retained = self.following_runs
        rule = self.rule
        if isinstance(retained, RetainedFollowingRuns):
            slot_limit = max(retained.numbers) - self.run_number_offset
            rule = replace(rule, end=repeat_rule.RunCount(slot_limit))
        else:
            slot_limit = remaining + sum(number > self.run_number_offset for number in settled)
        for number, original in enumerate(rule.runs(self.first.start, slot_limit), self.run_number_offset + 1):
            if isinstance(retained, RetainedFollowingRuns):
                if number not in retained.numbers and number not in self.finished_runs:
                    continue
            elif number not in settled:
                if remaining == 0:
                    break
                remaining -= 1
            run = exceptions.get(number, ScheduledRun(original, self.first.words))
            if isinstance(run, ScheduledRun):
                yield SeriesRun(number, original, run)

    def runs(self) -> Generator[SeriesRun]:
        """Yield pending runs in effective time order."""
        pending: Iterator[SeriesRun] = (run for run in self._slots() if run.number not in self.finished_runs)
        last_override = max((entry.number for entry in self.exceptions if isinstance(entry.run, ScheduledRun)),
                            default=self.run_number_offset)
        if last_override > self.run_number_offset:
            prefix: list[SeriesRun] = []
            for run in pending:
                if run.number > last_override:
                    pending = chain((run,), pending)
                    break
                prefix.append(run)

            def effective_start(run: SeriesRun) -> datetime:
                return run.run.start.astimezone(UTC)

            prefix.sort(key=effective_start)
            pending = merge(prefix, pending, key=effective_start)
        remaining = max(0, self.run_allowance - self.runs_used)
        yield from islice(pending, min(repeat_rule.MAX_RUN_DATES, remaining))

    def select_following_runs(self, selected: SeriesRun, rule: repeat_rule.RepeatRule,
                              run_allowance: int) -> RetainedFollowingRuns:
        """Select runs from the selected effective time through the new end.

        Keep eligible pending runs, including moved runs, in effective time order.
        For COUNT, keep the earliest pending runs up to the requested count.
        Fill any remaining places with new rule runs in time order.
        Deliver all selected runs in effective time order.
        """
        end = rule.end
        start = selected.run.start.astimezone(UTC)
        remaining = run_allowance - self.runs_used
        if remaining <= 0:
            raise ListError(f"the series has no runs left under the limit of {run_allowance}")
        count = end.count if isinstance(end, repeat_rule.RunCount) else remaining
        if count > remaining:
            raise ListError(f"COUNT exceeds the series limit of {run_allowance} runs")
        if isinstance(end, repeat_rule.RunUntil) and end.utc < start:
            raise ListError("UNTIL must be on or after the selected run")

        def in_scope(runs: Iterable[SeriesRun]) -> Iterator[int]:
            pending = dropwhile(lambda run: run.run.start.astimezone(UTC) < start, runs)
            if isinstance(end, repeat_rule.RunUntil):
                pending = takewhile(lambda run, cutoff=end.utc: run.run.start.astimezone(UTC) <= cutoff, pending)
            return (run.number for run in pending)

        open_rule = replace(rule, end=repeat_rule.RepeatUntilLimit.REACHED)
        search_allowance = self.runs_used + repeat_rule.MAX_RUN_DATES
        open_series = replace(self, rule=open_rule, run_allowance=search_allowance, following_runs=UseRuleEnd.RULE)
        numbers: set[int] = set()
        for number in chain(in_scope(self.runs()), in_scope(open_series.runs())):
            numbers.add(number)
            if len(numbers) == count:
                break
        if isinstance(end, repeat_rule.RunCount) and len(numbers) < count:
            raise ListError("COUNT exceeds the available following runs")
        return RetainedFollowingRuns(frozenset(numbers))

    def describe(self) -> str:
        rule = self.rule
        if isinstance(rule.end, repeat_rule.RunCount):
            rule = replace(rule, end=repeat_rule.RunCount(len(tuple(self.runs()))))
        return rule.describe(self.first.start)

    def next_run(self) -> SeriesRun | repeat_rule.NoNextRun:
        return next(self.runs(), repeat_rule.NoNextRun.REMAINING)


@dataclass(frozen=True)
class SeriesRun:
    number: int
    original: datetime
    run: ScheduledRun


Schedule = NoSchedule | ScheduledRun | ScheduledSeries


class AwaitingInstruction(StrEnum):
    OWNER = "waiting for instruction"


@dataclass(frozen=True)
class AwaitingConfirmation:
    deadline: datetime


class RunResult(StrEnum):
    CONFIRMED = "confirmed"
    NOT_CONFIRMED = "not confirmed"
    MANUALLY_SETTLED = "manually settled"


RunConfirmation = AwaitingInstruction | AwaitingConfirmation | RunResult


class RunNotice(StrEnum):
    OWNER_START = "owner start"
    PRODUCER_START = "producer start"
    PRODUCER_TIMEOUT = "producer timeout"
    # Only older records hold this phone push; the List never sends it.
    USER_TIMEOUT = "user timeout"


_START_NOTICES = (RunNotice.OWNER_START, RunNotice.PRODUCER_START)
_TIMEOUT_NOTICES = (RunNotice.PRODUCER_TIMEOUT,)
_OLDER_TIMEOUT_NOTICES = (RunNotice.USER_TIMEOUT, RunNotice.PRODUCER_TIMEOUT)


class NoticeState(StrEnum):
    READY = "ready"
    SENDING = "sending"
    ACCEPTED = "accepted"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class ScheduledNotice:
    kind: RunNotice
    state: NoticeState = NoticeState.READY

    def needs_check(self) -> bool:
        return self.kind is not RunNotice.USER_TIMEOUT and self.state in (NoticeState.READY, NoticeState.SENDING)


@dataclass(frozen=True)
class RunDelivery:
    key: str
    run: ScheduledRun
    title: str
    owner: staff.StaffId
    producer: staff.StaffId
    log_index: int
    confirmation: RunConfirmation
    notices: tuple[ScheduledNotice, ...]

    def log_text(self) -> str:
        due = _schedule_time_text(self.run.start)
        match self.confirmation:
            case RunResult.CONFIRMED:
                status = "Confirmed."
            case RunResult.NOT_CONFIRMED:
                status = "No confirmation."
            case RunResult.MANUALLY_SETTLED:
                status = "Settled by a manual state change."
            case AwaitingInstruction.OWNER:
                status = "Sending the instruction."
            case AwaitingConfirmation():
                owner = next(notice for notice in self.notices if notice.kind is RunNotice.OWNER_START)
                status = ("Instruction sent. Waiting for confirmation." if owner.state is NoticeState.ACCEPTED
                          else "Instruction uncertain. Waiting for confirmation.")
        if self.run.start_feedback and any(notice.kind in _START_NOTICES and notice.state is NoticeState.UNCERTAIN
                                           for notice in self.notices):
            status += " Delivery of Nate's words is uncertain."
        return f"Scheduled run due {due}. {status}"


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


class QuestionItemKind(StrEnum):
    TO_NATE = "question to nate"
    FROM_NATE = "question from nate"


class NoQuestionItem(Enum):
    ORDINARY = "ordinary List item"


@dataclass(frozen=True)
class NativeQuestionItem:
    kind: QuestionItemKind
    source_key: str


class ScheduleOperation(StrEnum):
    EDIT = "schedule"
    REMOVE = "unschedule"
    START_NOW = "start-now"


@dataclass(frozen=True)
class ListItem:
    number: int
    title: str
    owner: ItemOwner
    producer: staff.StaffId
    unit: str
    state: ItemState
    next_check: NextCheck
    eta: Eta
    unread_since: Timestamp
    parked_until: Parking
    blocked_by: tuple[ItemDependency, ...]
    related_to: tuple[int, ...]
    requested_by: ListRequester
    opened: Timestamp
    updated: Timestamp
    closed: Timestamp
    closing_words: str
    next_step: str
    latest_status: str
    evidence: str
    done_when: str
    log: tuple[ItemChange, ...]
    reviews: tuple[str, ...] = ()
    questions: tuple[question_record.Question, ...] = ()
    schedule: Schedule = NoSchedule.UNSET
    run_deliveries: tuple[RunDelivery, ...] = ()
    new_item_draft_id: list_draft.ListDraftOrigin = list_draft.NoNewItemDraft.ABSENT
    asks: tuple[Ask, ...] = ()
    report: ListReport | NoListReport = NoListReport.ABSENT
    filed_exchanges: tuple[list_exchange.FiledExchange, ...] = ()
    native_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY
    legacy_read_replies: frozenset[UnreadAnswerId] = frozenset()
    keyless_question_kind: QuestionItemKind | NoQuestionItem = NoQuestionItem.ORDINARY
    tags: tuple[Tag, ...] = ()
    # The type a producer picked. A report or a question gives its own type.
    item_type: ItemType | NoItemType = NoItemType.ABSENT
    # The one thing nate does before a Needs me item can go on.
    needs_me_sentence: str = ""
    description: str = ""
    # List 1103: the tip branch of a Working item; items in one tip share it.
    work_group: str = ""
    # List 1126: an item with After links starts this many hours after the items before it are complete; 0 is at once.
    start_delay_hours: int = 0
    marks: frozenset[ItemMark] = NO_ITEM_MARKS
    retired_eta: RetiredEta | NoRetiredEta = NoRetiredEta.ABSENT
    eta_move_request: EtaMoveRequest = EtaMoveRequest.ABSENT
    closed_by: str = ""
    conversation: list_exchange.Conversation | None = None

    @property
    def question_kind(self) -> QuestionItemKind | NoQuestionItem:
        """Question rules follow the current type: a work type keeps the question record but drops its rules."""
        if work_type(self):
            return NoQuestionItem.ORDINARY
        return self.native_question.kind if isinstance(self.native_question, NativeQuestionItem) else self.native_question

    @property
    def unread_at(self) -> Timestamp:
        if isinstance(self.question_kind, QuestionItemKind) and self.unread_since is NoTimestamp.UNSET:
            return max((change.time for change in _unread_question_replies(self)), default=NoTimestamp.UNSET)
        return self.unread_since

    def __post_init__(self) -> None:
        if self.state in (ItemState.DELIVERED, ItemState.CLOSED):
            object.__setattr__(self, "marks", NO_ITEM_MARKS)
            object.__setattr__(self, "needs_me_sentence", "")
        if self.state != ItemState.CLOSED or not isinstance(self.unread_since, datetime):
            return
        if isinstance(self.native_question, NativeQuestionItem) and next(_unread_question_replies(self), None) is not None:
            return
        # A Closed item can have an unread answer after its last close.
        for entry in reversed(self.log):
            if isinstance(entry.what, (QuestionAnswered, ReturnedAnswer)):
                if entry.time == self.unread_since:
                    return
                break
            if (isinstance(entry.what, MarkedRead) and _read_through(entry) >= self.unread_since
                    or isinstance(entry.what, FieldChange) and entry.what.action == "Closed"):
                break
        object.__setattr__(self, "unread_since", NoTimestamp.UNSET)

    @property
    def id(self) -> str:
        return f"L{self.number}"

    @property
    def state_entered(self) -> Timestamp:
        entered = self.opened
        for _, moment in self._state_transitions():
            entered = moment
        return entered

    def _state_transitions(self) -> Iterator[tuple[ItemState | LegacyWaitState, datetime]]:
        state: ItemState | LegacyWaitState = ItemState.NEW
        for entry in self.log:
            event = entry.what
            next_state = state
            if isinstance(event, FieldChange):
                next_state = ItemState.CLOSED if event.action == "Closed" else event.fields.get("state", state)
            elif isinstance(event, Reopened) or event == "Reopened":
                next_state = ItemState.NEW
            if next_state != state:
                state = next_state
                yield state, entry.time

    @property
    def repair_revision(self) -> RepairRevision | NoRepairRevision:
        bug = item_type(self) is ItemType.BUG
        if self.state is ItemState.CLOSED or (
                not bug and (not isinstance(self.report, ListReport) or self.state is not ItemState.DELIVERED)):
            return NoRepairRevision.ABSENT
        facts = (str(self.state_entered), self.next_step, self.owner, self.producer)
        if bug:
            schedule = self.schedule
            facts = (*facts, self.state, "" if schedule is NoSchedule.UNSET else schedule_revision(schedule))
        text = json.dumps(facts, ensure_ascii=False)
        return RepairRevision(hashlib.sha256(text.encode()).hexdigest())

    @property
    def latest_status_time(self) -> Timestamp:
        for entry in reversed(self.log):
            if isinstance(entry.what, FieldChange) and "latest_status" in entry.what.fields:
                return entry.time
        return NoTimestamp.UNSET


def native_question_kind(exchange: list_exchange.Exchange) -> QuestionItemKind | NoQuestionItem:
    if exchange.source is list_exchange.Source.STAFF_QUESTION and exchange.source_key.startswith("question/"):
        return QuestionItemKind.TO_NATE
    if exchange.source is list_exchange.Source.SCOPED_REPLY and exchange.source_key.startswith("submission/question/"):
        return QuestionItemKind.FROM_NATE
    return NoQuestionItem.ORDINARY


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


def _project_conversation_questions(item: ListItem) -> ListItem:
    return replace(item, questions=list_exchange.project_questions(item.questions, item.conversation))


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
    for question in item.questions:
        identity = question.question_id
        messages.append(list_exchange.Message(identity, list_exchange.Nate.USER, question.words,
                        datetime.fromisoformat(question.asked_at), local_question=identity,
                        recipient=question.recipient_id(keeper)))
        if question.answer is not None:
            # The old List answer has no sender field. Do not infer the sender from its route.
            return None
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


def save_message(
    keeper: staff.StaffId, identity: str, *, sender: staff.StaffId | list_exchange.Nate,
    action: list_exchange.ConversationAction, words: str, reply_to: str = "", request: str,
    recipient: staff.StaffId | None = None, notify: bool = False,
    check: Callable[[ListItem], object] | None = None,
    source: tuple[list_exchange.FiledExchange, ...] | None = None,
    unavailable_producer: staff.StaffId | None = None,
    outbound_words: str = "", log_source: str = "", answered_at: datetime | None = None,
    locked_store: _LockedListStore | None = None,
) -> SavedMessage | None:
    """Save the conversation before a caller claims delivery."""
    with (_LockedListStore.hold(keeper) if locked_store is None else nullcontext(locked_store)) as locked:
        store = locked.records()
        item = load(keeper, identity)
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
        replies = conversation.replies()
        if opened:
            if recipient is None:
                raise ListError("A question needs a recipient.")
            if reply_to and not any(message.id == reply_to for message in conversation.messages):
                raise ListError("The question has no saved message to follow.")
            if not reply_to and conversation.messages:
                reply_to = conversation.messages[-1].id
        elif not any(message.id == reply_to and message.action is list_exchange.ConversationAction.ASK
                     for message in conversation.messages) or reply_to in replies or reply_to in conversation.cancelled:
            raise ListError("The selected question has no open reply.")
        question_ids = [question.question_id for question in item.questions]
        question_ids.extend(entry.what.question.question_id for entry in item.log
                            if isinstance(entry.what, QuestionClosed))
        local_id = f"Q{1 + max((int(key[1:]) for key in question_ids), default=0)}" if opened else ""
        key = local_id or f"message/{request}"
        moment = now()
        intent = list_exchange.SendIntent(recipient, secrets.token_hex(32)) if notify and recipient is not None else None
        message = list_exchange.Message(key, sender, words, answered_at or moment, reply_to, request, action,
                                        intent, local_id, recipient if opened else None, unavailable_producer)
        changed = _project_conversation_questions(replace(item, updated=moment, conversation=conversation.append(message)))
        if outbound_words and intent is not None:
            notice = PageFeedback(intent.key, outbound_words, action="action-words", recipient=intent.recipient,
                                  origin=PageNoticeOrigin.CLI, carries_action_words=True)
            changed = replace(changed, log=(*changed.log, ItemChange(moment, notice, PAGE_SOURCE)))
        if opened:
            if item.question_kind is not NoQuestionItem.ORDINARY and item.state in (ItemState.NEW, ItemState.ANSWERED):
                changed = _move_question(changed, QuestionMove.FOLLOW_UP, ItemState.WORKING, moment, PAGE_SOURCE)
            followup = item.question_kind is not NoQuestionItem.ORDINARY
            if followup:
                changed = _with_marks(_clear_unread(changed), changed.marks - {ItemMark.NEW_ANSWER})
            receipt = QuestionRequestReceipt(PageRequest(request, "question", words), local_id, followup)
            changed = replace(changed, log=(*changed.log, ItemChange(moment, receipt, PAGE_SOURCE)))
        elif action is list_exchange.ConversationAction.REPLY:
            target = next(message for message in conversation.messages if message.id == reply_to)
            event = QuestionAnswered(target.local_question) if target.local_question else None
            if event is not None:
                changed = replace(changed, log=(*changed.log, ItemChange(moment, event, log_source or str(sender))))
            changed = replace(changed, unread_since=moment)
        if changed.conversation is not None:
            turn = changed.conversation.turn
            if turn is list_exchange.ConversationTurn.CLOSED and item.question_kind is not NoQuestionItem.ORDINARY:
                changed = _with_marks(changed, changed.marks - {ItemMark.NEEDS_ME, ItemMark.NEW_ANSWER})
                changed = _move_question(changed, QuestionMove.FILE, ItemState.CLOSED, moment, PAGE_SOURCE)
            elif not opened and (turn is list_exchange.ConversationTurn.NATE or item.question_kind is NoQuestionItem.ORDINARY):
                if item.question_kind is not NoQuestionItem.ORDINARY and item.state in (ItemState.WORKING, ItemState.CLOSED):
                    changed = _move_question(changed, QuestionMove.REPLY, ItemState.ANSWERED, moment, PAGE_SOURCE)
                elif item.question_kind is NoQuestionItem.ORDINARY and changed.state in MARKABLE_STATES:
                    changed = _record_marks(changed, changed.marks | {ItemMark.NEW_ANSWER}, moment, log_source or str(sender))
        try:
            _save_ask_changes(store, item, changed)
        except AtomicDurabilityUnconfirmed:
            saved = load(keeper, identity)
            if saved.conversation != changed.conversation:
                raise
        return SavedMessage(changed, message)


def native_question_origins(exchanges: Iterable[list_exchange.FiledExchange]) -> set[NativeQuestionItem]:
    return {NativeQuestionItem(kind, exchange.source_key) for exchange in exchanges
            if isinstance(kind := native_question_kind(exchange), QuestionItemKind)}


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
            places = fields.get(new_item_dialog.CONSOLE_PLACE_PREFIX + "studio", [])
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


def original_question_link(item: ListItem) -> str:
    """Find the Review link saved when this List item was added."""
    if isinstance(item.report, ListReport):
        return ""
    return _original_question_link(iter(item.log))


def _original_question_link(log: Iterator[ItemChange]) -> str:
    added = next(log, None)
    if added is None:
        return ""
    if (not is_page_source(added.source) and added.source not in ("nate via New item", "nate via /new_item")
            and isinstance(new_item_dialog.command_filing_source(added.source), new_item_dialog.NoCommandFiling)):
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


class AllItems(StrEnum):
    INCLUDED = "all items"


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


class ItemFieldChanges(TypedDict, total=False):
    title: str
    owner: ItemOwner
    producer: staff.StaffId
    unit: str
    marks: frozenset[ItemMark]
    next_check: NextCheck
    blocked_by: tuple[ItemDependency, ...]
    related_to: tuple[int, ...]
    requested_by: ListRequester
    next_step: str
    latest_status: str
    evidence: str
    done_when: str
    schedule: Schedule
    item_type: ItemType
    needs_me_sentence: str
    description: str
    work_group: str
    start_delay_hours: int


class ItemChanges(ItemFieldChanges, total=False):
    eta: Eta
    state: ItemState
    tags: tuple[Tag, ...]


class LogFields(ItemFieldChanges, total=False):
    eta: Eta | LegacyEtaWord
    state: ItemState | LegacyWaitState
    parked_until: Parking
    closing_words: str
    closer_name: str


@dataclass(frozen=True)
class FieldChange:
    action: Literal["Added", "Updated", "Parked", "Closed"]
    fields: LogFields


@dataclass(frozen=True)
class OwnerUpdateChange(FieldChange):
    """Record an update from the item's owner."""

    action: Literal["Updated"]


@dataclass(frozen=True)
class TagsChanged:
    tags: tuple[Tag, ...]


@dataclass(frozen=True)
class LegacyFieldChange(FieldChange):
    """Keep the original note for the unread update identity."""

    note: str


@dataclass(frozen=True)
class PageParkingChange(FieldChange):
    """Link the parking change to the List page request."""

    action: Literal["Parked"]
    request: str


@dataclass(frozen=True)
class QuestionAnswered:
    question_id: str


@dataclass(frozen=True)
class ReturnedAnswerId:
    """Identify the filed exchange that supplied the answer."""

    source_key: str
    exchange_id: str


@dataclass(frozen=True)
class ReturnedAnswer:
    identity: ReturnedAnswerId
    words: str


class ChangeVerdict(str):
    """Store the exact words and supply a one-line note for the List log."""

    evidence_key: str
    words: str

    def __new__(cls, evidence_key: str, words: str) -> ChangeVerdict:
        event = super().__new__(cls, f"{_CHANGE_VERDICT_NOTE}{evidence_key}: " + " ".join(words.splitlines()))
        event.evidence_key = evidence_key
        event.words = words
        return event


type UnreadAnswerId = str | ReturnedAnswerId


@dataclass(frozen=True)
class QuestionClosed:
    question: question_record.Question


@dataclass(frozen=True)
class MarkedRead:
    """nate read the item. `through` is the last reply time the page showed when it differs from the log time."""

    through: Timestamp = NoTimestamp.UNSET


def _read_through(change: ItemChange) -> datetime:
    """Give the time up to which a read covers replies: the shown time of a page read, else the log time."""
    content = change.what
    return content.through if isinstance(content, MarkedRead) and isinstance(content.through, datetime) else change.time


@dataclass(frozen=True, kw_only=True)
class MarkedReadKeepingUpdates(MarkedRead):
    """Read the shown replies and keep the updates from this log index unread."""

    first_unseen: int


@dataclass(frozen=True)
class Reopened:
    pass


@dataclass(frozen=True)
class Unparked:
    pass


class ItemDelivered(StrEnum):
    RECORDED = "delivered"


@dataclass(frozen=True)
class LinkedChangeDelivered:
    key: str


@dataclass(frozen=True)
class UnparkedForDelivery(Unparked):
    reason: ItemDelivered | LinkedChangeDelivered


@dataclass(frozen=True)
class ReviewLinksChanged:
    action: Literal["Linked reviews", "Unlinked reviews"]
    keys: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceCopyRemoved:
    copy: Literal["checkins.json", "the List row"]


@dataclass(frozen=True)
class AskOpened:
    """Keep the ask as the producer opened it."""

    ask: Ask


@dataclass(frozen=True)
class AskWithdrawn:
    ask: Ask
    reason: str


@dataclass(frozen=True)
class GoGiven:
    """Keep the closed ask with the go id of nate's click."""

    ask: Ask


@dataclass(frozen=True)
class GoStateChanged:
    ask: Ask


@dataclass(frozen=True)
class GoNotDelivered:
    """Show nate that the Go message did not reach one recipient."""

    ask: Ask
    recipient: staff.StaffId


PageReceipt = PageRequest | QuestionRequestReceipt | UnparkNoChangeReceipt
PageActivity = PageFeedback | PageReceipt
ListEvent = (FieldChange | TagsChanged | QuestionAnswered | ReturnedAnswer | QuestionClosed | MarkedRead | Reopened
             | Unparked | ReviewLinksChanged | EvidenceCopyRemoved | AskOpened
             | AskWithdrawn | GoGiven | GoStateChanged | GoNotDelivered | PageActivity)
LogContent = str | ListEvent


class NextNumber(StrEnum):
    AVAILABLE = "next available number"


def _store(keeper: staff.StaffId) -> record_store.NumberedRecords:
    return list_draft.list_records(keeper, ListError)


@contextmanager
def locked_item(keeper: staff.StaffId, identity: str) -> Generator[ListItem]:
    """Read the item and hold its List write lock."""
    with _store(keeper).locked():
        yield load(keeper, identity)


def folder(keeper: staff.StaffId) -> Path:
    return _store(keeper).folder()


def list_folder_identity(keeper: staff.StaffId) -> Path:
    return record_store.folder_identity(folder(keeper))


def destination_key(destination: investigation.ListDestination) -> tuple[Path, int]:
    return list_folder_identity(destination.keeper), destination.number


def unique_destinations(destinations: Iterable[investigation.ListDestination]) -> tuple[investigation.ListDestination, ...]:
    """Keep the first saved keeper for each physical row."""
    by_row: dict[tuple[Path, int], investigation.ListDestination] = {}
    for destination in destinations:
        _ = by_row.setdefault(destination_key(destination), destination)
    return tuple(by_row.values())


def same_destination(first: investigation.ListDestination, second: investigation.ListDestination) -> bool:
    return destination_key(first) == destination_key(second)


def _same_list_item(first_keeper: staff.StaffId, first_id: str,
                    second_keeper: staff.StaffId, second_id: str) -> bool:
    if first_id != second_id:
        return False
    number = int(first_id.removeprefix("L"))
    return same_destination(investigation.ListDestination(first_keeper, number),
                            investigation.ListDestination(second_keeper, number))


def now() -> datetime:
    return datetime.now(UTC)


def time_value(text: str) -> Timestamp:
    """Read an offset time or a local date; an empty field has no timestamp."""
    if not text:
        return NoTimestamp.UNSET
    value = datetime.fromisoformat(text)
    if len(text) == 10:
        value = value.replace(tzinfo=user_zone())
    _validate_time(value)
    return value


def read_parking_time(text: str) -> question_path.LaterValue:
    def local_date(value: datetime) -> datetime:
        if len(text) != 10:
            _validate_time(value)
        return value.replace(tzinfo=user_zone())

    return question_path.read_later(text, local_date)


def parking_value(text: str) -> Parking:
    return read_parking_time(text) if text else NoTimestamp.UNSET


def later_value(parking: Parking) -> question_path.Later:
    return question_path.NO_LATER if parking is NoTimestamp.UNSET else parking


def parking_active(value: Parking, moment: datetime) -> bool:
    return question_path.later_active(later_value(value), moment)


def require_active_parking(value: Parking, moment: datetime) -> None:
    """Refuse a parking deadline that has passed."""
    if not parking_active(value, moment):
        raise ParkingDeadlinePassed("Choose a future parking date.")


def _request_parking(value: Parking) -> Parking:
    return value.astimezone(UTC) if isinstance(value, datetime) else value


def _required_time(text: str) -> datetime:
    value = time_value(text)
    if not isinstance(value, datetime):
        raise ListError("a required time is empty")
    return value


def _scheduled_time(text: str) -> datetime:
    stamp, bracket, zone = text.partition("[")
    if not re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", stamp):
        raise ListError("a schedule start needs an ISO date, time, and time zone")
    value = datetime.fromisoformat(stamp)
    if bracket:
        try:
            if not zone.endswith("]"):
                raise ValueError("missing closing bracket")
            named = ZoneInfo(zone[:-1])
        except (ZoneInfoNotFoundError, ValueError):
            raise ListError("use an IANA time zone such as [America/Los_Angeles]") from None
        try:
            local = value.astimezone(named) if value.utcoffset() is not None else value.replace(tzinfo=named)
        except OverflowError:
            raise ListError("the start is outside the supported date range in its time zone") from None
        if local.replace(tzinfo=None) != value.replace(tzinfo=None):
            _ = _validate_schedule_time(value.replace(tzinfo=named))
            raise ListError("the start offset does not match its time zone")
        value = local
    _ = _validate_schedule_time(value)
    return value


def _validate_schedule_time(value: datetime) -> datetime:
    try:
        return repeat_rule.start_instant(value)
    except ValueError as error:
        raise ListError(str(error)) from None


def _schedule_time_text(value: datetime) -> str:
    zone = value.tzinfo
    return value.isoformat() + (f"[{zone.key}]" if isinstance(zone, ZoneInfo) else "")


def _scheduled_run_fields(run: ScheduledRun) -> dict[str, object]:
    fields: dict[str, object] = {"start": _schedule_time_text(run.start), "do": run.words}
    if run.start_feedback:
        fields["start_feedback"] = run.start_feedback
    return fields


def _read_scheduled_run(fields: dict[str, object]) -> ScheduledRun:
    return ScheduledRun(_scheduled_time(_field_text(fields.get("start"), "start")),
                        _field_text(fields.get("do"), "do"),
                        _field_text(fields.get("start_feedback", ""), "start_feedback"))


def _schedule_fields(schedule: Schedule) -> dict[str, object] | None:
    if isinstance(schedule, NoSchedule):
        return None
    first = schedule.first if isinstance(schedule, ScheduledSeries) else schedule
    fields = _scheduled_run_fields(first)
    if isinstance(schedule, ScheduledSeries):
        fields.update(repeat=schedule.rule.rrule, run_allowance=schedule.run_allowance,
                      runs_before=schedule.run_number_offset, runs_used=schedule.runs_used,
                      finished_runs=sorted(schedule.finished_runs))
        if isinstance(schedule.following_runs, RetainedFollowingRuns):
            fields["following_runs"] = sorted(schedule.following_runs.numbers)
        fields["exceptions"] = [
            {"number": entry.number, "removed": True, "words": entry.run.words} if isinstance(entry.run, SkippedRun)
            else {"number": entry.number, **_scheduled_run_fields(entry.run)}
            for entry in schedule.exceptions
        ]
    return fields


def _read_run_numbers(raw: object, label: str) -> frozenset[int]:
    if isinstance(raw, list):
        numbers = cast(list[object], raw)
        if all(type(number) is int for number in numbers):
            result = frozenset(cast(list[int], numbers))
            if len(result) == len(numbers):
                return result
    raise ListError(f"invalid {label} run numbers")


def _read_schedule(raw: object, legacy_allowance: Callable[[], int]) -> Schedule:
    if raw is None:
        return NoSchedule.UNSET
    fields = _json_fields(raw)
    first = _read_scheduled_run(fields)
    schedule: Schedule = first
    if fields.keys() - {"start_feedback"} != {"start", "do"}:
        required = {"start", "do", "repeat", "runs_before", "exceptions"}
        with_progress = required | {"runs_used", "finished_runs"}
        schedule_keys = fields.keys() - {"run_allowance", "start_feedback"}
        if schedule_keys not in (required, required | {"runs_used"}, with_progress, with_progress | {"following_runs"}):
            raise ListError("invalid schedule fields")
        run_allowance = fields["run_allowance"] if "run_allowance" in fields else legacy_allowance()
        if type(run_allowance) is not int or run_allowance < 1:
            raise ListError("invalid schedule run allowance")
        run_number_offset = fields["runs_before"]
        runs_used = fields.get("runs_used", run_number_offset)
        rows = fields["exceptions"]
        if (type(run_number_offset) is not int or type(runs_used) is not int or runs_used < 0
                or run_number_offset < 0 or not isinstance(rows, list)):
            raise ListError("invalid schedule run history")
        exceptions: list[RunException] = []
        for raw_row in cast(list[object], rows):
            entry = _json_fields(raw_row)
            number = entry.get("number")
            if type(number) is not int:
                raise ListError("a schedule exception needs a run number")
            if entry.keys() in ({"number", "removed"}, {"number", "removed", "words"}) and entry["removed"] is True:
                run: ScheduledRun | SkippedRun = SkippedRun(_field_text(entry.get("words", ""), "skip words"))
            elif entry.keys() - {"start_feedback"} == {"number", "start", "do"}:
                run = _read_scheduled_run(entry)
            else:
                raise ListError("invalid schedule exception")
            exceptions.append(RunException(number, run))
        skipped = frozenset(entry.number for entry in exceptions if isinstance(entry.run, SkippedRun))
        if "finished_runs" in fields:
            finished = _read_run_numbers(fields["finished_runs"], "finished")
        else:
            if run_number_offset > runs_used:
                raise ListError("invalid schedule run history")
            finished = frozenset(range(1, runs_used + 1)) - skipped
            runs_used = len(finished | skipped)
        following_runs = (RetainedFollowingRuns(_read_run_numbers(fields["following_runs"], "following"))
                          if "following_runs" in fields else UseRuleEnd.RULE)
        schedule = ScheduledSeries(first, repeat_rule.parse(_field_text(fields["repeat"], "repeat")), run_allowance,
                                   run_number_offset, tuple(exceptions), runs_used, finished, following_runs)
    _validate_schedule(schedule)
    return schedule


def _run_delivery_fields(delivery: RunDelivery) -> dict[str, object]:
    confirmation = delivery.confirmation
    return {"key": delivery.key, **_scheduled_run_fields(delivery.run),
            "title": delivery.title, "owner": delivery.owner, "producer": delivery.producer,
            "log_index": delivery.log_index,
            "confirmation": "waiting for confirmation" if isinstance(confirmation, AwaitingConfirmation) else confirmation,
            "confirm_by": _time_text(confirmation.deadline) if isinstance(confirmation, AwaitingConfirmation) else "",
            "notices": [[notice.kind, notice.state] for notice in delivery.notices]}


def _read_run_delivery(raw: object) -> RunDelivery:
    fields = _json_fields(raw)
    index = fields.get("log_index")
    if type(index) is not int:
        raise ListError("invalid scheduled run log reference")
    confirm_by = _field_text(fields.get("confirm_by"), "confirm_by")
    if "confirmation" in fields:
        rows = fields.get("notices")
        if not isinstance(rows, list):
            raise ListError("invalid scheduled run notices")
        notices: list[ScheduledNotice] = []
        for row in cast(list[object], rows):
            match row:
                case [str(kind), str(state)]:
                    notices.append(ScheduledNotice(RunNotice(kind), NoticeState(state)))
                case _:
                    raise ListError("invalid scheduled run notice")
        name = _field_text(fields["confirmation"], "confirmation")
        if name == "waiting for confirmation":
            confirmation: RunConfirmation = AwaitingConfirmation(_required_time(confirm_by))
        else:
            if confirm_by:
                raise ListError("unexpected scheduled run confirmation deadline")
            confirmation = AwaitingInstruction.OWNER if name == AwaitingInstruction.OWNER else RunResult(name)
    else:
        # An earlier delivery can have attempted a send without saving acceptance.
        pending = fields.get("pending")
        if not isinstance(pending, list):
            raise ListError("invalid pending scheduled run notices")
        outstanding = tuple(RunNotice(_field_text(kind, "pending notice")) for kind in cast(list[object], pending))
        result = _field_text(fields.get("result"), "result")
        if result == "waiting":
            confirmation = (AwaitingInstruction.OWNER if RunNotice.OWNER_START in outstanding
                            else AwaitingConfirmation(_required_time(confirm_by)))
        else:
            confirmation = RunResult(result)
        kinds = (*_START_NOTICES, *_TIMEOUT_NOTICES) if confirmation is RunResult.NOT_CONFIRMED else _START_NOTICES
        notices = [ScheduledNotice(kind, NoticeState.SENDING if kind in outstanding else NoticeState.ACCEPTED)
                   for kind in kinds]
    return RunDelivery(_field_text(fields.get("key"), "key"),
                       _read_scheduled_run(fields),
                       _field_text(fields.get("title"), "title"),
                       staff_id(_field_text(fields.get("owner"), "owner"), "run owner"),
                       staff_id(_field_text(fields.get("producer"), "producer"), "run producer"),
                       index, confirmation, tuple(notices))


def _read_run_deliveries(fields: dict[str, str]) -> tuple[RunDelivery, ...]:
    if "run_deliveries" not in fields:
        legacy = cast(object, json.loads(fields.get("run_delivery", "null")))
        return (_read_run_delivery(legacy),) if legacy is not None else ()
    rows = cast(object, json.loads(fields["run_deliveries"]))
    if not isinstance(rows, list):
        raise ListError("invalid scheduled run deliveries")
    return tuple(_read_run_delivery(row) for row in cast(list[object], rows))


def _validate_scheduled_run(run: ScheduledRun) -> None:
    _ = _validate_schedule_time(run.start)
    if not _field_text(run.words, "do").strip():
        raise ListError("a Scheduled item needs words for At that time, do this")


def _validate_schedule(schedule: object) -> None:
    if isinstance(schedule, NoSchedule):
        return
    if isinstance(schedule, ScheduledRun):
        _validate_scheduled_run(schedule)
        return
    if not isinstance(schedule, ScheduledSeries):
        raise ListError("invalid List field: schedule")
    _validate_scheduled_run(schedule.first)
    if type(schedule.run_allowance) is not int or schedule.run_allowance < 1:
        raise ListError("invalid schedule run allowance")
    skipped = schedule.skipped_runs
    if (type(schedule.run_number_offset) is not int or schedule.run_number_offset < 0 or type(schedule.runs_used) is not int
            or any(type(number) is not int or number < 1 for number in schedule.finished_runs)
            or schedule.finished_runs & skipped or schedule.runs_used != len(schedule.finished_runs | skipped)):
        raise ListError("invalid schedule run progress")
    if repeat_rule.parse(schedule.rule.rrule) != schedule.rule:
        raise ListError("invalid schedule repeat rule")
    rule = schedule.rule
    retained = schedule.following_runs
    if isinstance(retained, RetainedFollowingRuns):
        if (not retained.numbers
                or any(type(number) is not int or not 0 < number - schedule.run_number_offset <= repeat_rule.MAX_RUN_DATES
                       for number in retained.numbers)):
            raise ListError("invalid following run selection")
        rule = replace(rule, end=repeat_rule.RepeatUntilLimit.REACHED)
    rule.validate_start(schedule.first.start)
    seen: set[int] = set()
    for entry in schedule.exceptions:
        if type(entry.number) is not int or entry.number < 1 or entry.number in seen:
            raise ListError("a schedule exception must name a distinct run number")
        seen.add(entry.number)
        if isinstance(entry.run, ScheduledRun):
            if entry.number <= schedule.run_number_offset:
                raise ListError("an override must name a run in the current series")
            _validate_scheduled_run(entry.run)
        else:
            _ = _field_text(entry.run.words, "skip words")


def series_run_limit() -> int:
    settings = conf.read("the_list")
    limit = settings.origin("series_run_limit", conf.positive_whole)
    if not isinstance(limit, conf.UsableLiveValue):
        raise ListError(f"a repeat needs a valid series_run_limit in {settings.source}")
    return limit.value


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


def _time_text(value: Timestamp) -> str:
    return value.isoformat() if isinstance(value, datetime) else ""


ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[0-9:.+Z-]+)?")


def next_check_value(text: str) -> NextCheck:
    if not text or ISO_TIME.fullmatch(text):
        return time_value(text)
    _line(text, "next check")
    return CheckCondition(text)


def next_check_text(value: NextCheck) -> str:
    return value.text if isinstance(value, CheckCondition) else _time_text(value)


def eta_value(text: str) -> Eta:
    if text in LegacyEtaWord:
        return EtaStatus.NO_ETA_YET
    if text in EtaStatus:
        return EtaStatus(text)
    parts = text.split("/")
    if len(parts) not in (1, 2) or not all(ISO_TIME.fullmatch(part) for part in parts):
        _line(text, "ETA")
        return EtaDescription(text)
    if len(parts) == 1:
        return _required_time(text)
    earliest, latest = (_required_time(part) for part in parts)
    if earliest > latest:
        raise ListError("the ETA range ends before it starts")
    return EtaRange(earliest, latest)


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


def eta_text(value: Eta | LegacyEtaWord) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, EtaRange):
        return f"{value.earliest.isoformat()}/{value.latest.isoformat()}"
    return value.text if isinstance(value, EtaDescription) else value.value


def working_eta(eta: Eta) -> Eta:
    """Give the ETA for Working state. Keep dates and legacy ETA descriptions."""
    return EtaStatus.NO_ETA_YET if isinstance(eta, EtaStatus) else eta


def _with_working_eta(item: ListItem) -> ListItem:
    eta = working_eta(item.eta) if item.state is ItemState.WORKING else item.eta
    return replace(item, eta=eta) if eta != item.eta else item


def eta_due(eta: Eta) -> datetime | None:
    if isinstance(eta, datetime):
        return eta
    if isinstance(eta, date) and eta < date.max:
        return datetime.combine(eta + timedelta(days=1), time.min, tzinfo=user_zone())
    if isinstance(eta, EtaRange):
        return eta.latest
    return None


def _eta_kind(eta: Eta | LegacyEtaWord) -> Literal["text", "time or status"]:
    return "text" if isinstance(eta, EtaDescription) else "time or status"


def _read_eta(text: str, kind: str) -> Eta:
    if kind == "text":
        _line(text, "ETA")
        return EtaStatus.NO_ETA_YET if text in LegacyEtaWord else EtaDescription(text)
    if kind == "time or status":
        if len(text) == 10 and ISO_TIME.fullmatch(text):
            return date.fromisoformat(text)
        eta = eta_value(text)
        if not isinstance(eta, EtaDescription):
            return eta
    raise ListError("the ETA value must match its kind")


def _line(value: str, name: str) -> None:
    if not value.strip() or value.splitlines() != [value]:
        raise ListError(f"{name} must have one nonempty line")


def _log_line(value: str, name: str) -> None:
    if not value.strip() or "\n" in value or "\r" in value:
        raise ListError(f"{name} must have one nonempty line")


def _validate_log_source(source: str) -> None:
    _log_line(source, "source")
    if " — " in source:
        raise ListError("A log source cannot contain its separator.")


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


def staff_id(value: str, name: str) -> staff.StaffId:
    """Read a staff ID in a List record."""
    if not value or Path(value).name != value or value in (".", ".."):
        raise ListError(f"invalid {name} staff id")
    return staff.StaffId(value)


def _field_text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ListError(f"invalid List field: {name}")
    return value


# Records written before item 941 keep the old state names.
_LEGACY_STATES = {"Waiting for nate": LegacyWaitState.NEEDS_ME, "Repaired": ItemState.DELIVERED, "Done": ItemState.CLOSED}
# A Done record has no closed time. It reads as Closed at its last update.
_LEGACY_DONE = "Done"


def _stored_state(value: str) -> ItemState | LegacyWaitState:
    if value in _LEGACY_STATES:
        return _LEGACY_STATES[value]
    if value in LegacyWaitState:
        return LegacyWaitState(value)
    if value not in ItemState:
        raise ListError("invalid item state")
    return ItemState(value)


def _read_marks(value: object) -> frozenset[ItemMark]:
    if not isinstance(value, list):
        raise ListError("marks must be a list")
    marks: set[ItemMark] = set()
    for mark in cast(list[object], value):
        word = _field_text(mark, "mark")
        if word not in ItemMark:
            raise ListError(f"invalid item mark: {word}")
        marks.add(ItemMark(word))
    return frozenset(marks)


def ordered_marks(marks: frozenset[ItemMark]) -> list[ItemMark]:
    return [mark for mark in ItemMark if mark in marks]


def _with_marks(item: ListItem, marks: frozenset[ItemMark]) -> ListItem:
    sentence = item.needs_me_sentence if ItemMark.NEEDS_ME in marks else ""
    return replace(item, marks=marks, needs_me_sentence=sentence)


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
    changed = _with_marks(item, marks)
    if not (fields := _mark_log_fields(item, changed)):
        return item
    event = ItemChange(moment, FieldChange("Updated", fields), source)
    return replace(changed, updated=max(item.updated, moment), log=(*changed.log, event))


def _requester(value: str) -> ListRequester:
    if value in RequestedBy:
        return RequestedBy(value)
    if staff_record.valid_staff_id(value):
        return staff.StaffId(value)
    if value.endswith(new_item_dialog.NO_STAFF_ROW):
        session = value.removesuffix(new_item_dialog.NO_STAFF_ROW)
        if new_item_dialog.valid_filing_session(session):
            return SessionRequester(value)
    raise ListError("invalid requester")


def filing_requester(author: staff.StaffId, members: staff.StaffSnapshot) -> ListRequester:
    member = members.by_id(author)
    return requester_for(member) if member is not None else _requester(author)


def _validate_unit(value: str) -> None:
    if value and value.splitlines() != [value]:
        raise ListError("unit must have one line")


def _validate_time(value: Timestamp) -> None:
    if isinstance(value, datetime) and value.utcoffset() is None:
        raise ListError("a time must have a time zone")


def _validate_closing_words(value: str) -> None:
    if not value.strip():
        raise ListError("closing words must not be empty")


def _validate_dependencies(entries: tuple[ItemDependency, ...], number: int) -> None:
    for dependency in entries:
        if dependency.number < 1 or dependency.number == number:
            raise ListError("an item cannot depend on itself or a nonpositive number")
        _line(dependency.condition, "dependency condition")
    if len({entry.number for entry in entries}) != len(entries):
        raise ListError("a dependency number must occur only once")


def _validate_related(entries: tuple[int, ...], number: int) -> None:
    if any(entry < 1 or entry == number for entry in entries):
        raise ListError("a related number must name another positive item")


def _validate_review_keys(keys: tuple[str, ...]) -> None:
    if len(set(keys)) != len(keys):
        raise ListError("a review key must occur only once")
    for key in keys:
        _line(key, "review key")


def _validate_ask(ask: Ask) -> None:
    if ASK_ID.fullmatch(ask.ask_id) is None or ask.kind not in AskKind:
        raise ListError("invalid List ask")
    _line(ask.what, "ask what")
    _line(ask.why, "ask why")
    _ = staff_id(ask.target, "ask target")
    for moment in (ask.opened, ask.closed):
        _validate_time(moment)
    if isinstance(ask.status, (AskGiven, GoRunning, GoResult)):
        if not ask.go_id or any(char.isspace() for char in ask.go_id):
            raise ListError("a grant needs a go id without spaces")
    if ask.kind is AskKind.APPROVAL:
        if ask.details is not NoGoDetails.APPROVAL or not isinstance(ask.status, (AskOpen, AskGiven, AskWithdrawnState)):
            raise ListError("an approval cannot have Go request fields")
    elif isinstance(ask.details, GoRequestDetails):
        _ = staff_id(ask.details.team, "Go team")
        _line(ask.details.stops, "Go stops")
        if len(ask.details.command) > 200:
            raise ListError("Go command must have at most 200 characters")
        if ask.details.command:
            _line(ask.details.command, "Go command")
    elif ask.details is not NoGoDetails.LEGACY:
        raise ListError("invalid Go request details")
    if isinstance(ask.status, GoResult):
        _line(ask.status.result, "Go result")
        _validate_time(ask.status.result_at)


def _validate_asks(asks: tuple[Ask, ...]) -> None:
    for ask in asks:
        _validate_ask(ask)
    if len({ask.ask_id for ask in asks}) != len(asks):
        raise ListError("an ask id must occur only once")


def _stored_ask(ask: Ask) -> dict[str, object]:
    fields: dict[str, object] = {
        "ask_id": ask.ask_id, "kind": ask.kind.value, "what": ask.what, "why": ask.why, "target": ask.target,
        "config": ask.config, "opened": ask.opened.isoformat(), "closed": _time_text(ask.closed), "go_id": ask.go_id,
    }
    if ask.withdrawn:
        fields["withdrawn"] = True
    if ask.kind is AskKind.GO:
        fields["state"] = ask.state.value
        if isinstance(ask.details, GoRequestDetails):
            fields.update(team=ask.details.team, stops=ask.details.stops, command=ask.details.command)
        if isinstance(ask.status, GoResult):
            fields.update(result=ask.status.result, result_at=ask.status.result_at.isoformat())
    return fields


_ASK_FIELDS: frozenset[str] = frozenset(("ask_id", "kind", "what", "why", "target", "config", "opened", "closed", "go_id"))


def _read_ask(value: object) -> Ask:
    fields = _json_fields(value)
    withdrawn = fields.get("withdrawn") is True
    expected = set(_ASK_FIELDS)
    if withdrawn:
        expected.add("withdrawn")
    explicit_state = "state" in fields
    if explicit_state:
        expected.add("state")
    if not expected <= fields.keys():
        raise ListError("invalid List ask")
    text = {name: _field_text(fields[name], name) for name in _ASK_FIELDS if name != "config"}
    if not isinstance(fields["config"], bool) or text["kind"] not in AskKind:
        raise ListError("invalid List ask")
    kind = AskKind(text["kind"])
    if explicit_state and kind is not AskKind.GO:
        raise ListError("an approval cannot have Go request fields")
    details: GoRequestDetails | NoGoDetails = NoGoDetails.APPROVAL if kind is AskKind.APPROVAL else NoGoDetails.LEGACY
    if explicit_state and {"team", "stops", "command"} & fields.keys():
        expected.update(("team", "stops"))
        if "command" in fields:
            expected.add("command")
        details = GoRequestDetails(staff.StaffId(_field_text(fields.get("team"), "team")),
                                   _field_text(fields.get("stops"), "stops"),
                                   _field_text(fields.get("command", ""), "command"))
    state = (GoState(_field_text(fields["state"], "state")) if explicit_state else
             GoState.WITHDRAWN if withdrawn else GoState.GIVEN if text["closed"] else GoState.OPEN)
    if state in (GoState.DONE, GoState.REFUSED):
        expected.update(("result", "result_at"))
    if (fields.keys() != expected or (withdrawn and state is not GoState.WITHDRAWN)
            or bool(text["closed"]) != (state is not GoState.OPEN)
            or bool(text["go_id"]) != (state in (GoState.GIVEN, GoState.RUNNING, GoState.DONE, GoState.REFUSED))):
        raise ListError("invalid List ask")
    status = _read_ask_status(state, text, fields)
    ask = Ask(text["ask_id"], kind, text["what"], text["why"], staff.StaffId(text["target"]),
              fields["config"], _required_time(text["opened"]), details, status)
    _validate_ask(ask)
    return ask


def _read_ask_status(state: GoState, text: dict[str, str], fields: dict[str, object]) -> AskStatus:
    if state is GoState.OPEN:
        return AskOpen()
    closed = _required_time(text["closed"])
    match state:
        case GoState.GIVEN:
            return AskGiven(closed, text["go_id"])
        case GoState.RUNNING:
            return GoRunning(closed, text["go_id"])
        case GoState.DONE | GoState.REFUSED:
            result = GoDone if state is GoState.DONE else GoRefused
            return result(closed, text["go_id"], _field_text(fields["result"], "result"),
                          _required_time(_field_text(fields["result_at"], "result_at")))
        case GoState.CLOSED_IN_TAB:
            return GoClosedInTab(closed)
        case GoState.CLOSED_NO:
            return GoClosedNo(closed)
        case GoState.WITHDRAWN:
            return AskWithdrawnState(closed)


def _read_asks(text: str) -> tuple[Ask, ...]:
    value = cast(object, json.loads(text))
    if not isinstance(value, list):
        raise ListError("asks must be a list")
    asks = tuple(_read_ask(entry) for entry in cast(list[object], value))
    _validate_asks(asks)
    return asks


def open_asks(item: ListItem) -> tuple[Ask, ...]:
    return tuple(ask for ask in item.asks if ask.is_open)


def _validate_item_text(item: ListItem) -> None:
    _line(item.title, "title")
    if item.needs_me_sentence:
        _line(item.needs_me_sentence, "Needs me sentence")
    if item.state is ItemState.CLOSED:
        _validate_closing_words(item.closing_words)
    if item.state is ItemState.DELIVERED and isinstance(item.report, ListReport):
        _line(item.next_step, "how to try the repair")
    for name, value in (("next_step", item.next_step), ("latest_status", item.latest_status),
                        ("evidence", item.evidence), ("done_when", item.done_when)):
        _ = _field_text(value, name)


def require_title_limit(title: str) -> None:
    """Check a title supplied for a new or changed item."""
    settings = conf.read_or_repository("the_list", missing_keys_from_repository=True)
    try:
        limit = settings.value("max_chars.title", conf.positive_whole, recover_invalid=False)
    except conf.Unusable as error:
        raise ListError(f"A title needs a valid max_chars.title in {settings.source}.") from error
    if len(title) > limit:
        raise ListError(f"A title has {len(title)} characters. The limit is {limit}. "
                        + "A title states the work to do. A Bug title states the fix. "
                        + "An Enhancement title states the new ability. Put results and details in the status.")


def _validate(item: ListItem) -> None:
    if item.number < 1:
        raise ListError("number must be positive")
    _validate_item_text(item)
    _ = staff_id(item.owner, "owner")
    _ = staff_id(item.producer, "producer")
    _validate_unit(item.unit)
    if item.state not in ItemState:
        raise ListError("invalid item state")
    if not item.marks.issubset(ItemMark):
        raise ListError("invalid item mark")
    if item.work_group:
        _line(item.work_group, "work group")
    _ = _start_delay(item.start_delay_hours)
    if item.state is ItemState.ANSWERED and not _is_question_type(item):
        raise ListError("Only a question can be Answered.")
    _ = _requester(item.requested_by)
    if item.item_type is not NoItemType.ABSENT:
        _ = _read_item_type(item.item_type)
    for moment in (item.opened, item.updated, item.unread_since, item.closed):
        _validate_time(moment)
    if not isinstance(item.parked_until, ParkUntilDelivered):
        _validate_time(item.parked_until)
    if isinstance(item.eta, EtaDescription) and item.eta.text in LegacyEtaWord:
        raise ListError("Use No ETA yet for the ETA.")
    _ = _read_eta(eta_text(item.eta), _eta_kind(item.eta))
    _ = next_check_value(next_check_text(item.next_check))
    if (item.state == ItemState.CLOSED) != isinstance(item.closed, datetime):
        raise ListError("only a Closed item must have a closed time")
    _validate_schedule(item.schedule)
    if item.state is ItemState.SCHEDULED and item.schedule is NoSchedule.UNSET:
        raise ListError("a schedule requires the Scheduled state and a start and words")
    if (item.state is not ItemState.SCHEDULED and item.schedule is not NoSchedule.UNSET
            and not (item.state is not ItemState.CLOSED and isinstance(item.schedule, ScheduledSeries)
                     and (item.schedule.finished_runs or item.run_deliveries))):
        raise ListError("a schedule requires the Scheduled state and a start and words")
    if item.schedule is not NoSchedule.UNSET and item.parked_until is not NoTimestamp.UNSET:
        raise ListError("a Scheduled item cannot be parked")
    if item.state is not ItemState.CLOSED and item.closing_words:
        raise ListError("only a Closed item can have closing words")
    _validate_dependencies(item.blocked_by, item.number)
    _validate_related(item.related_to, item.number)
    _validate_tags(item.tags)
    _validate_review_keys(item.reviews)
    _validate_asks(item.asks)
    if isinstance(item.report, ListReport):
        _line(item.report.evidence_key, "report evidence key")
        if item.report.original_evidence_key:
            _line(item.report.original_evidence_key, "original report evidence key")
        if not item.report.words.strip():
            raise ListError("a List report needs the original words")
        start = item.report.validation_log
        if isinstance(start, ValidationLogStart) and (
                item.report.kind is not ReportKind.VALIDATION or item.report.submission_scope
                or start.first_result_index < 0):
            raise ListError("invalid validation log position")
    _ = _field_text(item.description, "description")
    seen_runs: set[str] = set()
    seen_logs: set[int] = set()
    for delivery in item.run_deliveries:
        _validate_scheduled_run(delivery.run)
        _line(delivery.title, "scheduled run title")
        confirmation = delivery.confirmation
        if isinstance(confirmation, AwaitingConfirmation):
            _validate_time(confirmation.deadline)
        timeouts = (_TIMEOUT_NOTICES, _OLDER_TIMEOUT_NOTICES) if confirmation is RunResult.NOT_CONFIRMED else ((),)
        kinds = {notice.kind for notice in delivery.notices}
        if (len(delivery.notices) != len(kinds) or kinds not in [{*_START_NOTICES, *timeout} for timeout in timeouts]
                or not re.fullmatch("[a-f0-9]{32}", delivery.key)
                or delivery.key in seen_runs or delivery.log_index in seen_logs
                or not 0 <= delivery.log_index < len(item.log)
                or item.log[delivery.log_index].what != delivery.log_text()):
            raise ListError("invalid scheduled run delivery or log reference")
        owner = next(notice for notice in delivery.notices if notice.kind is RunNotice.OWNER_START)
        if (confirmation is AwaitingInstruction.OWNER and not owner.needs_check()
                or isinstance(confirmation, AwaitingConfirmation) and owner.needs_check()):
            raise ListError("invalid owner instruction state for confirmation")
        seen_runs.add(delivery.key)
        seen_logs.add(delivery.log_index)
    for change in item.log:
        if isinstance(change, ImageAnswerChange):
            if not change.what.strip() or change.source != _IMAGE_ANSWER_SOURCE:
                raise ListError("invalid image answer log")
        elif isinstance(change.what, str):
            _log_line(change.what, "log text")
        if isinstance(change.what, PageFeedback):
            _validate_page_source(change.source, origin=change.what.origin, action=change.what.action)
        elif isinstance(change.what, PageActivity):
            _validate_page_source(change.source)
        _validate_log_source(change.source)
        _validate_time(change.time)


def _dependencies(value: object) -> tuple[ItemDependency, ...]:
    if not isinstance(value, list):
        raise ListError("blocked_by must be a list")
    entries: list[ItemDependency] = []
    for row in cast(list[object], value):
        if not isinstance(row, list):
            raise ListError("invalid dependency")
        cells = cast(list[object], row)
        if len(cells) != 2 or type(cells[0]) is not int or not isinstance(cells[1], str):
            raise ListError("invalid dependency")
        entries.append(ItemDependency(cells[0], cells[1]))
    return tuple(entries)


def _related(value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ListError("related_to must be a list")
    entries = cast(list[object], value)
    if any(type(number) is not int for number in entries):
        raise ListError("related_to must contain item numbers")
    return tuple(cast(list[int], entries))


def _review_keys(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ListError("reviews must be a list of keys")
    entries = cast(list[object], value)
    if any(not isinstance(entry, str) for entry in entries):
        raise ListError("reviews must be a list of keys")
    return tuple(cast(list[str], entries))


def work_type(item: ListItem) -> bool:
    """Check if a producer gave the item a work type; then question rules do not apply."""
    return isinstance(item.item_type, ItemType) and item.item_type is not ItemType.QUESTION


def _recorded_item_type(item: ListItem) -> ItemType | NoItemType:
    """Read the type from the saved choice, report or native question."""
    if isinstance(item.item_type, ItemType):
        return item.item_type
    if isinstance(item.report, ListReport):
        return TYPE_BY_REPORT[item.report.kind]
    if item.question_kind is not NoQuestionItem.ORDINARY:
        return ItemType.QUESTION
    return NoItemType.ABSENT


def item_type(item: ListItem | ListSummary) -> ItemType | NoItemType:
    """Recognize a legacy Bug title when the record supplies no type."""
    if isinstance(item, ListSummary):
        return item.kind
    kind = _recorded_item_type(item)
    if (kind is NoItemType.ABSENT and item.keyless_question_kind is NoQuestionItem.ORDINARY
            and title_type(item.title) is ItemType.BUG):
        return ItemType.BUG
    return kind


def _is_question_type(item: ListItem) -> bool:
    return (item_type(item) is ItemType.QUESTION
            or not work_type(item) and item.keyless_question_kind is not NoQuestionItem.ORDINARY)


def title_type(title: str) -> ItemType | NoItemType:
    """Read a type from a title that starts with one, as in "Bug: the page is slow"."""
    word, colon, _ = title.partition(":")
    if not colon:
        return NoItemType.ABSENT
    return next((kind for kind in ItemType if kind.value.casefold() == word.strip().casefold()), NoItemType.ABSENT)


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


def _read_item_type(text: str) -> ItemType:
    if text not in ItemType:
        raise ListError(f"item_type must be one of {', '.join(kind.value for kind in ItemType)}")
    return ItemType(text)


def _check_tag_count(tags: tuple[Tag, ...]) -> None:
    """Item 941 caps the tags at max_tags. Only a save checks it, so an older record stays readable."""
    if not tags:
        return
    limit = conf.read("the_list").whole("max_tags")
    if len(tags) > limit:
        raise ListError(f"An item has at most {limit} tags. Remove a tag first.")


def _validate_tags(tags: tuple[Tag, ...]) -> None:
    if len(tags) != len(set(tags)):
        raise ListError("an item cannot have duplicate tags")


def _read_tags(value: object) -> tuple[Tag, ...]:
    if not isinstance(value, list):
        raise ListError("tags must be a list")
    # An older record can hold '#x' and 'x'. They are now one tag, so keep the first.
    tags = tuple(dict.fromkeys(Tag(_field_text(entry, "tag")) for entry in cast(list[object], value)))
    _validate_tags(tags)
    return tags


def _log_fields(fields: LogFields) -> dict[str, object]:
    values: dict[str, object] = dict(fields)
    if "schedule" in fields:
        values["schedule"] = _schedule_fields(fields["schedule"])
    if "producer" in fields:
        values["producer"] = staff_id(fields["producer"], "producer")
    if "eta" in fields:
        eta = fields["eta"]
        values["eta"] = {"value": eta_text(eta), "kind": _eta_kind(eta)}
    if "next_check" in fields:
        values["next_check"] = next_check_text(fields["next_check"])
    if "parked_until" in fields:
        values["parked_until"] = question_path.write_later(later_value(fields["parked_until"]))
    if "blocked_by" in fields:
        values["blocked_by"] = [(dependency.number, dependency.condition) for dependency in fields["blocked_by"]]
    if "marks" in fields:
        values["marks"] = ordered_marks(fields["marks"])
    return values


def _json_fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ListError("a log object must contain named fields")
    return cast(dict[str, object], value)


def _read_log_fields(raw: object, number: int, read_schedule: Callable[[object], Schedule]) -> LogFields:
    values: dict[str, object] = {}
    for field, value in _json_fields(raw).items():
        if field not in LogFields.__annotations__:
            raise ListError(f"unknown List log field: {field}")
        if field == "schedule":
            values[field] = read_schedule(value)
        elif field == "eta":
            eta = _json_fields(value)
            text, kind = eta.get("value"), eta.get("kind")
            if not isinstance(text, str) or not isinstance(kind, str):
                raise ListError("invalid log ETA")
            if text in LegacyEtaWord and kind == "time or status":
                values[field] = LegacyEtaWord(text)
            elif text in LegacyEtaWord and kind == "text":
                values[field] = EtaDescription(text)
            else:
                values[field] = _read_eta(text, kind)
        elif field == "blocked_by":
            dependencies = _dependencies(value)
            _validate_dependencies(dependencies, number)
            values[field] = dependencies
        elif field == "related_to":
            related = _related(value)
            _validate_related(related, number)
            values[field] = related
        elif field == "start_delay_hours":
            values[field] = _start_delay(value)
        elif field == "marks":
            values[field] = _read_marks(value)
        else:
            text = _field_text(value, field)
            match field:
                case "owner":
                    identity = staff_id(text, field)
                    values[field] = UnassignedOwner(text) if text in UnassignedOwner else identity
                case "producer":
                    values[field] = staff_id(text, field)
                case "state":
                    values[field] = _stored_state(text)
                case "item_type":
                    values[field] = _read_item_type(text)
                case "requested_by":
                    values[field] = _requester(text)
                case "next_check":
                    values[field] = next_check_value(text)
                case "parked_until":
                    values[field] = parking_value(text)
                case _:
                    if field == "title" or field in ("needs_me_sentence", "work_group") and text:
                        _line(text, field)
                    elif field == "unit":
                        _validate_unit(text)
                    elif field == "closing_words":
                        _validate_closing_words(text)
                    elif field == "closer_name":
                        _line(text, field)
                    values[field] = text
    return cast(LogFields, cast(object, values))


_LEGACY_CONSTRUCTORS: dict[str, Callable[..., object]] = {
    "EtaDescription": EtaDescription, "EtaRange": EtaRange, "CheckCondition": CheckCondition,
    "ItemDependency": ItemDependency, "datetime.datetime": datetime, "datetime.timedelta": timedelta,
    "datetime.timezone": timezone, "zoneinfo.ZoneInfo": ZoneInfo,
}
_LEGACY_FIELD = re.compile(r"([a-z_]+): ")


def _legacy_repr(node: ast.expr) -> object:
    if isinstance(node, ast.Tuple):
        return tuple(_legacy_repr(value) for value in node.elts)
    if isinstance(node, ast.Attribute) and ast.unparse(node) == "datetime.timezone.utc":
        return UTC
    if isinstance(node, ast.Call):
        constructor = _LEGACY_CONSTRUCTORS[ast.unparse(node.func)]
        kwargs: dict[str, object] = {}
        for keyword in node.keywords:
            if keyword.arg is None or keyword.arg in kwargs:
                raise ListError("invalid arguments in old List log")
            kwargs[keyword.arg] = _legacy_repr(keyword.value)
        return constructor(*(_legacy_repr(arg) for arg in node.args), **kwargs)
    return cast(object, ast.literal_eval(node))


def _legacy_log_field(field: str, text: str) -> object:
    if field == "eta":
        if text in LegacyEtaWord:
            return _log_fields({"eta": LegacyEtaWord(text)})["eta"]
        if text.startswith(("EtaRange(", "EtaDescription(")):
            eta = _legacy_repr(ast.parse(text, mode="eval").body)
            if isinstance(eta, (EtaRange, EtaDescription)):
                return _log_fields({"eta": eta})["eta"]
            raise ListError("invalid ETA in old List log")
        candidate = text.replace(" ", "T", 1)
        eta = eta_value(candidate if ISO_TIME.fullmatch(candidate) else text)
        return _log_fields({"eta": eta})["eta"]
    if field == "next_check":
        if text.startswith("CheckCondition("):
            check = _legacy_repr(ast.parse(text, mode="eval").body)
            if isinstance(check, CheckCondition):
                return check.text
            raise ListError("invalid next check in old List log")
        candidate = text.replace(" ", "T", 1)
        return candidate if ISO_TIME.fullmatch(candidate) else text
    if field in ("blocked_by", "related_to"):
        value = _legacy_repr(ast.parse(text, mode="eval").body)
        if isinstance(value, tuple):
            parts = cast(tuple[object, ...], value)
            if field == "related_to":
                return list(parts)
            if all(isinstance(part, ItemDependency) for part in parts):
                return [[part.number, part.condition] for part in parts if isinstance(part, ItemDependency)]
        raise ListError("invalid item links in old List log")
    return text


def _read_legacy_note(note: str, source: str, number: int, read_schedule: Callable[[object], Schedule]) -> LogContent:
    if source == _CHANGE_VERDICT_SOURCE:
        if note.startswith(_CHANGE_VERDICT_NOTE):
            key, separator, words = note.removeprefix(_CHANGE_VERDICT_NOTE).partition(": ")
            if separator:
                return ChangeVerdict(key, words)
        elif note.startswith(_CHANGE_VERDICT_MULTILINE_NOTE):
            key, separator, encoded = note.removeprefix(_CHANGE_VERDICT_MULTILINE_NOTE).partition(": ")
            if separator:
                with suppress(ValueError):
                    words = cast(object, json.loads(encoded))
                    if isinstance(words, str):
                        return ChangeVerdict(key, words)
    action, _, fields = note.partition(" ")
    try:
        if is_page_source(source) and note.startswith((_LEGACY_FEEDBACK, _LEGACY_RECEIPT)):
            receipt = note.startswith(_LEGACY_RECEIPT)
            prefix = _LEGACY_RECEIPT if receipt else _LEGACY_FEEDBACK
            activity = _json_fields(cast(object, json.loads(note.removeprefix(prefix))))
            if not receipt:
                _ = activity.setdefault("action", "tell")
            return _read_page_activity(activity, source, receipt=receipt)
        if note.startswith("Parked until "):
            date = note.removeprefix("Parked until ")
            until = NoTimestamp.UNSET if date == "not parked" else _required_time(date)
            return LegacyFieldChange("Parked", {"parked_until": until}, note)
        if action == "Closed:" and fields.strip():
            return LegacyFieldChange("Closed", {"closing_words": fields}, note)
    except ValueError:
        return note
    if action not in ("Added;", "Updated"):
        return note
    decoder = json.JSONDecoder()
    values: dict[str, object] = {}
    offset = 0
    try:
        while True:
            match = _LEGACY_FIELD.match(fields, offset)
            if match is None:
                return note
            field = match[1]
            text, end = cast(tuple[object, int], decoder.raw_decode(fields, match.end()))
            if not isinstance(text, str) or field in values:
                return note
            values[field] = _legacy_log_field(field, text)
            if end == len(fields):
                return LegacyFieldChange("Added" if action == "Added;" else "Updated", _read_log_fields(values, number, read_schedule), note)
            if not fields.startswith("; ", end):
                return note
            offset = end + 2
    except (AttributeError, KeyError, OverflowError, RecursionError, SyntaxError, TypeError, ValueError):
        return note


def request_id(value: object) -> str:
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise ListError("enter a request ID without spaces")
    return value


def _question_id(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"Q[1-9][0-9]*", value) is None:
        raise ListError("invalid List question ID")
    return value


def request_fields(request: PageRequest) -> dict[str, str]:
    fields = {"request": request_id(request.request), "action": request.action, "words": request.words, "form_words": request.form_words}
    if request.parked_until is not NoTimestamp.UNSET:
        fields["parked_until"] = question_path.write_later(later_value(request.parked_until))
    return fields


def _log_content(content: LogContent) -> dict[str, object]:
    if isinstance(content, ChangeVerdict):
        if "\n" in content.words or "\r" in content.words:
            words = json.dumps(content.words, ensure_ascii=False)
            return {"note": f"{_CHANGE_VERDICT_MULTILINE_NOTE}{content.evidence_key}: {words}"}
        return {"note": f"{_CHANGE_VERDICT_NOTE}{content.evidence_key}: {content.words}"}
    if isinstance(content, str):
        return {"note": content}
    if isinstance(content, LegacyFieldChange):
        return {"note": content.note}
    if isinstance(content, PageParkingChange):
        return {"action": content.action, "fields": _log_fields(content.fields), "request": request_id(content.request)}
    if isinstance(content, OwnerUpdateChange):
        return {"action": content.action, "fields": _log_fields(content.fields), "owner_update": True}
    if isinstance(content, FieldChange):
        return {"action": content.action, "fields": _log_fields(content.fields)}
    if isinstance(content, TagsChanged):
        tags = ", ".join(tag.text for tag in content.tags) or _EMPTY_TAG_LIST_TEXT
        return {"note": _TAG_CHANGE_NOTE + tags}
    if isinstance(content, QuestionAnswered):
        return {"action": "Answered", "question_id": _question_id(content.question_id)}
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
    if isinstance(content, AskOpened):
        return {"action": "Ask opened", "ask": _stored_ask(content.ask)}
    if isinstance(content, AskWithdrawn):
        return {"action": "Ask withdrawn", "ask": _stored_ask(content.ask), "reason": content.reason}
    if isinstance(content, GoGiven):
        return {"action": "Go given", "ask": _stored_ask(content.ask)}
    if isinstance(content, GoStateChanged):
        return {"action": "Go state changed", "ask": _stored_ask(content.ask)}
    if isinstance(content, GoNotDelivered):
        return {"action": "Go not delivered", "ask": _stored_ask(content.ask), "recipient": content.recipient}
    if isinstance(content, PageFeedback):
        fields: dict[str, object] = {**request_fields(content.key())}
        fields.update(state=content.state, alerted_to=content.alerted_to)
        if isinstance(content.read_update, UnreadUpdate):
            fields["read_update"] = content.read_update.fingerprint
        if content.recipient is not LegacyFeedbackRecipient.KEEPER:
            fields["recipient"] = staff_id(content.recipient, "feedback recipient")
        if content.additional_recipient is not NoAdditionalRecipient.ABSENT:
            fields["additional_recipient"] = staff_id(content.additional_recipient, "additional feedback recipient")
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
        return {"receipt": {**request_fields(content.request), "question_id": _question_id(content.question_id),
                            **({"followup": True} if content.followup else {})}}
    if isinstance(content, UnparkNoChangeReceipt):
        return {"receipt": {**request_fields(content.request), "unpark_no_change": content.reason.value}}
    return {"receipt": request_fields(content)}


def _read_field_change(action: Literal["Added", "Updated", "Parked", "Closed"], raw: object, number: int,
                       read_schedule: Callable[[object], Schedule]) -> FieldChange:
    fields = _read_log_fields(raw, number, read_schedule)
    keys = fields.keys() - {"marks", "needs_me_sentence"} if action in ("Parked", "Closed") else fields.keys()
    item_fields = ItemFieldChanges.__annotations__.keys() | {"state", "eta"}
    match action:
        case "Added":
            valid = {"title", "owner", "producer", "state", "eta", "next_step", "latest_status"} <= fields.keys()
            valid = valid and fields.keys() <= item_fields
        case "Updated":
            allowed = item_fields | ({"parked_until"} if "schedule" in fields else set[str]())
            valid = bool(fields) and fields.keys() <= allowed
        case "Parked":
            valid = keys in ({"parked_until"}, {"parked_until", "schedule", "state"})
        case "Closed":
            # Works on a Delivered report also writes the fixed Done status.
            keys -= {"closer_name"}
            valid = keys in ({"closing_words"}, {"closing_words", "schedule"},
                             {"closing_words", "latest_status", "next_step"})
    if not valid:
        raise ListError(f"invalid fields in a {action} log entry")
    return FieldChange(action, fields)


def _read_tag_note(note: str) -> TagsChanged | str:
    text = note.removeprefix(_TAG_CHANGE_NOTE)
    if text == _EMPTY_TAG_LIST_TEXT:
        return TagsChanged(())
    try:
        tags = _read_tags(text.split(", "))
    except ListError:
        return note
    bare = ", ".join(part.removeprefix("#") for part in text.split(", "))
    return TagsChanged(tags) if bare == ", ".join(tag.text for tag in tags) else note


def _read_log_line(line: str, number: int, read_schedule: Callable[[object], Schedule]) -> ItemChange:
    if line.startswith("- {"):
        fields = _json_fields(cast(object, json.loads(line[2:])))
        time, source = fields.pop("time"), fields.pop("source")
        has_seen_update = "seen_update" in fields
        seen_update = fields.pop("seen_update", "")
        if not isinstance(time, str) or not isinstance(source, str):
            raise ListError("invalid log time or source")
        content: LogContent
        match fields:
            case {"note": str(note)} if len(fields) == 1 and note.startswith(_TAG_CHANGE_NOTE):
                content = _read_tag_note(note)
            case {"note": str(note)} if len(fields) == 1:
                content = _read_legacy_note(note, source, number, read_schedule)
            case {"note": str(note), "image_answer": {"key": str(key), "producer": str(producer)}} if len(fields) == 2 and not has_seen_update:
                return ImageAnswerChange(_required_time(time), note, source, request_id(key),
                                          staff_id(producer, "image answer producer"))
            case {"action": "Parked", "fields": values, "request": request} if len(fields) == 3:
                parking = _read_field_change("Parked", values, number, read_schedule)
                content = PageParkingChange("Parked", parking.fields, request_id(request))
            case {"action": "Updated", "fields": values, "owner_update": True} if len(fields) == 3:
                update = _read_field_change("Updated", values, number, read_schedule)
                content = OwnerUpdateChange("Updated", update.fields)
            case {"action": action, "fields": values} if len(fields) == 2 and action in ("Added", "Updated", "Parked", "Closed"):
                content = _read_field_change(action, values, number, read_schedule)
            case {"action": "Answered", "question_id": question_id} if len(fields) == 2:
                content = QuestionAnswered(_question_id(question_id))
            case {"action": "Does not work", "evidence_key": str(key), "words": str(words)} if len(fields) == 3:
                content = ChangeVerdict(key, words)
            case {"action": "Returned answer", "source_key": str(key), "exchange_id": str(exchange_id),
                  "words": str(words)} if len(fields) == 4:
                _log_line(key, "exchange source key")
                _log_line(exchange_id, "exchange ID")
                content = ReturnedAnswer(ReturnedAnswerId(key, exchange_id), words)
            case {"action": "Question closed with item", "question": value} if len(fields) == 2:
                question = question_record.read(value)
                if question.answer is not None:
                    raise ListError("a question closed with the item has no answer")
                content = QuestionClosed(question)
            case {"action": "Marked read"} if len(fields) == 1:
                content = MarkedRead()
            case {"action": "Marked read", "first_unseen": first} if len(fields) == 2 and type(first) is int and first >= 0:
                content = MarkedReadKeepingUpdates(first_unseen=first)
            case {"action": "Marked read", "first_unseen": first, "through": str(through)} if (
                    len(fields) == 3 and type(first) is int and first >= 0):
                content = MarkedReadKeepingUpdates(first_unseen=first, through=_required_time(through))
            case {"action": "Marked read", "through": str(through)} if len(fields) == 2:
                content = MarkedRead(_required_time(through))
            case {"action": "Reopened"} if len(fields) == 1:
                content = Reopened()
            case {"action": "Unparked", "delivered_change": str(key)} if len(fields) == 2:
                _line(key, "review key")
                content = UnparkedForDelivery(LinkedChangeDelivered(key))
            case {"action": "Unparked", "delivered_item": True} if len(fields) == 2:
                content = UnparkedForDelivery(ItemDelivered.RECORDED)
            case {"action": "Unparked"} if len(fields) == 1:
                content = Unparked()
            case {"action": action, "keys": values} if len(fields) == 2 and action in ("Linked reviews", "Unlinked reviews"):
                keys = _review_keys(values)
                _validate_review_keys(keys)
                if not keys:
                    raise ListError("a review link event must name a review key")
                content = ReviewLinksChanged(action, keys)
            case {"action": "Removed Evidence copy", "copy": copy} if len(fields) == 2 and copy in ("checkins.json", "the List row"):
                content = EvidenceCopyRemoved(copy)
            case {"action": "Ask opened", "ask": value} if len(fields) == 2:
                ask = _read_ask(value)
                if not ask.is_open:
                    raise ListError("an opened ask has no close time")
                content = AskOpened(ask)
            case {"action": "Ask withdrawn", "ask": value, "reason": str(reason)} if len(fields) == 3:
                ask = _read_ask(value)
                if not ask.withdrawn:
                    raise ListError("an ask withdrawal needs a withdrawn ask")
                _line(reason, "withdrawal reason")
                content = AskWithdrawn(ask, reason)
            case {"action": "Go given", "ask": value} if len(fields) == 2:
                ask = _read_ask(value)
                if not ask.go_id:
                    raise ListError("a Go needs a closed ask with a go id")
                content = GoGiven(ask)
            case {"action": "Go state changed", "ask": value} if len(fields) == 2:
                ask = _read_ask(value)
                if ask.kind is not AskKind.GO or ask.state in (GoState.GIVEN, GoState.WITHDRAWN):
                    raise ListError("invalid Go state change")
                content = GoStateChanged(ask)
            case {"action": "Go not delivered", "ask": value, "recipient": str(recipient)} if len(fields) == 3:
                ask = _read_ask(value)
                _ = staff_id(recipient, "Go recipient")
                if not ask.go_id:
                    raise ListError("an undelivered Go needs a closed ask with a go id")
                content = GoNotDelivered(ask, staff.StaffId(recipient))
            case {"feedback": feedback} if len(fields) == 1:
                content = _read_page_activity(_json_fields(feedback), source, receipt=False)
            case {"receipt": receipt} if len(fields) == 1:
                content = _read_page_activity(_json_fields(receipt), source, receipt=True)
            case _:
                raise ListError("invalid List log entry")
        moment = _required_time(time)
        if has_seen_update:
            if not isinstance(seen_update, str) or not re.fullmatch(r"(?:[a-f0-9]{64})?", seen_update):
                raise ListError("invalid Question update before an ask or park")
            return QuestionAskOrParkChange(moment, content, source,
                                            UnreadUpdate(seen_update) if seen_update else NoUnreadUpdate.ABSENT)
        return ItemChange(moment, content, source)
    if not line.startswith("- "):
        raise ListError("invalid log line")
    dated, source = line[2:].rsplit(" — ", 1)
    date, clock, note = dated.split(" ", 2)
    return ItemChange(_required_time(date + "T" + clock), _read_legacy_note(note, source, number, read_schedule), source)


@dataclass(frozen=True)
class _DecodedItem:
    """An item with the saved text and the user zone that it was decoded in."""
    text: str
    zone: ZoneInfo
    item: ListItem


# The process keeps each item it reads, so a page read decodes only the files that changed.
_decoded_items: dict[Path, _DecodedItem] = {}


class _AllowanceRead:
    """Note when a legacy repeat takes its run allowance from the settings."""

    def __init__(self) -> None:
        self.read: bool = False

    def __call__(self) -> int:
        self.read = True
        return series_run_limit()


def _kept_zone() -> ZoneInfo | None:
    """The user zone that a kept item needs, or None when the setting cannot be read.

    Only some items read the zone, so an unreadable setting stops the keeping and not the read.
    A decode that reads the zone gives the warning, so this read gives none.
    """
    with conf.diagnostics(report=False):
        try:
            return user_zone()
        except ValueError:
            return None


def load(keeper: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> ListItem:
    return _load(_store(keeper), identity, _kept_zone(), sources=sources)


def _load(store: record_store.NumberedRecords, identity: str, zone: ZoneInfo | None, *,
          sources: list[Path] | None = None) -> ListItem:
    """Decode a saved item again only when its text or the user zone changed."""
    path = store.path(identity)
    text = store.text(identity, sources=sources, path=path)
    return _decode_saved_item(store, identity, path, text, zone)


def _decode_saved_item(store: record_store.NumberedRecords, identity: str, path: Path, text: str,
                       zone: ZoneInfo | None) -> ListItem:
    kept = _decoded_items.get(path)
    if zone is not None and kept is not None and kept.text == text and kept.zone == zone:
        return kept.item
    fields, body = store.parse_text(identity, text)
    allowance = _AllowanceRead()
    item = _read_item(store, identity, fields, body, allowance=allowance)
    # The settings can change the allowance with no change to the text, so that item is not kept.
    if zone is not None and not allowance.read:
        _decoded_items[path] = _DecodedItem(text, zone, item)
    return item


def _read_report(value: str, review_key: str = "") -> ListReport | NoListReport:
    if not value:
        return NoListReport.ABSENT
    data = cast(object, json.loads(value))
    match data:
        case [str(kind), str(key), str(words)]:
            report = ListReport(ReportKind(kind), key, words)
        case [str(kind), str(key), str(words), str(scope)] if scope:
            report = ListReport(ReportKind(kind), key, words, scope)
        case [ReportKind.VALIDATION, str(key), str(words), int(index)] if type(index) is int:
            report = ListReport(ReportKind.VALIDATION, key, words, validation_log=ValidationLogStart(index))
        case _:
            raise ListError("invalid List report")
    if review_key and review_key != report.evidence_key:
        _line(review_key, "report evidence key")
        _line(report.evidence_key, "original report evidence key")
        return replace(report, evidence_key=review_key, original_evidence_key=report.evidence_key)
    _line(report.evidence_key, "report evidence key")
    return report


def _stored_report(report: ListReport) -> str:
    values: tuple[str | int, ...] = (report.kind, report.original_evidence_key or report.evidence_key, report.words)
    if isinstance(report.validation_log, ValidationLogStart):
        values += (report.validation_log.first_result_index,)
    elif report.submission_scope:
        values += (report.submission_scope,)
    return json.dumps(values, ensure_ascii=False)


def _read_native_question(fields: dict[str, str], exchanges: tuple[list_exchange.FiledExchange, ...]
                          ) -> NativeQuestionItem | NoQuestionItem:
    if "question_kind" not in fields:
        if "question_source_key" in fields:
            raise ListError("A question source needs a question kind.")
        return NoQuestionItem.ORDINARY
    origin = NativeQuestionItem(QuestionItemKind(fields["question_kind"]), fields["question_source_key"])
    if not any(exchange.source_key == origin.source_key and native_question_kind(exchange) is origin.kind
               for exchange in exchanges):
        raise ListError("The saved question source does not match a filed exchange.")
    return origin


def _read_legacy_reply_marks(text: str) -> frozenset[UnreadAnswerId]:
    raw = cast(object, json.loads(text))
    if not isinstance(raw, list):
        raise ListError("Invalid legacy reply marks.")
    marks: set[UnreadAnswerId] = set()
    for value in cast(list[object], raw):
        match value:
            case str(question) if question:
                marks.add(question)
            case [str(source), str(exchange)] if source and exchange:
                marks.add(ReturnedAnswerId(source, exchange))
            case _:
                raise ListError("Invalid legacy reply mark.")
    return frozenset(marks)


def _write_legacy_reply_marks(marks: frozenset[UnreadAnswerId]) -> str:
    questions = sorted(mark for mark in marks if isinstance(mark, str))
    exchanges = sorted((mark.source_key, mark.exchange_id) for mark in marks if isinstance(mark, ReturnedAnswerId))
    return json.dumps([*questions, *exchanges], ensure_ascii=False)


_NEXT_STEP_SECTION = "## Next step\n\n"
_ITEM_SECTIONS = (("next_step", "Latest status"), ("latest_status", "Evidence"),
                  ("evidence", "Done when"), ("done_when", "Log"))


def _item_sections(fields: dict[str, str], body: str) -> tuple[list[str], str]:
    if not body.startswith(_NEXT_STEP_SECTION):
        raise ListError("missing Next step section")
    body = body[len(_NEXT_STEP_SECTION):]
    texts: list[str] = []
    for key, name in _ITEM_SECTIONS:
        text, body = record_store.split_section(body, int(fields[key + "_length"]), name)
        texts.append(text)
    return texts, body


def _decode_item(store: record_store.NumberedRecords, fields: dict[str, str], body: str,
                 exchanges: tuple[list_exchange.FiledExchange, ...],
                 origin: NativeQuestionItem | NoQuestionItem, *,
                 keyless_kind: QuestionItemKind | NoQuestionItem = NoQuestionItem.ORDINARY,
                 allowance: Callable[[], int] | None = None) -> ListItem:
    texts, body = _item_sections(fields, body)
    log_lines = body.removesuffix("\n").split("\n") if body else []
    number = int(fields["number"])
    legacy_allowance = cache(series_run_limit if allowance is None else allowance)
    schedule = _read_schedule(cast(object, json.loads(fields.get("schedule", "null"))), legacy_allowance)

    def read_log_schedule(raw: object) -> Schedule:
        return _read_schedule(raw, lambda: schedule.run_allowance if isinstance(schedule, ScheduledSeries) else legacy_allowance())

    changes = tuple(_read_log_line(line.removesuffix("\r"), number, read_log_schedule) for line in log_lines)
    for index, entry in enumerate(changes):
        if isinstance(entry, QuestionAskOrParkChange) and not _ask_or_park_change(changes, index):
            raise ListError("only a Question ask or park can record a previous update")
        if isinstance(entry.what, MarkedReadKeepingUpdates):
            first = entry.what.first_unseen
            if not (0 <= first < index and _ask_or_park_change(changes, first)):
                raise ListError("a kept Question update must point to an earlier ask or park")
    tags = (_read_tags(cast(object, json.loads(fields["tags"]))) if "tags" in fields
            else next((event.tags for change in reversed(changes) if isinstance(event := change.what, TagsChanged)), ()))
    closed, closing_words = time_value(fields["closed"]), fields["closing_words"]
    if fields["state"] == _LEGACY_DONE:
        closed, closing_words = time_value(fields["updated"]), _LEGACY_DONE
    stored_state = _stored_state(fields["state"])
    eta, eta_kind = fields["eta"], fields["eta_kind"]
    retired_eta = (RetiredEta(LegacyEtaWord(eta), "text" if eta_kind == "text" else "time or status")
                   if eta in LegacyEtaWord else NoRetiredEta.ABSENT)
    item = ListItem(number, fields["title"],
                    UnassignedOwner(fields["owner"]) if fields["owner"] in UnassignedOwner else staff.StaffId(fields["owner"]),
                    staff.StaffId(fields.get("producer", store.owner)),
                    fields["unit"], stored_state if isinstance(stored_state, ItemState) else ItemState.WORKING,
                    next_check_value(fields["next_check"]),
                    _read_eta(eta, eta_kind),
                    time_value(fields["unread_since"]), parking_value(fields["parked_until"]),
                    _dependencies(cast(object, json.loads(fields["blocked_by"]))),
                    _related(cast(object, json.loads(fields["related_to"]))), _requester(fields["requested_by"]),
                    time_value(fields["opened"]), time_value(fields["updated"]), closed,
                    closing_words, texts[0], texts[1], texts[2], texts[3], changes,
                    _review_keys(cast(object, json.loads(fields.get("reviews", "[]")))),
                    delivery_state.read_list_questions(fields.get("questions", "[]")), schedule,
                    _read_run_deliveries(fields), list_draft.read_list_draft(fields),
                    _read_asks(fields.get("asks", "[]")),
                    _read_report(fields.get("report", ""), fields.get("report_review_key", "")),
                    exchanges, origin, _read_legacy_reply_marks(fields.get("legacy_read_replies", "[]")), tags=tags,
                    item_type=_read_item_type(fields["item_type"]) if "item_type" in fields else NoItemType.ABSENT,
                    needs_me_sentence=fields.get("needs_me_sentence", ""), description=fields.get("description", ""),
                    work_group=fields.get("work_group", ""),
                    start_delay_hours=_start_delay(int(fields.get("start_delay_hours", "0"))),
                    keyless_question_kind=keyless_kind,
                    marks=_read_marks(cast(object, json.loads(fields.get("marks", "[]")))),
                    retired_eta=retired_eta, eta_move_request=EtaMoveRequest(fields.get("eta_move_request", "")),
                    closed_by=fields.get("closed_by", ""),
                    conversation=list_exchange.decode_conversation(fields.get("conversation", "")))
    return _project_wait_state(_project_conversation_questions(item), stored_state)


def _project_wait_state(item: ListItem, state: ItemState | LegacyWaitState) -> ListItem:
    if isinstance(state, LegacyWaitState):
        marks = item.marks | {ItemMark(state.value)}
    elif state is ItemState.ANSWERED and not _is_question_type(item):
        has_reply_log = any(isinstance(entry.what, (QuestionAnswered, ReturnedAnswer)) for entry in item.log)
        unread = bool(unread_answer_ids(item)) if has_reply_log else isinstance(item.unread_since, datetime)
        marks = item.marks | {ItemMark.NEW_ANSWER} if unread else item.marks
    else:
        return item
    return _with_marks(replace(item, state=_previous_work_state(reversed(item.log))), marks)


def _previous_work_state(log: Iterable[ItemChange]) -> ItemState:
    for entry in log:
        event = entry.what
        if isinstance(event, Reopened) or event == "Reopened":
            return ItemState.NEW
        if isinstance(event, FieldChange):
            previous = event.fields.get("state")
            if previous in MARKABLE_STATES and isinstance(previous, ItemState):
                return previous
            if event.action == "Closed" or previous in (ItemState.DELIVERED, ItemState.SCHEDULED, ItemState.CLOSED):
                break
    return ItemState.WORKING


def _checked_item(identity: str, item: ListItem) -> ListItem:
    if item.id != identity or not item.log:
        raise ListError("the item number must match its path and the log must not be empty")
    _validate(item)
    return item


def _read_item(store: record_store.NumberedRecords, identity: str, fields: dict[str, str], body: str, *,
               allowance: Callable[[], int] | None = None) -> ListItem:
    try:
        if "question_kind" in fields and "question_source_key" not in fields:
            return _read_keyless_question(store, identity, fields, body, allowance=allowance).item
        exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
        origin = _read_native_question(fields, exchanges)
        return _checked_item(identity, _decode_item(store, fields, body, exchanges, origin, allowance=allowance))
    except (ValueError, KeyError, TypeError) as error:
        raise store.invalid(identity, error) from None


def _require_active_producers(producers: Iterable[staff.StaffId], record: staff.StaffSnapshot) -> None:
    for identity in dict.fromkeys(producers):
        producer = record.by_id(identity)
        if producer is None or base_kind(producer.kind) != "producer":
            raise UnavailableListProducer(f"{identity}: {_NO_CURRENT_PRODUCER_ROW}")
        if producer.awaits_legacy_removal:
            raise RetiredListProducer(f"{producer.name}: retired producer. Choose an active producer.")


def _stored_log_line(entry: ItemChange) -> str:
    if isinstance(entry.what, str) and entry.what.startswith(_TAG_CHANGE_NOTE):
        return f"- {entry.time.isoformat(' ')} {entry.what} — {entry.source}"
    fields = _log_content(entry.what)
    if isinstance(entry, ImageAnswerChange):
        fields["image_answer"] = {"key": entry.key, "producer": entry.producer}
    if isinstance(entry, QuestionAskOrParkChange):
        seen = entry.seen_update
        fields["seen_update"] = seen.fingerprint if isinstance(seen, UnreadUpdate) else seen.value
    return "- " + json.dumps({"time": entry.time.isoformat(), "source": entry.source, **fields},
                              ensure_ascii=False)


def _goal_status(item: ListItem) -> goal.ItemStatus:
    shown_eta = working_eta(item.eta) if item.state is ItemState.WORKING else item.eta
    eta = "none recorded" if shown_eta is EtaStatus.NOT_ASKED else eta_text(shown_eta)
    return goal.ItemStatus(item.title, _state_with_marks(item), "—" if ItemMark.PAUSED in item.marks else eta)


def _state_with_marks(item: ListItem) -> str:
    return " · ".join((item.state.value, *ordered_marks(item.marks)))


def _item_record(item: ListItem) -> record_store.RecordText:
    _validate(item)
    _check_tag_count(item.tags)
    return _item_text(item)


def _item_text(item: ListItem) -> record_store.RecordText:
    fields = {"id": item.id, "number": str(item.number), "title": item.title,
              "owner": item.owner, "producer": item.producer, "unit": item.unit, "state": item.state.value,
              "next_check": next_check_text(item.next_check), "eta": eta_text(item.eta),
              "eta_kind": _eta_kind(item.eta),
              "unread_since": _time_text(item.unread_since),
              "parked_until": question_path.write_later(later_value(item.parked_until)),
              "blocked_by": json.dumps([(entry.number, entry.condition) for entry in item.blocked_by], ensure_ascii=False),
              "related_to": json.dumps(item.related_to), "reviews": json.dumps(item.reviews),
              "tags": json.dumps([tag.text for tag in item.tags], ensure_ascii=False),
              "marks": json.dumps(ordered_marks(item.marks)),
              "requested_by": item.requested_by,
              "opened": _time_text(item.opened), "updated": _time_text(item.updated),
              "closed": _time_text(item.closed), "closing_words": item.closing_words}
    if item.closed_by:
        fields["closed_by"] = item.closed_by
    if item.eta is EtaStatus.NO_ETA_YET and isinstance(retired := item.retired_eta, RetiredEta):
        fields.update(eta=retired.word, eta_kind=retired.kind)
    if item.eta_move_request is not EtaMoveRequest.ABSENT:
        fields["eta_move_request"] = item.eta_move_request
    if item.schedule is not NoSchedule.UNSET:
        fields["schedule"] = json.dumps(_schedule_fields(item.schedule), ensure_ascii=False)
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
    body = "## Next step\n\n" + item.next_step
    log = "\n".join(_stored_log_line(entry) for entry in item.log)
    for key, text, heading, following in (("next_step", item.next_step, "Latest status", item.latest_status),
                                          ("latest_status", item.latest_status, "Evidence", item.evidence),
                                          ("evidence", item.evidence, "Done when", item.done_when),
                                          ("done_when", item.done_when, "Log", log)):
        fields[key + "_length"] = str(len(text))
        body += record_store.section(heading) + following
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
                with write.store.locked():
                    current = _list_record_bytes(path)
                    if current == write.original:
                        continue
                    if current != write.saved:
                        if current is None:
                            continue
                    elif write.original is None:
                        path.unlink()
                        sync_folder(path.parent)
                        continue
                    else:
                        write_bytes_atomic(path, write.original)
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
    before = _folder_stamp(store.folder())
    _publish_item(store, item, _item_record(item), previous_producer=previous_producer)
    _record_handoffs(store.owner, item, before)


def _publish_item(store: record_store.NumberedRecords, item: ListItem, text: record_store.RecordText, *,
                  previous_producer: staff.StaffId | None = None) -> None:
    store.record_list_publication()
    with goal.list_item_change(store.owner, item.id, item.producer, _goal_status(item), previous_producer,
                               same_item=_same_list_item):
        writes = _publication_writes.get()
        if writes is None:
            _write_projected_list_item(store, item.id, text.fields, text.body)
        else:
            path = store.path(item.id)
            original = _list_record_bytes(path)
            original_fields = store.parse_text(item.id, original.decode()).fields if original is not None else {}
            original_reviews = _review_keys(cast(object, json.loads(original_fields.get("reviews", "[]"))))
            added_reviews = tuple(key for key in item.reviews if key not in original_reviews)
            try:
                _write_projected_list_item(store, item.id, text.fields, text.body)
            finally:
                if added_reviews:
                    writes.append(_PublishedListWrite(store, path, original, _list_record_bytes(path), added_reviews))


def records(keeper: staff.StaffId, *, include_closed: bool = False,
            sources: list[Path] | None = None,
            on_read_error: Callable[[Path, Exception], None] | None = None,
            only_items: frozenset[str] | AllItems = AllItems.INCLUDED,
            tolerate_read_errors: bool = False) -> list[ListItem]:
    """Read the selected List rows. Use the tolerant mode for display."""
    if only_items is not AllItems.INCLUDED and not only_items:
        return []
    store = _store(keeper)
    zone = _kept_zone()

    items: list[ListItem] = []
    for path in issues.source_paths(store.folder(), "L*.md", sources=sources if sources is not None else []):
        if sources is not None:
            sources.append(path)
        identity = path.stem
        if not store.valid_id(identity) or (only_items is not AllItems.INCLUDED and identity not in only_items):
            continue
        try:
            item = _load(store, identity, zone)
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


class IncompleteListScan(OSError):
    """A destination check could not read the whole List."""


@dataclass(frozen=True)
class ScannedListRow:
    keeper: staff.StaffId
    item: ListItem

    @property
    def destination(self) -> investigation.ListDestination:
        return investigation.ListDestination(self.keeper, self.item.number)


@dataclass(frozen=True)
class ListReviewRow(ScannedListRow):
    """Keep a List row and the Question link saved when it was added."""

    original_question: str


def display_list_records(*, include_closed: bool, sources: list[Path] | None = None,
                         aliases: dict[Path, list[staff.StaffId]] | None = None,
                         on_read_error: Callable[[Path, Exception], None] | None = None,
                         only_items: frozenset[str] | AllItems = AllItems.INCLUDED) -> list[ScannedListRow]:
    """Read each available List folder once for display."""
    if only_items is not AllItems.INCLUDED and not only_items:
        return []

    def read_rows(keeper: staff.StaffId) -> list[ScannedListRow]:
        return [ScannedListRow(keeper, item) for item in records(
            keeper, include_closed=include_closed, sources=sources, on_read_error=on_read_error,
            only_items=only_items, tolerate_read_errors=True)]

    return _display_list_folders(read_rows, sources=sources, aliases=aliases, on_read_error=on_read_error)


def _display_list_folders[T](read: Callable[[staff.StaffId], list[T]], *, sources: list[Path] | None = None,
                             aliases: dict[Path, list[staff.StaffId]] | None = None,
                             on_read_error: Callable[[Path, Exception], None] | None = None) -> list[T]:
    found: list[T] = []
    seen: set[Path] = set()
    root = record_store.state_root()
    if sources is not None:
        sources.append(root)
    try:
        owners = sorted(root.iterdir())
    except FileNotFoundError:
        return found
    except OSError as error:
        print(f"List folders {root}: {error}", file=sys.stderr)
        if on_read_error is not None:
            on_read_error(root, error)
        if isinstance(sources, record_store.RecordReadFailures):
            sources.unavailable.add(root)
        return found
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
        except (OSError, ValueError) as error:
            print(f"List folder {path}: {error}", file=sys.stderr)
            if on_read_error is not None:
                on_read_error(path, error)
            if isinstance(sources, record_store.RecordReadFailures):
                sources.unavailable.add(path)
            continue
        seen.add(physical)
        found.extend(items)
    return found


@dataclass(frozen=True)
class ListSummary:
    """Give the saved fields that identify and describe a List row."""

    keeper: staff.StaffId
    number: int
    title: str
    owner: ItemOwner
    producer: staff.StaffId
    state: ItemState
    next_check: NextCheck
    eta: Eta
    unread_since: Timestamp
    parked_until: Parking
    marks: frozenset[ItemMark]
    reviews: tuple[str, ...]
    kind: ItemType | NoItemType
    work_group: str
    has_unread_reply: bool
    news_time: Timestamp
    blocked_by: tuple[ItemDependency, ...]
    start_delay_hours: int

    @property
    def id(self) -> str:
        return f"L{self.number}"

    @property
    def key(self) -> str:
        return f"{self.keeper}/{self.id}"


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
    review_version: str
    question_review_key: str
    prose_numbers: list[int]
    prose_tags: list[str]
    picture_urls: tuple[str, ...]
    question_updates: tuple[tuple[str, str], ...]
    question_read_updates: list[str]
    replies: list[tuple[str, str, str, str]]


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


@dataclass(frozen=True)
class ListProjectionScan:
    rows: tuple[ListProjection, ...]
    unindexed: bool
    unreadable: bool


class _SavedListProjection(TypedDict):
    version: int
    stamp: record_store.FileStamp
    fields: dict[str, str]
    allowance_stamp: record_store.FileStamp
    zone: str
    has_unread_reply: bool
    news_time: str
    sources: list[tuple[int, int, str, str, bool, str]]
    closed: ClosedRowDisplay | None
    studio_fields: dict[str, str]
    studio_next_step: str
    studio_facts: StudioRowFacts


_LIST_PROJECTION_VERSION = 4
_projection_rejections: dict[Path, tuple[record_store.FileStamp, record_store.FileStamp, str]] = {}


def _projection_path(folder: Path, identity: str) -> Path:
    return folder.with_name(f".{folder.name}-projection") / f"{identity}.json.z"


def _read_list_projection(store: record_store.NumberedRecords, path: Path, allowance_stamp: record_store.FileStamp,
                          zone: str, source_stamps: dict[Path, record_store.FileStamp] | None
                          ) -> tuple[ListProjection | InvalidListRevision | UnindexedListRevision, bool]:
    stamp = record_store.file_stamp(path)
    if source_stamps is not None:
        _ = source_stamps.setdefault(path, stamp)
    if stamp == record_store.MISSING_STAMP or not stat.S_ISREG(stamp[0]):
        return InvalidListRevision.REJECTED, False
    if _projection_rejections.get(path) == (stamp, allowance_stamp, zone):
        return InvalidListRevision.REJECTED, False
    entry = _projection_path(path.parent, path.stem)
    try:
        # Record the index read even when the decoded row is in memory.
        with entry.open("rb") as stream:
            index_stamp = record_store.stat_stamp(os.fstat(stream.fileno()))
            data = _load_list_projection(store, path, index_stamp, stream)
        pending = (tuple(data.stamp) != stamp
                   or tuple(data.allowance_stamp) not in (record_store.MISSING_STAMP, allowance_stamp))
        if data.zone != zone:
            return UnindexedListRevision.MISSING, True
        return data.row, pending
    except (OSError, ValueError, KeyError, TypeError, RecursionError, zlib.error):
        kept = _decoded_projections.get(path)
        if kept is not None and kept[1].zone == zone and kept[1].row.summary.keeper == store.owner:
            return kept[1].row, True
        return UnindexedListRevision.MISSING, True


@dataclass(frozen=True)
class ValidatedListProjection:
    row: ListProjection
    stamp: record_store.FileStamp
    allowance_stamp: record_store.FileStamp
    zone: str


_decoded_projections: dict[Path, tuple[record_store.FileStamp, ValidatedListProjection]] = {}


def _load_list_projection(store: record_store.NumberedRecords, path: Path,
                          index_stamp: record_store.FileStamp, stream: BinaryIO) -> ValidatedListProjection:
    kept = _decoded_projections.get(path)
    if kept is not None and kept[0] == index_stamp and kept[1].row.summary.keeper == store.owner:
        return kept[1]
    data = cast(_SavedListProjection, json.loads(zlib.decompress(stream.read())))
    if data["version"] != _LIST_PROJECTION_VERSION:
        raise ValueError("List projection version changed")
    keeper = store.owner
    fields = data["fields"]
    owner = fields["owner"]
    summary = ListSummary(
        keeper, int(fields["number"]), fields["title"],
        UnassignedOwner(owner) if owner in UnassignedOwner else staff_id(owner, "owner"),
        staff_id(fields["producer"], "producer"), ItemState(fields["state"]),
        next_check_value(fields["next_check"]), _read_eta(fields["eta"], fields["eta_kind"]),
        time_value(fields["unread_since"]), parking_value(fields["parked_until"]),
        _read_marks(cast(object, json.loads(fields["marks"]))),
        _review_keys(cast(object, json.loads(fields["reviews"]))),
        _read_item_type(fields["kind"]) if fields["kind"] else NoItemType.ABSENT,
        fields["work_group"], data["has_unread_reply"], time_value(data["news_time"]),
        _dependencies(cast(object, json.loads(fields["blocked_by"]))), int(fields["start_delay_hours"]))
    sources = tuple((target, NewItemSource(
        number, question,
        list_exchange.RecordedAnswerer(answerer) if recorded else staff.StaffId(answerer),
        datetime.fromisoformat(answered) if answered else list_exchange.TimeNotRecorded.ABSENT))
        for target, number, question, answerer, recorded, answered in data["sources"])
    tags = tuple(tag.text for tag in _read_tags(cast(object, json.loads(fields["tags"]))))
    related = _related(cast(object, json.loads(fields["related_to"])))
    closed = data["closed"]
    projected = _studio_display_item(store, data)
    row = ListProjection(summary, related, sources, tags, closed if closed is not None else NoClosedRow.OPEN,
                         StudioRow(projected, data["studio_facts"]))
    saved = ValidatedListProjection(row, data["stamp"], data["allowance_stamp"], data["zone"])
    if len(_decoded_projections) >= 8192:
        _ = _decoded_projections.pop(next(iter(_decoded_projections)), None)
    _decoded_projections[path] = index_stamp, saved
    return saved


def _studio_display_item(store: record_store.NumberedRecords, data: _SavedListProjection) -> ListItem:
    fields = {**data["fields"], **data["studio_fields"]}
    fields.update(next_step_length=str(len(data["studio_next_step"])), latest_status_length="0",
                  evidence_length="0", done_when_length="0")
    body = (_NEXT_STEP_SECTION + data["studio_next_step"] + record_store.section("Latest status")
            + record_store.section("Evidence") + record_store.section("Done when") + record_store.section("Log"))
    exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
    origin = _read_native_question(fields, exchanges) if "question_source_key" in fields else NoQuestionItem.ORDINARY
    item = _decode_item(store, fields, body, exchanges, origin,
                        keyless_kind=QuestionItemKind(fields["question_kind"])
                        if "question_kind" in fields and "question_source_key" not in fields else NoQuestionItem.ORDINARY)
    # The full log determined the state and marks before publication.
    direction = fields.get("conversation_origin", "")
    turn = fields.get("conversation_turn", "")
    conversation = (list_exchange.Conversation(list_exchange.ConversationOrigin(direction), "",
                    list_exchange.ConversationTurn(turn) if turn in list_exchange.ConversationTurn else staff.StaffId(turn), ())
                    if direction and turn else None)
    return replace(item, state=ItemState(fields["state"]), conversation=conversation,
                   marks=_read_marks(cast(object, json.loads(fields["marks"]))))



def _projection_news(item: ListItem, replies: Mapping[UnreadAnswerId, datetime]) -> Timestamp:
    if isinstance(item.native_question, NativeQuestionItem) and replies:
        return item.unread_since if isinstance(item.unread_since, datetime) else max(replies.values())
    if (item.state not in (ItemState.CLOSED, ItemState.SCHEDULED) and isinstance(item.unread_since, datetime)
            and (item.parked_until is not ParkUntilDelivered.DELIVERED or replies or question_read_kept_updates(item))):
        return item.unread_since
    return NoTimestamp.UNSET


def _projection_allowance_stamp() -> record_store.FileStamp:
    return record_store.file_stamp(conf.path("the_list"))


def _project_list_revision(store: record_store.NumberedRecords, path: Path,
                           allowance_stamp: record_store.FileStamp, zone: str) -> None:
    if not stat.S_ISREG(record_store.file_stamp(path)[0]):
        return
    allowance = _AllowanceRead()
    with path.open(encoding="utf-8", newline="") as stream:
        stamp = record_store.stat_stamp(os.fstat(stream.fileno()))
        if not stat.S_ISREG(stamp[0]):
            return
        try:
            text = stream.read()
            fields, body = store.parse_text(path.stem, text)
            item = _read_item(store, path.stem, fields, body, allowance=allowance)
        except (ValueError, RecursionError) as error:
            _projection_rejections[path] = (stamp, allowance_stamp, zone)
            print(f"List projection {path}: {error}", file=sys.stderr)
            return
        if record_store.stat_stamp(os.fstat(stream.fileno())) != stamp:
            return
    replies = unread_reply_times(item)
    kind = item_type(item)
    projection = {
        "number": str(item.number), "title": item.title, "owner": item.owner, "producer": item.producer,
        "state": item.state.value, "next_check": next_check_text(item.next_check), "eta": eta_text(item.eta),
        "eta_kind": _eta_kind(item.eta), "unread_since": _time_text(item.unread_since),
        "parked_until": question_path.write_later(later_value(item.parked_until)),
        "marks": json.dumps(ordered_marks(item.marks)), "reviews": json.dumps(item.reviews),
        "kind": kind.value if isinstance(kind, ItemType) else "", "work_group": item.work_group,
        "blocked_by": json.dumps([(link.number, link.condition) for link in item.blocked_by], ensure_ascii=False),
        "related_to": json.dumps(item.related_to), "start_delay_hours": str(item.start_delay_hours),
        "tags": json.dumps([tag.text for tag in item.tags], ensure_ascii=False),
    }
    sources = [(target, source.number, source.question,
                source.answerer.name if isinstance(source.answerer, list_exchange.RecordedAnswerer) else source.answerer,
                isinstance(source.answerer, list_exchange.RecordedAnswerer),
                source.answered.isoformat() if isinstance(source.answered, datetime) else "")
               for target, source in new_item_sources(store.owner, item)]
    revision = hashlib.sha256(text.encode()).hexdigest()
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
        "has_unread_reply": bool(replies),
        "news_time": _time_text(_projection_news(item, replies)),
        "sources": sources,
        "closed": closed,
        "studio_fields": studio_fields,
        "studio_next_step": item.next_step if item.state is not ItemState.CLOSED or bool(replies) else "",
        "studio_facts": facts,
    }
    entry = _projection_path(path.parent, path.stem)
    entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with exclusive(entry.parent / ".write.lock"):
        if (record_store.file_stamp(path) == stamp
                and (not allowance.read or _projection_allowance_stamp() == allowance_stamp)
                and user_zone().key == zone):
            content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            write_locked_atomic(entry, zlib.compress(content, level=1), mode=0o600)
            _ = _projection_rejections.pop(path, None)


def _studio_display_fields(item: ListItem) -> dict[str, str]:
    """Encode the fields needed to display a row and check its delivery."""
    fields = {
        "unit": "", "requested_by": item.requested_by, "opened": _time_text(item.opened), "updated": _time_text(item.updated),
        "closed": _time_text(item.closed), "closing_words": "", "needs_me_sentence": item.needs_me_sentence,
    }
    if item.schedule is not NoSchedule.UNSET:
        fields["schedule"] = json.dumps(_schedule_fields(item.schedule), ensure_ascii=False)
    if unanswered := [question_record.stored(question) for question in item.questions if question.answer is None]:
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
    if asks := open_asks(item):
        fields["asks"] = json.dumps([_stored_ask(replace(ask, what="-", why="-")) for ask in asks], ensure_ascii=False)
    if isinstance(item.item_type, ItemType):
        fields["item_type"] = item.item_type.value
    if isinstance(report := item.report, ListReport):
        fields["report"] = _stored_report(replace(report, words="-"))
        if report.original_evidence_key:
            fields["report_review_key"] = report.evidence_key
    if item.conversation is not None:
        fields["conversation_origin"] = item.conversation.origin
        fields["conversation_turn"] = item.conversation.turn
    return fields


def _publish_list_projection(store: record_store.NumberedRecords, path: Path) -> None:
    try:
        zone = _kept_zone()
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
        store = _store(staff.StaffId(path.parent.parent.name))
        if store.valid_id(path.stem) and path.is_file():
            _publish_list_projection(store, path)


def _write_projected_list_item(store: record_store.NumberedRecords, identity: str,
                               fields: Mapping[str, str], body: str) -> None:
    try:
        store.write(identity, fields, body)
    finally:
        _publish_list_projection(store, store.path(identity))


def _projected_list_folder(keeper: staff.StaffId, *, repair: bool = False,
                           sources: record_store.RecordReadFailures | None = None,
                           source_stamps: dict[Path, record_store.FileStamp] | None = None,
                           stopping: Callable[[], bool] = lambda: False) -> ListProjectionScan:
    if stopping():
        return ListProjectionScan((), True, False)
    store = _store(keeper)
    folder = record_store.folder_identity(store.folder())
    rows: list[ListProjection] = []
    unindexed = unreadable = False
    allowance = _projection_allowance_stamp()
    zone = user_zone().key
    for path in issues.source_paths(folder, "L*.md", sources=[]):
        if stopping():
            return ListProjectionScan(tuple(rows), True, unreadable)
        if not store.valid_id(path.stem):
            continue
        try:
            row, pending = _read_list_projection(store, path, allowance, zone, source_stamps)
            if repair and pending:
                _project_list_revision(store, path, allowance, zone)
                row, pending = _read_list_projection(store, path, allowance, zone, source_stamps)
            if pending and source_stamps is not None:
                # Check the row again after the validator accepts or rejects this revision.
                source_stamps[path] = record_store.MISSING_STAMP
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
    return ListProjectionScan(tuple(rows), unindexed, unreadable)


def refresh_list_projections(*, stopping: Callable[[], bool] = lambda: False) -> ListProjectionScan:
    """Validate missing or changed List entries outside a page request."""
    return _scan_projections(repair=True, stopping=stopping)


def _scan_projections(*, repair: bool = False, sources: record_store.RecordReadFailures | None = None,
                      aliases: dict[Path, list[staff.StaffId]] | None = None,
                      source_stamps: dict[Path, record_store.FileStamp] | None = None,
                      stopping: Callable[[], bool] = lambda: False) -> ListProjectionScan:
    failures = record_store.RecordReadFailures() if sources is None else sources
    folders = _display_list_folders(lambda keeper: [_projected_list_folder(
                                        keeper, repair=repair, sources=failures, source_stamps=source_stamps,
                                        stopping=stopping)],
                                    sources=failures, aliases=aliases)
    return ListProjectionScan(tuple(row for folder in folders for row in folder.rows),
                              any(folder.unindexed for folder in folders),
                              bool(failures.unavailable) or any(folder.unreadable for folder in folders))


def list_projections(*, require_root: bool = False, sources: record_store.RecordReadFailures | None = None,
                     aliases: dict[Path, list[staff.StaffId]] | None = None,
                     source_stamps: dict[Path, record_store.FileStamp] | None = None) -> ListProjectionScan:
    """Read published rows and mark revisions that still need validation."""
    if require_root and not record_store.saved_path_exists(record_store.state_root()):
        raise IncompleteListScan(f"{record_store.state_root()}: missing List root")
    return _scan_projections(sources=sources, aliases=aliases, source_stamps=source_stamps)


def display_list_review_rows(*, sources: list[Path], aliases: dict[Path, list[staff.StaffId]],
                             on_read_error: Callable[[Path, Exception], None]) -> list[ListReviewRow]:
    """Read Review links from the current List projections."""
    zone = _kept_zone()
    allowance = _projection_allowance_stamp()
    sources.append(conf.path("the_list"))

    def read_folder(keeper: staff.StaffId) -> list[ListReviewRow]:
        store = _store(keeper)
        physical = record_store.folder_identity(store.folder())

        def read(identity: str) -> ListReviewRow | None:
            path = physical / f"{identity}.md"
            try:
                if zone is not None:
                    row, pending = _read_list_projection(store, path, allowance, zone.key, None)
                    if isinstance(row, ListProjection) and not pending:
                        return ListReviewRow(keeper, row.studio.display, row.studio.facts["question_review_key"])
                item = _load(store, identity, zone)
            except (OSError, ListError, RecursionError) as error:
                _report_display_read_error(store.folder() / path.name, error, sources, on_read_error)
                return None
            return ListReviewRow(keeper, item, original_question_link(item))

        return sorted((row for row in store.records(read, sources=sources) if row is not None),
                      key=lambda row: row.item.number)

    return _display_list_folders(read_folder, sources=sources, aliases=aliases, on_read_error=on_read_error)


@dataclass(frozen=True)
class ReviewHandoffRow(ScannedListRow):
    """Keep the revision that supplied the report and exchange fields."""

    revision: record_store.FileStamp


def read_review_handoff(keeper: staff.StaffId, identity: str, zone: ZoneInfo, *,
                        exchange_keys: Collection[str] = (), sources: list[Path] | None = None) -> ReviewHandoffRow:
    """Read exact exchange words only when a Review key needs them."""
    store = _store(keeper)
    saved = store.path(identity)
    if sources is not None:
        sources.append(saved)
        sources.append(conf.path("the_list"))
    path = record_store.folder_identity(saved.parent) / saved.name
    stamps: dict[Path, record_store.FileStamp] = {}
    projection, pending = _read_list_projection(store, path, _projection_allowance_stamp(), zone.key, stamps)
    if not pending and isinstance(projection, ListProjection):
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
    item = _load(store, identity, zone, sources=sources)
    if record_store.file_stamp(saved) != revision:
        raise record_store.ReviewSourceRevisionChanged(str(saved))
    report = item.report
    if isinstance(report, ListReport):
        report = replace(report, words="-")
    exchanges = tuple(exchange for exchange in item.filed_exchanges if exchange.source_key in exchange_keys)
    return ReviewHandoffRow(keeper, replace(item, report=report, filed_exchanges=exchanges), revision)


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
    if not record_store.saved_path_exists(record_store.state_root()):
        raise IncompleteListScan("The List folder is unavailable.")
    failures = record_store.RecordReadFailures()

    def keys(keeper: staff.StaffId) -> list[str]:
        store = _store(keeper)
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


HANDOFF_INDEX_VERSION = 1


def handoff_index_path() -> Path:
    """Name the one file that lists each List row with a filed exchange or a report key (List 391)."""
    return record_store.state_root() / ".list-handoffs.json"


def _handoff_index_lock() -> Path:
    return record_store.state_root() / ".list-handoffs.lock"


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
    if physical.parent.parent != record_store.state_root().resolve():
        return keeper
    # A link to a folder with another name, such as legacy/saved-list, has no keeper of its own.
    derived = staff.StaffId(physical.parent.name)
    return derived if list_folder_identity(derived) == physical else keeper


def _handoff_row(keeper: staff.StaffId, item: ListItem) -> HandoffIndexRow | None:
    exchange_keys = sorted({exchange.source_key for exchange in item.filed_exchanges})
    report_keys: list[str] = []
    if isinstance(report := item.report, ListReport):
        report_keys = sorted({report.evidence_key, *([report.submission_scope] if report.submission_scope else [])})
    if not exchange_keys and not report_keys:
        return None
    return {"keeper": keeper, "id": item.id, "exchange_keys": exchange_keys, "report_keys": report_keys}


def _handoff_key(keeper: staff.StaffId, identity: str) -> str:
    return f"{keeper}/{identity}"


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


def _scanned_handoff_index(*, on_read_error: Callable[[Path, Exception], None]) -> HandoffIndex:
    rows: dict[str, HandoffIndexRow] = {}
    # A source collector makes the folder reader report errors that Path.glob skips.
    for entry in display_list_records(include_closed=True, sources=[], on_read_error=on_read_error):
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


def _rebuilt_handoff_index(failures: list[tuple[Path, Exception]]) -> HandoffIndex:
    # Stamp before the scan: a write during the scan then shows as a changed stamp at the next read.
    stamps = _list_folder_stamps()
    index = _scanned_handoff_index(on_read_error=lambda path, error: failures.append((path, error)))
    if not failures:
        _write_handoff_index(index)
        _write_handoff_stamps(stamps)
    return index


def _current_handoff_index(on_read_error: HandoffReadErrorHandler) -> HandoffIndex:
    index = _read_handoff_index()
    if index is None:
        # The first List save writes the index. A render that made the file would change the watched state
        # folder and expire its own cache.
        return _scanned_handoff_index(
            on_read_error=lambda path, error: on_read_error(path, error, SavedHandoffMatch.UNKNOWN))
    if _read_handoff_stamps() == _list_folder_stamps():
        return index
    failures: list[tuple[Path, Exception]] = []
    with exclusive(_handoff_index_lock()):
        saved = _read_handoff_index()
        if saved is not None and _read_handoff_stamps() == _list_folder_stamps():
            return saved
        index = _rebuilt_handoff_index(failures)
    # A callback can file a List bug that needs the same lock.
    if failures:
        _report_handoff_failures(failures, saved, on_read_error)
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


def _record_handoffs(keeper: staff.StaffId, item: ListItem, before: str) -> None:
    """Keep the handoff index equal to the saved row; the caller holds the List lock of the row.

    before is the stamp of the List folder before this save. The new stamp is recorded only when the index
    already held that stamp, so an earlier write the index did not record still causes a rebuild.
    """
    keeper = _index_keeper(keeper)
    key, row = _handoff_key(keeper, item.id), _handoff_row(keeper, item)
    path = folder(keeper)
    with exclusive(_handoff_index_lock()):
        index, stamps = _read_handoff_index(), _read_handoff_stamps()
        if index is None or stamps is None:
            _ = _rebuilt_handoff_index([])
            return
        rows = dict(index["rows"])
        if row is None:
            _ = rows.pop(key, None)
        else:
            rows[key] = row
        _write_handoff_index({"version": HANDOFF_INDEX_VERSION, "rows": rows})
        if stamps.get(str(path), "") == before:
            _write_handoff_stamps({**stamps, str(path): _folder_stamp(path)})


def handoff_list_records(keys: Collection[str], *, sources: list[Path] | None = None,
                         on_read_error: HandoffReadErrorHandler | None = None) -> list[ScannedListRow]:
    """Read only the List rows whose filed exchange or report key is in keys.

    The status line reads and watches the one index file, not every List row (List 391).
    on_read_error gets each failed path, its error, and its match in the index that selected the row.
    """
    return _handoff_list_records(keys, lambda keeper, identity: ScannedListRow(
        keeper, load(keeper, identity, sources=sources)), sources=sources, on_read_error=on_read_error)


class ReviewHandoffIndex:
    """Give all Review lookups in one snapshot the same handoff index."""

    @cached_property
    def _current(self) -> tuple[HandoffIndex, tuple[tuple[Path, Exception, SavedHandoffMatch], ...]]:
        failures: list[tuple[Path, Exception, SavedHandoffMatch]] = []
        index = _current_handoff_index(lambda path, error, match: failures.append((path, error, match)))
        return index, tuple(failures)

    def read(self, on_read_error: HandoffReadErrorHandler) -> HandoffIndex:
        index, failures = self._current
        for path, error, match in failures:
            on_read_error(path, error, match)
        return index


def review_handoff_list_records(keys: Collection[str], exchange_keys: Collection[str], zone: ZoneInfo, *,
                                sources: list[Path] | None,
                                on_read_error: HandoffReadErrorHandler,
                                index: ReviewHandoffIndex) -> list[ReviewHandoffRow]:
    return _handoff_list_records(keys, lambda keeper, identity: read_review_handoff(
        keeper, identity, zone, exchange_keys=exchange_keys, sources=sources),
        sources=sources, on_read_error=on_read_error, read_index=index.read)


def _handoff_list_records[T: ScannedListRow](keys: Collection[str], read_row: Callable[[staff.StaffId, str], T], *,
                                           sources: list[Path] | None,
                                           on_read_error: HandoffReadErrorHandler | None,
                                           read_index: Callable[[HandoffReadErrorHandler], HandoffIndex]
                                           = _current_handoff_index) -> list[T]:
    if sources is not None:
        sources.append(handoff_index_path())
    if not record_store.saved_path_exists(record_store.state_root()):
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


def scan_list_records(*, require_root: bool = False,
                      only_items: frozenset[str] | AllItems = AllItems.INCLUDED,
                      skip_unreadable: Callable[[staff.StaffId, str], bool] | None = None,
                      skip_recursive_rows: bool = True) -> tuple[ScannedListRow, ...]:
    """Read List rows. Raise an error for unreadable rows unless the caller can skip them.

    A missing root is an incomplete scan when the caller requires the root.
    """
    if only_items is not AllItems.INCLUDED and not only_items:
        return ()
    rows: list[ScannedListRow] = []
    path = record_store.state_root()
    seen: set[Path] = set()
    location = str(path)
    try:
        if not require_root and not record_store.saved_path_exists(path):
            return ()
        for owner in sorted(path.iterdir()):
            location = str(owner)
            if not stat.S_ISDIR(owner.lstat().st_mode):
                continue
            keeper = staff.StaffId(owner.name)
            store = _store(keeper)
            path = store.folder()
            location = str(path)
            if not record_store.saved_path_exists(path):
                continue
            physical = list_folder_identity(keeper)
            if physical in seen:
                continue
            seen.add(physical)
            for row in sorted(path.iterdir()):
                if (row.suffix != ".md" or not store.valid_id(row.stem)
                        or only_items is not AllItems.INCLUDED and row.stem not in only_items):
                    continue
                location = f"{keeper}/{row.stem}"
                try:
                    rows.append(ScannedListRow(keeper, load(keeper, row.stem)))
                except (OSError, ListError, RecursionError) as error:
                    if isinstance(error, RecursionError) and not skip_recursive_rows:
                        raise
                    if skip_unreadable is None or not skip_unreadable(keeper, row.stem):
                        raise
                    detail = " ".join(str(error).splitlines())
                    print(f"List item {location}: {detail}", file=sys.stderr)
    except (OSError, ListError, RecursionError) as error:
        detail = " ".join(str(error).splitlines())
        raise IncompleteListScan(f"{location}: {detail}") from error
    return tuple(rows)


def rename_unit_references(identity: staff.StaffId, old: str, new: str, *, unique: bool) -> bool:
    """Change unit names and convert legacy owners to the fixed staff ID."""
    changed = False
    for row in scan_list_records():
        if row.item.owner != old and row.item.unit != old:
            continue
        store = _store(row.keeper)
        with store.locked():
            fields, body = store.read(row.item.id)
            updated = fields.copy()
            if unique and fields["owner"] == old:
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
    store = _store(keeper)

    def read_visible(identity: str) -> ListItem | ProducerRecordOmission:
        try:
            fields, body = store.read(identity)
            assigned = staff_id(fields.get("producer", keeper), "producer")
            if assigned != producer:
                return ProducerRecordOmission.OUTSIDE_SCOPE
            return _read_item(store, identity, fields, body)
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
    store = _store(keeper)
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
            return item if item is not None else load(keeper, f"L{number}")

        def require_related(number: int) -> None:
            _ = read(number)

        for item in items:
            _validate(item)
            if not item.log:
                raise ListError("the log must not be empty")
            if store.path(item.id).exists():
                raise ListError(f"{item.id}: the item already exists")
            _check_links(item.number, {"blocked_by": item.blocked_by, "related_to": item.related_to},
                         require_related=require_related, read_dependency=read)
        if items:
            _require_active_producers((item.producer for item in items), staff.authority_snapshot())
        if pending:
            store.reserve_number(max(pending))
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
        return _with_marks(item, (item.marks | self.set_marks) - self.clear_marks)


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


def add(keeper: staff.StaffId, title: str, *, owner: ItemOwner, source: str,
        changes: ItemChanges,
        number: int | NextNumber = NextNumber.AVAILABLE, requested_by: ListRequester = _CREATION_DEFAULTS["requested_by"],
        assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
        new_item_draft_id: list_draft.ListDraftOrigin = list_draft.NoNewItemDraft.ABSENT,
        assignee_copy: ScheduledAssigneeCopy | NoScheduledAssigneeCopy = NoScheduledAssigneeCopy.ABSENT,
        before_save: Callable[[int], None] | None = None,
        state_rules: StateRules = StateRules.FREE,
        mark_edit: MarkEdit = NO_MARK_EDIT,
        ) -> ListItem:
    """Create an item. Call before_save with its reserved number under the allocation lock."""
    store = _store(keeper)

    def read_reference(number: int, *, scope: staff.StaffId | AllItems) -> ListItem:
        identity = f"L{number}"
        if assigned_to is AllItems.INCLUDED:
            return load(keeper, identity)
        try:
            fields, body = store.read(identity)
            if scope is AllItems.INCLUDED or fields.get("producer", keeper) == scope:
                return _read_item(store, identity, fields, body)
        except (ListError, OSError):
            pass
        raise ListError("the referenced List item does not exist")

    def require_related(number: int) -> None:
        _ = read_reference(number, scope=AllItems.INCLUDED)

    with _list_allocation(store):
        next_number = store.next_number()
        chosen = next_number if isinstance(number, NextNumber) else number
        identity = f"L{chosen}"
        if os.path.lexists(store.path(identity)):
            raise ListError(f"{identity}: the item already exists")
        if chosen < next_number:
            raise ListError(f"{identity}: the next available number is L{next_number}")
        item = _new_item(chosen, title, owner, keeper, source, changes, requested_by=requested_by,
                         new_item_draft_id=new_item_draft_id)
        # Item 753 (nate, 12-01): no new item is without a type. The title type word or the likely type fills it.
        if _recorded_item_type(item) is NoItemType.ABSENT:
            item = _new_item(chosen, title, owner, keeper, source, {**changes, "item_type": likely_type(title)},
                             requested_by=requested_by, new_item_draft_id=new_item_draft_id)
        marked = mark_edit.apply(item, item.state, changes)
        if state_rules is StateRules.MODEL:
            _require_model_state(ItemState.NEW, marked, changes)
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
        _check_series_limit(item.schedule)
        _check_links(item.number, changes, require_related=require_related,
                     read_dependency=lambda number: read_reference(number, scope=assigned_to))
        _require_active_producers((item.producer,), staff.authority_snapshot())
        store.reserve_number(chosen)
        if before_save is not None:
            before_save(chosen)
        _save(store, item)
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
    _validate(item)
    return item


def _change_item(number: int, title: str, owner: staff.StaffId, review_key: str, source: str,
                 kind: ItemType, route: ReportRoute, *, requested_by: ListRequester) -> ListItem:
    return _new_item(number, title, owner, route.keeper, source,
                     {"producer": route.producer, "unit": route.unit, "item_type": kind},
                     requested_by=requested_by, reviews=(review_key,))


def add_change_item(title: str, *, owner: staff.StaffId, review_key: str, source: str,
                    requester: staff.StaffId | list_exchange.Nate = list_exchange.Nate.USER,
                    kind: ItemType = ItemType.TASK) -> str:
    """Create the item and its change review link in one List write. A new change to check is a Task."""
    members = staff.authority_snapshot()
    route = report_route(owner, members)
    requested_by = RequestedBy.NATE if requester is list_exchange.Nate.USER else filing_requester(requester, members)
    store = _store(route.keeper)
    with _list_allocation(store):
        item = _change_item(store.next_number(), title, owner, review_key, source, kind, route, requested_by=requested_by)
        _require_active_producers((item.producer,), staff.authority_snapshot())
        with _assign_review_keys(store, item.id, item.reviews):
            store.reserve_number(item.number)
            _save(store, item)
        return item.id


def review_reservation(
    path: Path, *, source_destinations: Iterable[investigation.ListDestination] = (),
    current_links: Iterable[investigation.ListDestination] = (),
) -> investigation.ListDestination | NextNumber:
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
            destination = investigation.ListDestination.decode(value)
        except ValueError as error:
            raise ListError(f"{path}: invalid List reservation") from error
    current_links = (other for other in current_links if other.number == destination.number)
    if any(not same_destination(destination, other) for other in (*source_destinations, *current_links)):
        raise ListError(f"{path}: the List reservation conflicts with another destination")
    return destination


def _numeric_review_reservation(path: Path, number: int,
                                source_destinations: Iterable[investigation.ListDestination]
                                ) -> investigation.ListDestination:
    routed: investigation.ListDestination | NextNumber = NextNumber.AVAILABLE
    route_path = path.with_name("list-filing.json")
    if record_store.saved_path_exists(route_path):
        match cast(object, json.loads(route_path.read_text(encoding="utf-8"))):
            case {"keeper": str(keeper)}:
                routed = investigation.ListDestination(staff_id(keeper, "List keeper"), number)
            case _:
                pass
    verified = unique_destinations(source_destinations)
    if len(verified) == 1 and verified[0].number == number:
        if isinstance(routed, investigation.ListDestination) and same_destination(routed, verified[0]):
            return routed
        return verified[0]
    if verified:
        raise ListError(f"{path}: the List reservation conflicts with the saved source")
    if isinstance(routed, investigation.ListDestination):
        return routed
    raise ListError(f"{path}: cannot verify the keeper for a numeric List reservation")


def _save_review_reservation(path: Path, destination: investigation.ListDestination) -> investigation.ListDestination:
    payload = destination.encode() + "\n"
    if not record_store.saved_path_exists(path) or path.read_text(encoding="utf-8") != payload:
        write_text_atomic(path, payload, new_file_mode=0o600)
    return destination


def _review_source_rows(rows: tuple[ScannedListRow, ...], key: str) -> tuple[investigation.ListDestination, ...]:
    return unique_destinations(row.destination for row in rows if _review_source_matches(row.item, key)
                               or key in row.item.reviews)


def _review_source_matches(item: ListItem, key: str) -> bool:
    return (original_question_link(item) == key
            or isinstance(item.report, ListReport) and item.report.evidence_key == key)


def review_fallback_destination(key: str) -> investigation.ListDestination | investigation.NoListDestination:
    """Check for a Review row before the caller saves a fallback under the List lock."""
    matches = _review_source_rows(scan_list_records(), key)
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
                     requested_by: ListRequester = RequestedBy.NATE) -> investigation.ListDestination:
    """Reserve a number for this Review filing and publish its List row."""
    if review_key.startswith("investigation/"):
        try:
            record = investigation.list_evidence_record(review_key)
        except (FileNotFoundError, investigation.InvestigationError):
            pass
        else:
            report_kind = investigation_report_kind(record)
            if isinstance(report_kind, ReportKind):
                path = investigation.review_record_path(record.owner, record.id)
                def finish_report(current: investigation.Investigation) -> investigation.ListDestination:
                    report = report_from_investigation(current, report_kind, review_key)
                    unit_name = _review_unit_name(unit, staff.authority_snapshot()) if isinstance(unit, ReviewListUnit) else unit
                    return file_report(keeper, report, current.title, owner=owner, producer=producer, unit=unit_name,
                                       source=source, reservation=reservation, requested_by=requested_by)

                record = investigation.file_on_list(path, finish_report)
                assert isinstance(record.list_destination, investigation.ListDestination)
                return record.list_destination
    store = _store(keeper)
    with record_store.list_destination_lock():
        rows = scan_list_records()
        matches = _review_source_rows(rows, review_key)
        verified = tuple(row.destination for row in rows if _review_source_matches(row.item, review_key))
        reserved = review_reservation(reservation, source_destinations=verified, current_links=matches)
        if isinstance(reserved, NextNumber) and not verified:
            if any(list_folder_identity(match.keeper) != list_folder_identity(keeper) for match in matches):
                raise ListError("The Review link conflicts with the saved List route.")
            matches = tuple(investigation.ListDestination(keeper, match.number) for match in matches)
        destinations = unique_destinations((reserved,) if isinstance(reserved, investigation.ListDestination)
                                           else matches)
        if len(destinations) > 1:
            raise ListError("The Review source has two List destinations.")
        if destinations:
            destination, = destinations
            keeper = destination.keeper
            store = _store(destination.keeper)
            identity = f"L{destination.number}"
            if record_store.saved_path_exists(store.path(identity)):
                item = load(destination.keeper, identity)
                if review_key not in item.reviews and not _review_source_matches(item, review_key):
                    raise ListError(f"{identity}: the Review reservation names a different item")
                destination = _save_review_reservation(reservation, destination)
                sync_folder(store.folder())
                return destination
            reserved = destination
        lock = _list_allocation(store) if isinstance(reserved, NextNumber) else store.locked()
        with lock:
            destination = (investigation.ListDestination(keeper, store.next_number())
                           if isinstance(reserved, NextNumber) else reserved)
            unit_name = _review_unit_name(unit, staff.authority_snapshot()) if isinstance(unit, ReviewListUnit) else unit
            item = _new_item(destination.number, title, owner, keeper, source,
                             {"producer": producer, "unit": unit_name, "latest_status": words, "evidence": evidence,
                              "item_type": item_type}, reviews=(review_key,), requested_by=requested_by)
            _require_active_producers((item.producer,), staff.authority_snapshot())
            if isinstance(reserved, NextNumber):
                store.reserve_number(destination.number)
            destination = _save_review_reservation(reservation, destination)
            with _assign_review_keys(store, item.id, item.reviews, rows):
                _save(store, item)
            return destination


class QuestionFiling(Enum):
    LIVE = "file a current question"
    HISTORY = "migrate a question"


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
    OTHER = "ordinary item action"


type QuestionTransition = tuple[QuestionItemKind, ItemState, QuestionMove, ItemState]

_QUESTION_TRANSITIONS: frozenset[QuestionTransition] = frozenset({
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.NATE_ANSWER, ItemState.WORKING),
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.WITHDRAW, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.WORKING, QuestionMove.WITHDRAW, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.CLOSE, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.WORKING, QuestionMove.CLOSE, ItemState.CLOSED),
    *((QuestionItemKind.TO_NATE, state, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED) for state in ItemState),
    (QuestionItemKind.TO_NATE, ItemState.ANSWERED, QuestionMove.READ, ItemState.WORKING),
    # List 2495: Mark read on the last open answer ends the question.
    (QuestionItemKind.TO_NATE, ItemState.ANSWERED, QuestionMove.READ, ItemState.CLOSED),
    (QuestionItemKind.TO_NATE, ItemState.CLOSED, QuestionMove.REOPEN, ItemState.NEW),
    (QuestionItemKind.TO_NATE, ItemState.CLOSED, QuestionMove.REOPEN, ItemState.ANSWERED),
    (QuestionItemKind.TO_NATE, ItemState.NEW, QuestionMove.FOLLOW_UP, ItemState.WORKING),
    (QuestionItemKind.FROM_NATE, ItemState.ANSWERED, QuestionMove.READ, ItemState.CLOSED),
    (QuestionItemKind.FROM_NATE, ItemState.CLOSED, QuestionMove.REPLY, ItemState.ANSWERED),
    (QuestionItemKind.FROM_NATE, ItemState.CLOSED, QuestionMove.FILE, ItemState.ANSWERED),
    *((kind, ItemState.WORKING, QuestionMove.REPLY, ItemState.ANSWERED) for kind in QuestionItemKind),
    *((kind, ItemState.ANSWERED, QuestionMove.FOLLOW_UP, ItemState.WORKING) for kind in QuestionItemKind),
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


def _require_question_move(item: ListItem, move: QuestionMove, state: ItemState) -> None:
    if state is ItemState.ANSWERED and state is not item.state and not _is_question_type(item):
        raise ListError("Only a question can be Answered.")
    if (isinstance(kind := item.question_kind, QuestionItemKind) and state is not item.state
            and (kind, item.state, move, state) not in _QUESTION_TRANSITIONS):
        raise ListError("Close a question only from New or Working state." if move is QuestionMove.CLOSE
                        else "You cannot set a question's state directly.")
    if (move in (QuestionMove.CLOSE, QuestionMove.CLOSE_WITHOUT_ANSWER)
            and ItemMark.NEEDS_ME in item.marks and _is_question_type(item)
            and not (move is QuestionMove.CLOSE_WITHOUT_ANSWER and is_refusal_question(item))
            and (item.question_kind, item.state) != (QuestionItemKind.TO_NATE, ItemState.NEW)):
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
    conversation = item.conversation
    if conversation is None or conversation.turn is list_exchange.ConversationTurn.CLOSED:
        return item
    replies = conversation.replies()
    cancelled = frozenset(message.id for message in conversation.messages
                          if message.recipient is not None and message.id not in replies)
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
    if not update_registration.is_refusal_question_file(prompt.source_key.rsplit("/", 1)[-1]):
        return None
    return prompt.source_key, prompt.exchange_id


def is_refusal_question(item: ListItem) -> bool:
    """Identify a Studio refusal from its saved List prompt."""
    return _refusal_prompt(item) is not None


def refusal_studio_item(record: update_registration.QuestionRecord, *, sources: list[Path] | None = None,
                        require_receipt: bool = True) -> tuple[investigation.ListDestination, ListItem] | None:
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
    item = load(destination.keeper, identity, sources=sources)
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


@contextmanager
def _studio_refusal(keeper: staff.StaffId, identity: str, enabled: bool, *,
                    close_moved: bool = False, allow_unreadable: bool = False
                    ) -> Generator[update_registration.QuestionRecord | None]:
    prompt = _refusal_prompt(load(keeper, identity)) if enabled else None
    if prompt is None:
        yield None
        return
    key, episode = prompt
    _, owner_text, filename = key.split("/", 2)
    owner = staff_id(owner_text, "question owner")
    with update_registration.wrap_question_locks(owner):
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
        at_item = (linked is not None and same_destination(linked[0], investigation.ListDestination(keeper, linked[1].number))
                   and linked[1].id == identity and _refusal_prompt(linked[1]) == prompt)
        if not at_item and not close_moved:
            yield None
            return
        yield record
        if at_item:
            update_registration.file_studio_refusal_end(record, members)


def close_refusal_from_for_you(owner: staff.StaffId, filename: str, episode: str) -> None:
    """Close the refusal shown on the card and its Studio item if it has one."""
    with update_registration.wrap_question_locks(owner):
        record = _read_list_question_source(owner, filename, staff.snapshot())
        if (not isinstance(record, update_registration.QuestionRecord) or "permission_refusals" not in record.item
                or update_registration.staff_question_exchange_id(record.item) != episode):
            raise ListError("The refusal question changed. Refresh For you.")
        if record.status == "closed":
            return
        saved = refusal_studio_item(record, require_receipt=False)
        prompt = (update_registration.staff_question_source_key(record), episode)
        if saved is not None and saved[1].state is not ItemState.CLOSED and _refusal_prompt(saved[1]) == prompt:
            _ = close(saved[0].keeper, saved[1].id, "Closed in For you.", source=PAGE_SOURCE)
            return
        try:
            with update_registration.save_studio_refusal_end(record, now(), PAGE_SOURCE):
                pass
        except update_registration.RegistrationFailure as error:
            raise ListError(str(error)) from error


_NO_ACKNOWLEDGED_EXCHANGES: frozenset[ReturnedAnswerId] = frozenset()


def question_filing_state(exchanges: Sequence[list_exchange.Exchange], filing: QuestionFiling, *,
                          acknowledged: frozenset[ReturnedAnswerId] = _NO_ACKNOWLEDGED_EXCHANGES) -> ItemState:
    """Use the same native question state for a save and a preview."""
    prompt = _native_prompt(exchanges)
    historical = filing is QuestionFiling.HISTORY
    if native_question_kind(prompt) is QuestionItemKind.TO_NATE:
        if prompt.answer is list_exchange.QuestionWithoutAnswer.OPEN:
            return ItemState.NEW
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
                        origin: NativeQuestionItem | NoQuestionItem, *, closing_source: str = "the List") -> ListItem:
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
    state = question_filing_state(exchanges, mode, acknowledged=acknowledged)
    if item.state is ItemState.CLOSED and state is not ItemState.ANSWERED:
        return item
    words = ("Closed when questions became items" if historical and origin.kind is QuestionItemKind.TO_NATE
             else "Question closed.")
    moment = now()
    waiting = origin.kind is QuestionItemKind.TO_NATE and state is ItemState.NEW
    target = item.state if waiting and item.state in MARKABLE_STATES else state
    source = closing_source if target is ItemState.CLOSED else PAGE_SOURCE
    item = _move_question(item, QuestionMove.FILE, target, moment, source, closing_words=words)
    if waiting:
        return _record_marks(item, item.marks | {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
    return item


def project_question_migration(item: ListItem, exchanges: tuple[list_exchange.FiledExchange, ...] = (), *,
                               submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY
                               ) -> ListItem:
    """Project the question migration without saving it."""
    if exchanges:
        item = _with_filed_exchanges(item, exchanges, QuestionFiling.HISTORY, submission_question)
    origin = item.native_question
    if origin is NoQuestionItem.ORDINARY:
        if (item.report is NoListReport.ABSENT and item.keyless_question_kind is NoQuestionItem.ORDINARY
                and isinstance(submission_question, NativeQuestionItem)
                and submission_question in native_question_origins(item.filed_exchanges)):
            return _file_question_kind(item, item, QuestionFiling.HISTORY, submission_question)
        return item
    if work_type(item):
        return item
    if (origin.kind is QuestionItemKind.FROM_NATE and item.state is ItemState.CLOSED
            and any(isinstance(answer, str) or answer.source_key == origin.source_key for answer in unread_answer_ids(item))):
        return _move_question(item, QuestionMove.FILE, ItemState.ANSWERED, now(), PAGE_SOURCE)
    return item


def _with_filed_exchanges(item: ListItem, exchanges: tuple[list_exchange.FiledExchange, ...],
                          filing: QuestionFiling,
                          submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY, *,
                          closing_source: str = "the List") -> ListItem:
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
            if answer.read is list_exchange.AnswerRead.UNREAD and isinstance(answer.time, datetime):
                author = current.answerer
                source = author.name if isinstance(author, list_exchange.RecordedAnswerer) else author
                returns.append(ItemChange(answer.time, ReturnedAnswer(ReturnedAnswerId(*key), answer.text), source))
    changed = replace(item, filed_exchanges=tuple(saved.values()))
    if returns:
        returns.sort(key=lambda entry: entry.time)
        latest = returns[-1].time
        unread_since = max(item.unread_since, latest) if isinstance(item.unread_since, datetime) else latest
        changed = replace(changed, log=(*item.log, *returns), updated=max(item.updated, latest), unread_since=unread_since)
    studio_refusal_close = closing_source == PAGE_SOURCE and any(
            _is_closed_staff_prompt(exchange)
            and update_registration.is_refusal_question_file(exchange.source_key.rsplit("/", 1)[-1])
            for exchange in exchanges) and not has_open_question_to_nate(changed)
    if studio_refusal_close and ends_wait:
        changed = _record_marks(changed, changed.marks - {ItemMark.NEEDS_ME}, now(), PAGE_SOURCE)
    origin = item.native_question
    if not _is_question_type(item) and (work_type(item) or not isinstance(submission_question, NativeQuestionItem)):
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
        return _file_question_kind(changed, item, filing, submission_question, closing_source=closing_source)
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
            changed = _move_question(changed, move, ItemState.NEW, moment, PAGE_SOURCE)
            return _record_marks(changed, changed.marks | {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
        if _waits_for_question_followup(changed):
            if (changed.state is ItemState.ANSWERED
                    or changed.state is ItemState.NEW and is_refusal_reopening(prompt)):
                return _move_question(changed, QuestionMove.FOLLOW_UP, ItemState.WORKING, now(), PAGE_SOURCE)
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
    if returns and (item.state is ItemState.WORKING or
                    item.state is ItemState.CLOSED and origin.kind is QuestionItemKind.FROM_NATE):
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
    destination: investigation.ListDestination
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
    return ExchangeDestination(investigation.ListDestination(staff_id(keeper, "List keeper"), int(number)), mode == "new")


def _save_exchange_reservation(path: Path, destination: investigation.ListDestination, mode: Literal["new", "linked"]) -> None:
    write_text_atomic(path, f"{mode} {destination.keeper}/L{destination.number}\n", new_file_mode=0o600)


def _exchange_path(key: str) -> Path:
    return record_store.state_root() / ".list-exchanges" / hashlib.sha256(key.encode()).hexdigest()


def exchange_reservation(key: str) -> ExchangeDestination | NextNumber:
    reservation = _exchange_path(key)
    journal = reservation.parent.parent / ".list-exchange-allocation"
    allocation = _read_exchange_allocation(journal)
    if isinstance(allocation, ExchangeAllocation) and allocation.digest == reservation.name:
        return ExchangeDestination(_allocated_destination(allocation, reservation), True)
    return _exchange_reservation(reservation)


def exchange_filing_started(key: str) -> bool:
    """Check for changes or receipts from an earlier List filing."""
    path = _exchange_path(key)
    return any(record_store.saved_path_exists(path.with_suffix(suffix)) for suffix in (".pending", ".saved"))


@dataclass(frozen=True)
class LockedExchangeSource:
    key: str
    reservation: Path


@contextmanager
def lock_exchange_source(key: str) -> Generator[LockedExchangeSource]:
    reservation = _exchange_path(key)
    reservation.parent.mkdir(parents=True, exist_ok=True)
    with exclusive(reservation.with_suffix(".lock")), record_store.list_destination_lock():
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
    reservation = _exchange_path(key)
    if sources is not None:
        sources.append(reservation.with_suffix(".pending"))
    return _read_pending_exchanges(reservation)


def exchange_history(key: str) -> tuple[list_exchange.FiledExchange, ...]:
    """Read the destination row and any changes that still need a receipt."""
    reservation = _exchange_path(key)
    destination = _exchange_reservation(reservation)
    saved: tuple[list_exchange.FiledExchange, ...] = ()
    if isinstance(destination, ExchangeDestination):
        keeper, identity = destination.destination.keeper, f"L{destination.destination.number}"
        path = _store(keeper).path(identity)
        if record_store.saved_path_exists(path):
            row = load(keeper, identity)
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


def _exchange_receipt_line(destination: investigation.ListDestination, exchange: list_exchange.FiledExchange) -> str:
    return f"{destination.keeper}/L{destination.number} {_exchange_digest(exchange)}"


def _exchange_receipts(key: str, sources: list[Path] | None = None) -> tuple[tuple[investigation.ListDestination, str], ...]:
    return _read_exchange_receipts(_exchange_path(key).with_suffix(".saved"), sources)


def _read_exchange_receipts(path: Path, sources: list[Path] | None = None
                            ) -> tuple[tuple[investigation.ListDestination, str], ...]:
    if sources is not None:
        sources.append(path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if record_store.saved_path_exists(path):
            raise
        return ()
    receipts: list[tuple[investigation.ListDestination, str]] = []
    for line in lines:
        match = re.fullmatch(r"([^ /]+)/L([1-9][0-9]*) ([a-f0-9]{64})", line)
        if match is not None:
            keeper, number, digest = match.groups()
            if keeper in (".", ".."):
                continue
            destination = investigation.ListDestination(staff.StaffId(keeper), int(number))
            if sources is not None:
                sources.append(folder(destination.keeper))
            receipts.append((destination, digest))
    return tuple(receipts)


def confirmed_exchanges(key: str, destination: investigation.ListDestination,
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
    destination: investigation.ListDestination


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
    destination = investigation.ListDestination(staff_id(keeper, "List keeper"), int(number_text))
    return ExchangeAllocation(digest, destination)


def _recover_exchange_allocation(store: record_store.NumberedRecords, journal: Path) -> ExchangeAllocation | NextNumber:
    """Finish the number reservation from durable allocation metadata."""
    allocation = _read_exchange_allocation(journal)
    if isinstance(allocation, NextNumber):
        return allocation
    reservation = journal.parent / ".list-exchanges" / allocation.digest
    destination = _allocated_destination(allocation, reservation)
    sync_folder(journal.parent)
    reserved_store = _store(destination.keeper)
    if list_folder_identity(store.owner) != list_folder_identity(destination.keeper):
        with reserved_store.locked():
            _finish_exchange_allocation(reserved_store, destination, reservation, journal)
    else:
        _finish_exchange_allocation(reserved_store, destination, reservation, journal)
    return allocation


def _allocated_destination(allocation: ExchangeAllocation, reservation: Path) -> investigation.ListDestination:
    previous = _exchange_reservation(reservation)
    if isinstance(previous, ExchangeDestination):
        if not previous.reserved_new_item or not same_destination(previous.destination, allocation.destination):
            raise ListError(f"{reservation}: the exchange already has a different reservation")
        return previous.destination
    return allocation.destination


def _finish_exchange_allocation(store: record_store.NumberedRecords, destination: investigation.ListDestination,
                                reservation: Path, journal: Path) -> None:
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
        destination = investigation.ListDestination(store.owner, store.next_number())
        write_text_atomic(journal, f"{reservation.name} {destination.keeper}/L{destination.number}\n",
                          new_file_mode=0o600)
        _ = _recover_exchange_allocation(store, journal)
        return ExchangeDestination(destination, True)


_NO_UNRESOLVED_REPLIES: frozenset[str] = frozenset()


def _exchange_list_destinations(key: str, rows: tuple[ScannedListRow, ...]) -> tuple[investigation.ListDestination, ...]:
    return tuple(row.destination for row in rows if (
        any(exchange.source_key == key for exchange in row.item.filed_exchanges)
        or key in row.item.reviews
        or isinstance(row.item.report, ListReport) and row.item.report.evidence_key == key
        or isinstance(row.item.native_question, NativeQuestionItem) and row.item.native_question.source_key == key
    ))


def _read_question_route_log(log: str, number: int) -> Iterator[ItemChange]:
    def read(first_or_second: str) -> ItemChange:
        change = _read_log_line(first_or_second.removesuffix("\r"), number,
                                lambda value: _read_schedule(value, series_run_limit))
        _validate_log_source(change.source)
        _validate_time(change.time)
        return change

    first, _, rest = log.partition("\n")
    if first.startswith("- {"):
        entry = _json_fields(cast(object, json.loads(first[2:])))
        if entry.get("action") == "Added":
            # The source and evidence determine the route for an Added entry.
            source = _field_text(entry["source"], "log source")
            _validate_log_source(source)
            time = _required_time(_field_text(entry["time"], "log time"))
            _validate_time(time)
            fields = _json_fields(entry["fields"])
            evidence = _field_text(fields.get("evidence", ""), "evidence")
            yield ItemChange(time, FieldChange("Added", {"evidence": evidence}), source)
        else:
            yield read(first)
    else:
        yield read(first)
    if rest:
        yield read(rest.partition("\n")[0])


def scan_exchange_destinations(key: str, *, linked: investigation.ListDestination | NextNumber = NextNumber.AVAILABLE
                               ) -> tuple[ScannedListRow, ...]:
    """Read the List. Skip a damaged row only if its saved routes exclude this source."""
    def unrelated(keeper: staff.StaffId, identity: str) -> bool:
        try:
            destination = investigation.ListDestination(keeper, int(identity[1:]))
            reserved = exchange_reservation(key)
            if (isinstance(linked, investigation.ListDestination) and same_destination(linked, destination)
                    or isinstance(reserved, ExchangeDestination) and same_destination(reserved.destination, destination)):
                return False
            fields, body = _store(keeper).read(identity)
            reviews = _review_keys(cast(object, json.loads(fields.get("reviews", "[]"))))
            _validate_review_keys(reviews)
            exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
            report = _read_report(fields.get("report", ""), fields.get("report_review_key", ""))
            if "question_kind" in fields and "question_source_key" not in fields:
                _ = QuestionItemKind(fields["question_kind"])
            else:
                _ = _read_native_question(fields, exchanges)
            if (int(fields["number"]) != destination.number or key in reviews
                    or any(exchange.source_key == key for exchange in exchanges)
                    or fields.get("question_source_key") == key):
                return False
            if isinstance(report, ListReport):
                return key not in (report.evidence_key, report.original_evidence_key)
            _, log = _item_sections(fields, body)
            original = _original_question_link(_read_question_route_log(log, destination.number))
            origin = question_origin_from_link(original)
            return original != key and (not isinstance(origin, NativeQuestionItem) or origin.source_key != key)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return False

    return scan_list_records(skip_unreadable=unrelated)


class ReservedNewExchangeRow(Enum):
    CREATE = "create a List row at the reserved number"


@dataclass(frozen=True)
class ExistingExchangeRow:
    item: ListItem


def file_exchanges(source: LockedExchangeSource, exchanges: tuple[list_exchange.Exchange, ...], title: str, *,
                   linked: investigation.ListDestination | NextNumber,
                   owner: staff.StaffId, members: staff.StaffSnapshot,
                   question_filing: QuestionFiling = QuestionFiling.LIVE,
                   unresolved_reply_ids: frozenset[str] = _NO_UNRESOLVED_REPLIES,
                   submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY) -> investigation.ListDestination:
    """Save one source and publish its receipt after the List row is durable."""
    key, reservation = source.key, source.reservation
    if not exchanges or any(exchange.source_key != key for exchange in exchanges):
        raise ListError("File one exchange source at a time.")
    filed = tuple(list_exchange.FiledExchange.from_exchange(exchange) for exchange in exchanges)
    rows = scan_exchange_destinations(key, linked=linked)
    journal = reservation.parent.parent / ".list-exchange-allocation"
    allocation = _read_exchange_allocation(journal)
    if isinstance(allocation, ExchangeAllocation) and allocation.digest == reservation.name:
        store = _store(allocation.destination.keeper)
        with store.locked():
            _ = _recover_exchange_allocation(store, journal)
    reserved = _exchange_reservation(reservation)
    known: list[investigation.ListDestination] = []
    if isinstance(reserved, ExchangeDestination):
        known.append(reserved.destination)
    if isinstance(linked, investigation.ListDestination):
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
    if isinstance(linked, investigation.ListDestination) and isinstance(reserved, NextNumber):
        if record_store.saved_path_exists(journal):
            keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
            if keeper is None:
                raise ListError("The List keeper is unavailable.")
            with _list_allocation(_store(keeper.id)):
                reserved = _exchange_reservation(reservation)
    if isinstance(linked, investigation.ListDestination):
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
        reserved = _reserve_exchange_number(_store(route.keeper), reservation)
    destination = reserved.destination
    store = _store(destination.keeper)
    with store.locked():
        identity = f"L{destination.number}"
        new_row = reserved.reserved_new_item and not record_store.saved_path_exists(store.path(identity))
        filing_row = ReservedNewExchangeRow.CREATE if new_row else ExistingExchangeRow(load(destination.keeper, identity))
        if (isinstance(filing_row, ExistingExchangeRow) and filing_row.item.conversation is not None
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
                              destination: investigation.ListDestination, row: ReservedNewExchangeRow | ExistingExchangeRow,
                              filed: tuple[list_exchange.FiledExchange, ...], title: str, owner: staff.StaffId,
                              members: staff.StaffSnapshot, *, question_filing: QuestionFiling,
                              unresolved_reply_ids: frozenset[str],
                              submission_question: NativeQuestionItem | NoQuestionItem = NoQuestionItem.ORDINARY,
                              withdrawal: QuestionCloseOnFiling, closing_source: str = "the List"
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
                or submission_question not in native_question_origins(candidate)):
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
            before_filing, candidate, question_filing, submission_question, closing_source=closing_source))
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
        item = _save_linked_exchanges(store, row.item, changed.item)
    else:
        item = _save_new_exchanges(store, destination.number, title, owner, report_route(owner, members),
                                   candidate, question_filing, members, closing_source=closing_source)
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


def _save_linked_exchanges(store: record_store.NumberedRecords, item: ListItem, changed: ListItem) -> ListItem:
    if changed != item:
        with _keep_list_projection_on_error(store, store.path(item.id)):
            _save(store, changed)
    else:
        sync_folder(store.folder())
    return changed


def _save_new_exchanges(store: record_store.NumberedRecords, number: int, title: str, owner: staff.StaffId,
                        route: ReportRoute, exchanges: tuple[list_exchange.FiledExchange, ...], filing: QuestionFiling,
                        members: staff.StaffSnapshot, *,
                        closing_source: str) -> ListItem:
    first = exchanges[0]
    kind = native_question_kind(first)
    requested_by: ListRequester = RequestedBy.NATE
    if kind is QuestionItemKind.TO_NATE and (asker := _native_prompt(exchanges).asker) is not list_exchange.Nate.USER:
        requested_by = filing_requester(asker, members)
    item = _new_item(number, title, owner, store.owner, PAGE_SOURCE,
                     {"producer": route.producer, "unit": route.unit}, requested_by=requested_by)
    _require_active_producers((item.producer,), staff.authority_snapshot())
    origin = NativeQuestionItem(kind, first.source_key) if isinstance(kind, QuestionItemKind) else kind
    item = _with_filed_exchanges(replace(item, unread_since=NoTimestamp.UNSET), exchanges, filing, origin,
                                 closing_source=closing_source)
    with _keep_list_projection_on_error(store, store.path(item.id)):
        _save(store, item)
    return item


@dataclass(frozen=True)
class KeylessQuestionItem:
    item: ListItem

    @property
    def candidate_origins(self) -> frozenset[NativeQuestionItem]:
        return frozenset(origin for origin in native_question_origins(self.item.filed_exchanges)
                         if origin.kind is self.item.keyless_question_kind)


def _read_keyless_question(store: record_store.NumberedRecords, identity: str, fields: dict[str, str],
                           body: str, *, allowance: Callable[[], int] | None = None) -> KeylessQuestionItem:
    exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
    kind = QuestionItemKind(fields["question_kind"])
    item = _decode_item(store, fields, body, exchanges, NoQuestionItem.ORDINARY,
                        keyless_kind=kind, allowance=allowance)
    return KeylessQuestionItem(_checked_item(identity, item))


def convert_legacy_question_source(keeper: staff.StaffId, identity: str,
                                   resolve: Callable[[KeylessQuestionItem], NativeQuestionItem | NoQuestionItem]) -> bool:
    """Save the resolved source and read marks under the List lock."""
    store = _store(keeper)
    with store.locked():
        fields, body = store.read(identity)
        if "question_kind" not in fields or "question_source_key" in fields:
            return True
        row = _read_keyless_question(store, identity, fields, body)
        origin = resolve(row)
        if not isinstance(origin, NativeQuestionItem):
            return False
        fields["question_source_key"] = origin.source_key
        if marks := _acknowledged_replies(row.item):
            fields["legacy_read_replies"] = _write_legacy_reply_marks(marks)
        _ = _read_item(store, identity, fields, body)
        with _keep_list_projection_on_error(store, store.path(identity)):
            _write_projected_list_item(store, identity, fields, body)
        return True


def migrate_question_item(keeper: staff.StaffId, identity: str, origin: NativeQuestionItem | NoQuestionItem) -> None:
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
        changed = project_question_migration(item, submission_question=origin)
        if changed != item:
            with _keep_list_projection_on_error(store, store.path(identity)):
                _save(store, changed)


def investigation_report_kind(record: investigation.Investigation) -> ReportKind | NoListReport:
    match record.purpose:
        case investigation.InvestigationPurpose.BUG_REPORT | investigation.InvestigationPurpose.MOVING_LEGACY_BUG:
            return ReportKind.BUG
        case investigation.InvestigationPurpose.ENHANCEMENT:
            return ReportKind.ENHANCEMENT
        case investigation.InvestigationPurpose.TASK:
            return ReportKind.TASK
        case investigation.InvestigationPurpose.LIST_INVESTIGATION:
            return ReportKind.INVESTIGATION
        case investigation.InvestigationPurpose.INVESTIGATE:
            return NoListReport.ABSENT


def report_from_investigation(record: investigation.Investigation, kind: ReportKind, key: str) -> ListReport:
    words = record.question.removeprefix("Enhancement: ") if kind is ReportKind.ENHANCEMENT else record.question
    return ListReport(kind, key, words, record.submission_scope or NoReportScope.NATIVE_RECORD)


def file_investigation_report(
    record: investigation.Investigation, report_kind: ReportKind, members: staff.StaffSnapshot, *,
    route: review_submissions.ListFilingRoute | review_submissions.NoListFiling,
    reservation: Path | NextNumber, source: str,
) -> investigation.ListDestination:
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


def verify_investigation_move(record: investigation.Investigation, destination: investigation.ListDestination) -> None:
    kind = ReportKind.BUG if record.kind is investigation.InvestigationKind.BUG else ReportKind.INVESTIGATION
    verify_report_destination(destination, report_from_investigation(record, kind,
                              f"investigation/{record.owner}/{record.id}"))


@dataclass(frozen=True)
class ReportRoute:
    keeper: staff.StaffId
    producer: staff.StaffId
    unit: str


def report_route(owner: staff.StaffId, members: staff.StaffSnapshot, *,
                 destination: investigation.ListDestination | investigation.NoListDestination =
                 investigation.NoListDestination.ABSENT) -> ReportRoute:
    """Find the keeper, producer and unit for a report without a saved route."""
    from scripts.production import producer_map

    keeper = record_store.list_keeper(conf.read_or_repository("console"), members)
    if isinstance(destination, investigation.ListDestination):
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
        yield report.id


def finish_cli_investigation(path: Path, members: staff.StaffSnapshot) -> None:
    from scripts.review_links import review_submissions

    owner = investigation.review_owner(path)
    member = members.by_id(owner)
    name = member.name if member is not None else owner
    _ = investigation.file_on_list(path, lambda current: file_investigation_report(
        current, ReportKind.INVESTIGATION, members, route=review_submissions.NoListFiling(),
        reservation=NextNumber.AVAILABLE, source=f"{name} via investigation file"))


def move_review_bugs(members: staff.StaffSnapshot) -> list[investigation.ListDestination]:
    """Move every open Review Bug once and retain its native evidence."""
    from scripts.review_links import review_submissions

    moved: list[investigation.ListDestination] = []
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

            def file_moved(current: investigation.Investigation) -> investigation.ListDestination:
                destination = file_investigation_report(
                    current, ReportKind.BUG, members, route=review_submissions.NoListFiling(),
                    reservation=NextNumber.AVAILABLE, source="moved from Review")
                moved.append(destination)
                return destination

            _ = investigation.file_on_list(path, file_moved, mode=investigation.ListFilingMode.MOVE_BUG, resume_move=True)
    return moved


def move_review_waits(root: Path, members: staff.StaffSnapshot) -> list[investigation.ListDestination]:
    """File open Review waits and leave a destination in each source log."""
    from scripts.review_links import review_items

    move_wait = cast(Callable[[Path, review_items.ReviewItem, staff.StaffSnapshot, bool],
                             investigation.ListDestination | investigation.NoListDestination],
                     import_module('scripts.review_links.review_actions').move_wait_to_list)
    moved: list[investigation.ListDestination] = []
    for item in review_items.read(root, members=members):
        if (review_items.can_move_wait(item)
                or review_items.pending_list_move(item) is investigation.ListFilingMode.MOVE_WAIT):
            destination = move_wait(root, item, members, True)
            if isinstance(destination, investigation.ListDestination):
                moved.append(destination)
    return moved


class NewReportItem(Enum):
    ALLOCATE = "allocate a report without selecting a linked item"


def _report_destination(rows: tuple[ScannedListRow, ...], evidence_key: str,
                        scope: str | NoReportScope = NoReportScope.NATIVE_RECORD, *, requires_closed_link: bool = False
                        ) -> ScannedListRow | investigation.NoListDestination:
    candidates = [row for row in rows if isinstance(report := row.item.report, ListReport)
                  and (report.evidence_key == evidence_key or scope and report.submission_scope == scope)]
    if requires_closed_link:
        candidates = [row for row in candidates if row.item.state is not ItemState.CLOSED or evidence_key in row.item.reviews]
    if len(candidates) > 1 and any(isinstance(report := row.item.report, ListReport) and report.original_evidence_key
                                  for row in candidates):
        # A join can keep two reports for the same change. Prefer the review link holder.
        holders = [row for row in candidates if evidence_key in row.item.reviews]
        if chosen := _change_key_holder(holders or candidates, evidence_key):
            return chosen
    if not candidates:
        candidates = [row for row in rows if row.item.report is NoListReport.ABSENT
                      and row.item.state != ItemState.CLOSED and evidence_key in row.item.reviews]
    if len(candidates) > 1:
        raise ListError("The report has two List destinations.")
    return candidates[0] if candidates else investigation.NoListDestination.ABSENT


def verify_report_destination(destination: investigation.ListDestination, report: ListReport) -> None:
    with record_store.list_destination_lock():
        row = _report_destination(scan_list_records(), report.evidence_key, report.submission_scope)
        if (not isinstance(row, ScannedListRow) or not same_destination(row.destination, destination)
                or not isinstance(row.item.report, ListReport) or row.item.report.kind is not report.kind):
            raise ListError(f"Cannot confirm the report source for L{destination.number}.")


def has_legacy_bug_report(evidence_key: str, scope: str) -> bool:
    """Check whether the List write of a legacy Bug move already succeeded."""
    return any(isinstance(report := entry.item.report, ListReport) and report.kind is ReportKind.BUG
               and (report.evidence_key == evidence_key or scope and report.submission_scope == scope)
               for entry in scan_list_records())


def moved_report_candidate(keeper: staff.StaffId, evidence_key: str) -> investigation.ListDestination:
    """Select a marker number without reserving it before the source check."""
    store = _store(keeper)
    with record_store.list_destination_lock():
        existing = _report_destination(scan_list_records(), evidence_key)
        if isinstance(existing, ScannedListRow):
            return existing.destination
        with store.locked(check=store.require_list_keeper):
            number = store.next_number()
        return investigation.ListDestination(keeper, number)


def _with_change_verdict(item: ListItem, key: str, words: str) -> ListItem:
    previous = next((saved for entry in reversed(item.log) if isinstance(saved := entry.what, ChangeVerdict)
                     and saved.evidence_key == key), None)
    if previous is not None and picture_links.same_words(previous.words, words):
        return item
    moment = now()
    return replace(item, log=(*item.log, ItemChange(moment, ChangeVerdict(key, words), _CHANGE_VERDICT_SOURCE)),
                   updated=moment)


def _change_key_holder(rows: Iterable[ScannedListRow], key: str) -> ScannedListRow | None:
    """Prefer an existing report for this key, then an open item without a report."""
    def priority(row: ScannedListRow) -> tuple[bool, bool, bool, int]:
        report = row.item.report
        return (not (isinstance(report, ListReport) and report.evidence_key == key),
                row.item.state is ItemState.CLOSED, report is not NoListReport.ABSENT, row.item.number)

    return min(rows, key=priority, default=None)


@dataclass(frozen=True)
class _ChangeVerdictFiling:
    """Keep the selected item and the scan taken under the List destination lock."""

    target: ScannedListRow
    words: str
    rows: tuple[ScannedListRow, ...]


def file_change_verdict_report(saved_identity: str, key: str, words: str, *, title: str
                               ) -> investigation.ListDestination | investigation.NoListDestination:
    """File a failed verdict on the link holder or the saved open item."""
    report = ListReport(ReportKind.CHANGE, key, words if words.strip() else title)
    with record_store.list_destination_lock():
        rows = scan_list_records()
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
                           unit=row.item.unit, source=_CHANGE_VERDICT_SOURCE, retry=ReportRetry.UPDATE,
                           reservation=_ChangeVerdictFiling(row, words, rows))


def apply_linked_change_fault(keeper: staff.StaffId, identity: str, key: str, attempt: str, words: str) -> None:
    """Record the verdict words and return the linked item to Working once."""
    store = _store(keeper)
    receipt = PageRequest('change-verdict:' + attempt, ReportVerdict.NOT_FIXED, '')
    with store.locked():
        item = load(keeper, identity)
        if previous_page_request(item, receipt) is not NoPageRequest.ABSENT:
            sync_folder(store.folder())
            return
        _open(item)
        if key not in item.reviews or item.state is ItemState.SCHEDULED:
            raise ListError(f'{identity}: The change no longer belongs to an active item.')
        moment = now()
        if ItemMark.NEEDS_ME in item.marks:
            changed = _record_marks(item, item.marks - {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
        else:
            changed = _start_working(item, moment, PAGE_SOURCE) if item.state is not ItemState.WORKING else item
        log = (*changed.log, ItemChange(moment, receipt, PAGE_SOURCE))
        if words.strip():
            log += (ItemChange(moment, ChangeVerdict(key, words), _CHANGE_VERDICT_SOURCE),)
        _save(store, replace(changed, updated=moment, log=log))


def file_report(keeper: staff.StaffId, report: ListReport, title: str, *, owner: ItemOwner,
                producer: staff.StaffId, unit: str | ReviewListUnit, source: str,
                reservation: Path | NextNumber | investigation.ListDestination |
                             investigation.PendingListMove | NewReportItem | _ChangeVerdictFiling = NextNumber.AVAILABLE,
                state: ItemState = ItemState.NEW,
                retry: ReportRetry = ReportRetry.KEEP,
                before_write: Callable[[investigation.ListDestination], None] | None = None,
                requires_closed_link: bool = False,
                requested_by: ListRequester = RequestedBy.NATE) -> investigation.ListDestination:
    """File a report without moving an existing review link."""
    with record_store.list_destination_lock(), ExitStack() as locks:
        verdict = reservation if isinstance(reservation, _ChangeVerdictFiling) else None
        if verdict is not None:
            rows = verdict.rows
            existing = verdict.target
            reserved = verdict.target.destination
        else:
            rows = scan_list_records()
            existing = _report_destination(rows, report.evidence_key, report.submission_scope,
                                           requires_closed_link=requires_closed_link)
            reserved = NextNumber.AVAILABLE
        if isinstance(reservation, Path):
            links = tuple(row.destination for row in rows if report.evidence_key in row.item.reviews)
            verified = ((existing.destination,) if isinstance(existing, ScannedListRow)
                        and isinstance(existing.item.report, ListReport) and existing.item.report.kind is report.kind
                        else ())
            reserved = review_reservation(reservation, source_destinations=verified, current_links=links)
            if isinstance(reserved, NextNumber) and not verified and isinstance(existing, ScannedListRow) and (
                    list_folder_identity(existing.keeper) != list_folder_identity(keeper)):
                raise ListError("The report link conflicts with the saved List route.")
        elif isinstance(reservation, investigation.PendingListMove):
            reserved = (reservation.destination if isinstance(reservation.destination, investigation.ListDestination)
                        else NextNumber.AVAILABLE)
        elif isinstance(reservation, (NextNumber, investigation.ListDestination)):
            reserved = reservation
        if isinstance(reserved, investigation.ListDestination):
            if isinstance(existing, ScannedListRow) and not same_destination(existing.destination, reserved):
                raise ListError("The selected List destination conflicts with the saved report.")
            keeper = reserved.keeper
            identity = f"L{reserved.number}"
            may_create = isinstance(reservation, (Path, investigation.PendingListMove))
            candidates = ((load(keeper, identity),) if not may_create
                          or record_store.saved_path_exists(_store(keeper).path(identity)) else ())
        elif isinstance(existing, ScannedListRow):
            if not isinstance(reservation, Path) or isinstance(existing.item.report, ListReport):
                keeper = existing.keeper
            candidates = (existing.item,)
        else:
            candidates = ()
        store = _store(keeper)
        if isinstance(reserved, NextNumber) and not candidates:
            _ = locks.enter_context(_list_allocation(store))
        else:
            _ = locks.enter_context(store.locked())
            candidates = tuple(load(keeper, candidate.id) for candidate in candidates)
        previous = next(iter(candidates), None)
        if ((requires_closed_link or verdict is not None) and previous is not None
                and previous.state is ItemState.CLOSED and report.evidence_key not in previous.reviews):
            raise ListError(f"{previous.id} closed before the verdict saved. Try again.")
        saved = previous.report if previous is not None else NoListReport.ABSENT
        report_elsewhere = verdict is not None and any(
            row.item.id != verdict.target.item.id and isinstance(other := row.item.report, ListReport)
            and other.evidence_key == report.evidence_key for row in rows
        )
        matching = isinstance(saved, ListReport) and (
            saved.evidence_key == report.evidence_key
            or bool(report.submission_scope and saved.submission_scope == report.submission_scope)
        )
        if previous is not None and isinstance(saved, ListReport) and matching:
            item = previous
            if (not report_elsewhere and retry is ReportRetry.UPDATE and saved.kind is report.kind
                    and saved.evidence_key == report.evidence_key):
                words = saved.words if picture_links.same_words(saved.words, report.words) else report.words
                updated_report = replace(saved, words=words, validation_log=report.validation_log)
                if updated_report != saved:
                    item = replace(item, report=updated_report, updated=now())
        elif (previous is not None and isinstance(saved, NoListReport) and not report_elsewhere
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
            item = replace(previous, report=report, reviews=reviews, **changes)
            if changes:
                moment = now()
                change = ItemChange(moment, FieldChange('Updated', {**changes}), source)
                item = replace(item, updated=moment, log=(*previous.log, change))
        elif isinstance(reserved, investigation.ListDestination) and previous is not None:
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
            if state is ItemState.WORKING:
                new_fields["eta"] = EtaStatus.NO_ETA_YET
            item = replace(_new_item(chosen, title, owner, keeper, source, new_fields,
                                     reviews=reviews, requested_by=requested_by), report=report)
            _require_active_producers((item.producer,), members)
            if isinstance(reserved, NextNumber):
                store.reserve_number(chosen)
        if verdict is not None:
            reviews = tuple(dict.fromkeys((*item.reviews, report.evidence_key)))
            item = _with_change_verdict(replace(item, reviews=reviews), report.evidence_key, verdict.words)
        destination = investigation.ListDestination(keeper, item.number)
        if isinstance(reservation, Path):
            destination = _save_review_reservation(reservation, destination)
        if before_write is not None:
            before_write(destination)
        if item != previous:
            _save(store, item)
        if matching or item == previous:
            sync_folder(store.folder())
        return destination


def _change(keeper: staff.StaffId, identity: str, edit: Callable[[ListItem, datetime], ListItem],
            what: ListEvent | Callable[[ListItem], ListEvent], source: str, *,
            unread: bool | Callable[[ListItem], bool] = True,
            page_action: PageItemNotice | PageRequest | NoPageRequest = NoPageRequest.ABSENT,
            assigned_to: staff.StaffId | AllItems | ListOwnerUpdateCaller = AllItems.INCLUDED,
            question_move: QuestionMove = QuestionMove.OTHER,
            action_words: str = "",
            follow: Callable[[ListItem, ListItem, datetime], tuple[ItemChange, ...]] | None = None,
            review_keys: tuple[str, ...] = (),
            reply_cutoff: Callable[[], Timestamp] | None = None,
            read_recipient: staff.StaffId | ReadCurrentRecipient = ReadCurrentRecipient.CURRENT,
            refusal: update_registration.QuestionRecord | None = None) -> ListEdit:
    """Save one edit and its log entry under the write lock, then start the items that waited only on it.

    `follow` gives the entries that come after the edit's own entry, from the item before and after the edit.
    """
    result = _change_locked(keeper, identity, edit, what, source, unread=unread, page_action=page_action,
                            assigned_to=assigned_to, question_move=question_move, action_words=action_words,
                            follow=follow, review_keys=review_keys, reply_cutoff=reply_cutoff,
                            read_recipient=read_recipient, refusal=refusal)
    if isinstance(result, SavedEdit) and before_done(result.item) and not before_done(result.before):
        _start_followers(keeper, result.item)
    return result


class _LockedListStore:
    """Give access to the store only while its write lock is held."""

    _store: record_store.NumberedRecords | None = None

    def __new__(cls) -> _LockedListStore:
        raise TypeError("Acquire the List write lock to make a locked store.")

    @staticmethod
    @contextmanager
    def hold(keeper: staff.StaffId) -> Generator[_LockedListStore]:
        store = _store(keeper)
        with store.locked():
            locked = object.__new__(_LockedListStore)
            locked._store = store
            try:
                yield locked
            finally:
                locked._store = None

    def records(self) -> record_store.NumberedRecords:
        if self._store is None:
            raise RuntimeError("The List write lock is not held.")
        return self._store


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
                   review_keys: tuple[str, ...], reply_cutoff: Callable[[], Timestamp] | None = None,
                   locked_store: _LockedListStore | None = None,
                   read_recipient: staff.StaffId | ReadCurrentRecipient = ReadCurrentRecipient.CURRENT,
                   refusal: update_registration.QuestionRecord | None = None) -> ListEdit:
    store = _store(keeper) if locked_store is None else locked_store.records()
    if store.owner != keeper:
        raise RuntimeError("The List write lock is for another keeper.")
    _ = store.path(identity)
    with (store.locked() if locked_store is None else nullcontext()):
        if assigned_to is AllItems.INCLUDED:
            item = load(keeper, identity)
        else:
            fields, body = store.read(identity)
            if isinstance(assigned_to, ListOwnerUpdateCaller):
                if fields.get("owner") != assigned_to.member.id:
                    raise ListError(f"{identity} belongs to another owner. An owner can change only its own items.")
            elif staff_id(fields.get("producer", keeper), "producer") != assigned_to:
                raise ListError(f"{identity} is assigned to another producer. "
                                + "A producer can change only its own items.")
            item = _read_item(store, identity, fields, body)
        request = page_action
        if isinstance(page_action, PageItemNotice):
            if page_action.action != ReportVerdict.NOT_FIXED and not page_action.words.strip():
                raise ListError("an item notice needs words")
            request = PageRequest(page_action.request, page_action.action, page_action.words, page_action.form_words,
                                  page_action.parked_until)
        if isinstance(request, PageRequest) and previous_page_request(item, request) is not NoPageRequest.ABSENT:
            return UnchangedEdit(item)
        moment = now()
        changed = edit(item, moment)
        conversation = changed.conversation
        if (changed.state is ItemState.CLOSED
                or (question_move is QuestionMove.READ and changed != item and conversation is not None
                    and conversation.origin is list_exchange.ConversationOrigin.FROM_NATE
                    and conversation.turn is list_exchange.ConversationTurn.NATE)):
            changed = _close_conversation(changed)
        _require_question_move(item, question_move, changed.state)
        if changed.state is not item.state:
            changed = _with_working_eta(_settle_run_confirmations(changed, moment))
        entries: list[ItemChange] = []
        kept_unread_since: Timestamp = NoTimestamp.UNSET
        schedule_changed = _schedule_fields(item.schedule) != _schedule_fields(changed.schedule)
        reads_question = question_move is QuestionMove.READ and isinstance(item.question_kind, QuestionItemKind)
        cutoff = reply_cutoff() if reply_cutoff is not None else NoTimestamp.UNSET
        if changed != item or schedule_changed or reads_question or isinstance(cutoff, datetime) or refusal is not None:
            tags_changed = changed.tags != item.tags
            tags_only = tags_changed and not schedule_changed and not reads_question and replace(changed, tags=item.tags) == item
            # A new type sorts the item and is no news for nate, as a tag is not.
            type_only = (changed.item_type != item.item_type and not schedule_changed and not reads_question
                         and replace(changed, item_type=item.item_type) == item)
            event = TagsChanged(changed.tags) if tags_only else what(changed) if callable(what) else what
            if isinstance(event, MarkedReadKeepingUpdates):
                kept_unread_since = item.log[event.first_unseen].time
            mark_fields = _mark_log_fields(item, changed)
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
            keep_reply_update = (not reads_question and question_move is not QuestionMove.MAKE_WORK_ITEM
                                 and isinstance(item.question_kind, QuestionItemKind)
                                 and bool(unread_answer_ids(item)))
            unpauses_in_studio = isinstance(request, PageRequest) and request.action == "unpause"
            keep_link_unread = isinstance(event, ReviewLinksChanged) and (
                item.state is ItemState.CLOSED or source == _PUBLICATION_ROLLBACK_SOURCE)
            preserve_unread = (tags_only or type_only or unpauses_in_studio or keep_link_unread
                               or (_is_question_type(changed) and _staff_field_update(event, source))
                               or keep_reply_update and not stays_unread)
            unread_since = (changed.unread_since if isinstance(cutoff, datetime)
                            else item.unread_since if preserve_unread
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
                    additional = NoAdditionalRecipient.ABSENT if isinstance(owner, UnassignedOwner) else owner
                    notice = replace(notice, recipient=item.producer, additional_recipient=additional)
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
        with (_assign_review_keys(store, identity, review_keys) if review_keys else nullcontext()):
            if not entries:
                return UnchangedEdit(item)
            if isinstance(item.question_kind, QuestionItemKind):
                new_log = tuple(entries)
                ask_or_park = [index for index in range(len(new_log)) if _ask_or_park_change(new_log, index)]
                if ask_or_park:
                    seen_update = unread_update(item)
                    for index in ask_or_park:
                        entry = entries[index]
                        entries[index] = QuestionAskOrParkChange(entry.time, entry.what, entry.source, seen_update)
            changed = replace(changed, log=(*changed.log, *entries),
                              unread_since=kept_unread_since if isinstance(kept_unread_since, datetime)
                              else changed.unread_since)
            changed = _record_cleared_question_updates(item, changed, moment)
            _validate(changed)
            if changed.producer != item.producer or item.state == ItemState.CLOSED and changed.state != ItemState.CLOSED:
                _require_active_producers((changed.producer,), staff.authority_snapshot())
            if refusal is not None and _refusal_prompt(item) != (
                    update_registration.staff_question_source_key(refusal),
                    update_registration.staff_question_exchange_id(refusal.item)):
                raise ListError("The refusal question changed. Open the item again.")
            try:
                with (update_registration.save_studio_refusal_end(refusal, moment, source) if refusal is not None
                      else nullcontext()):
                    if isinstance(request, PageRequest):
                        changed = _save_page_request(store, keeper, changed, request)
                    else:
                        _save_ask_changes(store, item, changed)
            except update_registration.RegistrationFailure as error:
                if refusal is None:
                    raise
                raise ListError(str(error)) from error
            saved = SavedEdit(item, changed)
    return saved


def _open(item: ListItem) -> None:
    if item.state == ItemState.CLOSED:
        raise ListError(f"{item.id}: reopen the Closed item before changing it")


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
        if len(words) > 10000:
            raise RepairCheckRefused(request, "Use at most 10,000 characters for Not fixed.")

    def check(item: ListItem, moment: datetime) -> ListItem:
        if not isinstance(revision, RepairRevision) or revision != item.repair_revision:
            raise RepairCheckRefused(request, "The repair changed. Open the item and check it again.")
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
    result = _change(keeper, identity, check, event, PAGE_SOURCE, unread=False, page_action=action, follow=works_words)
    return result.item


def make_top_priority(keeper: staff.StaffId, identity: str, *,
                      assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED,
                      page_request: str | NoPageRequest = NoPageRequest.ABSENT) -> ListItem:
    """Make an open item the top priority item of its producer. A producer names only its own items."""
    with _store(keeper).locked() if page_request is not NoPageRequest.ABSENT else nullcontext():
        item = load(keeper, identity)
        if page_request is not NoPageRequest.ABSENT and isinstance(action_words_notice(item, page_request), PageFeedback):
            raise ListError("this request already has different words")
        if item.state == ItemState.CLOSED:
            raise ListError(f"{item.id} is Closed. Only an open item can be the top priority item.")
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
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
        if assigned_to is not AllItems.INCLUDED and item.producer != assigned_to:
            raise ListError(f"{item.id} is assigned to another producer")
        if isinstance(observed, ObservedTopPriority):
            if observed.producer != item.producer:
                raise ListError(f"{item.id}: The producer changed. Open the item again.")
            expected = staff.TopItem(item.number, observed.revision)
        else:
            producer = staff.authority_snapshot().by_id(item.producer)
            current = producer.top_item if producer is not None else staff.NoTopItem()
            if user_words is not None and isinstance(current, staff.TopItem) and current.number != item.number:
                assert producer is not None
                raise ListError(f"{item.id}: {producer.name} has a different top priority item")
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
    _log_line(source, "source")
    store = _store(keeper)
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
        return _read_schedule(raw, lambda: item.schedule.run_allowance if isinstance(item.schedule, ScheduledSeries)
                              else series_run_limit())

    def clean_request_words(text: str) -> str:
        return picture_links.map_request_words(text, clean)

    def clean_log(entry: ItemChange) -> ItemChange:
        event = entry.what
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
                _log_line(text, "log text")
            return replace(entry, what=text) if text != event else entry
        else:
            fields = _log_content(event)
            transform = clean_request_words if isinstance(event, PageActivity) else clean
            saved = cast(dict[str, object], _map_log_text(fields, transform))
            if saved == fields:
                return entry
        line = "- " + json.dumps({"time": entry.time.isoformat(), "source": entry.source, **saved}, ensure_ascii=False)
        changed = _read_log_line(line, item.number, read_schedule)
        if type(changed.what) is not type(event):
            raise ListError("picture link cleanup changed the Log entry type")
        return changed

    report = item.report
    changed = replace(item, title=clean(item.title), next_step=clean(item.next_step),
                      latest_status=clean(item.latest_status), evidence=clean(item.evidence),
                      done_when=clean(item.done_when), needs_me_sentence=clean(item.needs_me_sentence),
                      closing_words=clean(item.closing_words), description=clean(item.description),
                      report=replace(report, words=clean(report.words)) if isinstance(report, ListReport) else report,
                      log=tuple(clean_log(entry) for entry in item.log))
    return changed, tuple(pictures)


def _save_picture_link_cleanup(store: record_store.NumberedRecords, item: ListItem) -> None:
    _validate_item_text(item)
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
            store = _store(staff.StaffId(owner.name))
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
                        item = _read_item(store, identity, fields, body)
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


def schedule_revision(schedule: Schedule) -> str:
    return hashlib.sha256(repr(schedule).encode()).hexdigest()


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
    same_start = _schedule_time_text(run.start) == _schedule_time_text(series.first.start)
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
    instant = _validate_schedule_time(pending.start)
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
                and _schedule_time_text(pending.start) == _schedule_time_text(selected.original)):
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
    if _schedule_fields(pending) != _schedule_fields(first):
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
        if _schedule_fields(run) == _schedule_fields(selected.run):
            return schedule
        if _validate_schedule_time(run.start) < moment.astimezone(UTC):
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
        if _validate_schedule_time(run.start) < moment.astimezone(UTC):
            raise ListError("choose a time on or after now for the one scheduled run")
        return run
    changed = _edit_all_runs(schedule, run, rule, change_words="words" in edits)
    if changed.rule != schedule.rule or _schedule_time_text(changed.first.start) != _schedule_time_text(schedule.first.start):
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
                       uncertain: UncertainNotice | DeliveryUncertainty = DeliveryUncertainty.NONE) -> ListItem:
    log = list(item.log)
    if delivery.log_index == len(log):
        log.append(ItemChange(moment, delivery.log_text(), "the List"))
    else:
        log[delivery.log_index] = replace(log[delivery.log_index], what=delivery.log_text())
    if isinstance(uncertain, UncertainNotice):
        due = _schedule_time_text(delivery.run.start)
        log.append(ItemChange(moment, f"Scheduled run due {due}. Delivery uncertain for {uncertain.kind}.", "the List"))
    if delivery.log_index == len(item.log):
        deliveries = (*item.run_deliveries, delivery)
    else:
        deliveries = tuple(delivery if other.key == delivery.key else other for other in item.run_deliveries)
    active = tuple(run for run in deliveries
                   if not isinstance(run.confirmation, RunResult) or any(notice.needs_check() for notice in run.notices))
    state = item.state
    if (not active and state is ItemState.WORKING and item.schedule is not NoSchedule.UNSET
            and delivery.confirmation is not RunResult.MANUALLY_SETTLED):
        state = ItemState.SCHEDULED
    changed = replace(item, log=tuple(log), run_deliveries=active, state=state)
    if changed.log != item.log or state != item.state:
        changed = replace(changed, updated=moment, unread_since=moment)
    return changed


def _settle_run_confirmations(item: ListItem, moment: datetime) -> ListItem:
    for delivery in item.run_deliveries:
        if isinstance(delivery.confirmation, AwaitingConfirmation):
            settled = replace(delivery, confirmation=RunResult.MANUALLY_SETTLED)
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


def _prepare_scheduled_runs(item: ListItem, moment: datetime, normal_window: timedelta) -> ListItem:
    for delivery in item.run_deliveries:
        confirmation = delivery.confirmation
        if isinstance(confirmation, AwaitingConfirmation) and moment >= confirmation.deadline:
            notices = (*delivery.notices, *(ScheduledNotice(kind) for kind in _TIMEOUT_NOTICES))
            expired = replace(delivery, confirmation=RunResult.NOT_CONFIRMED, notices=notices)
            item = _with_run_delivery(item, expired, moment)
    due = _due_schedule(item.schedule, moment, normal_window)
    if isinstance(due, NoDueRun):
        return item
    owner = item.owner
    if isinstance(owner, UnassignedOwner):
        print(f"the_list: {item.id}: assign a showrunner owner before this scheduled run starts", file=sys.stderr)
        return item
    missed = tuple(ItemChange(moment, f"Scheduled run due {_schedule_time_text(run.start)}. Missed.", "the List")
                   for run in due.missed)
    item = _with_working_eta(replace(item, state=ItemState.WORKING, schedule=due.remaining, log=(*item.log, *missed)))
    for run in due.starts:
        delivery = RunDelivery(secrets.token_hex(16), run, item.title, owner, item.producer, len(item.log),
                               AwaitingInstruction.OWNER, tuple(ScheduledNotice(kind) for kind in _START_NOTICES))
        item = _with_run_delivery(item, delivery, moment)
    return item


def confirm_scheduled(keeper: staff.StaffId, identity: str, caller: staff.StaffRow, *, run_key: str = "") -> None:
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
        delivery = next((run for run in reversed(item.run_deliveries) if not run_key or run_key == run.key), None)
        if delivery is None:
            raise ListError("there is no matching scheduled run to confirm")
        if caller.id not in (delivery.owner, keeper):
            raise ListError("only the owner or morty can confirm a scheduled run")
        confirmation = delivery.confirmation
        moment = now()
        if confirmation is RunResult.CONFIRMED:
            return
        if confirmation is AwaitingInstruction.OWNER:
            raise ListError("the scheduled run is waiting for its owner instruction")
        if confirmation is RunResult.MANUALLY_SETTLED:
            raise ListError("a manual state change settled the scheduled run")
        if not isinstance(confirmation, AwaitingConfirmation) or moment >= confirmation.deadline:
            raise ListError("the confirmation time has passed")
        _save(store, _with_run_delivery(item, replace(delivery, confirmation=RunResult.CONFIRMED), moment))


def _confirm_on_natedev(identity: str, run_key: str) -> int:
    from scripts.lib import main_publish

    caller = shlex.quote(staff.caller_identity())
    args = shlex.join(["confirm", "--id", identity, "--run", run_key])
    command = (f'CODEX_THREAD_ID= CLAUDE_CODE_SESSION_ID={caller} "$HOME/.claude/scripts/lib/py" '
               f'"$HOME/.claude/scripts/production/the_list.py" {args}')
    limit = main_publish.CommandTimeLimit(conf.read("live_settings").whole("natedev_forward_seconds"))
    result = main_publish.ssh(command, ssh_program=os.environ.get("ZONE_SSH") or "ssh", host="natedev", time_limit=limit)
    if isinstance(result, str):
        raise ListError(f"natedev: {result}")
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    return result.returncode


def _scheduled_notice_command(identity: str, delivery: RunDelivery, notice: RunNotice) -> list[str]:
    due = _schedule_time_text(delivery.run.start)
    number = identity[1:]
    key = f"list-run:{identity}:{delivery.key}:{notice.name.lower()}"
    repeat = ("--repeat-minutes", "52560000")
    if notice in _START_NOTICES:
        heading = f"Scheduled List item {number} starts now: {delivery.title}"
        message = (f"{heading}\nDo this: {delivery.run.words}\nDue: {due}.\n"
                   f"Confirm with `{_LAUNCHER} confirm --id {identity} --run {delivery.key}`.")
        message = new_item_dialog.append_feedback(message, delivery.run.start_feedback)
    else:
        heading = f"Scheduled List item {number} has no confirmation"
        message = f"{heading}. {delivery.title} was due at {due}."
    recipient = delivery.owner if notice is RunNotice.OWNER_START else delivery.producer
    return session_send.send_argv("--from", "the List", "--key", key, *repeat,
                                  "--to", f"staff:{recipient}", "--text", message, urgent=False)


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
                           require_full_budget: bool) -> bool:
    # Keep the sender output available even if a child keeps its descriptors open.
    report, output, errors = capture.report, capture.output, capture.errors
    try:
        sender = _scheduled_notice_command(identity, delivery, notice)
        report_fd = report.fileno()
        command = [sys.executable, "-I", "-c", _WAIT_FOR_SENDER_GROUP,
                   str(Path(__file__).resolve().parents[2]), str(report_fd), *sender]
        environment = {**os.environ, "SEND_REPEAT_NOTICE_JOB": "1"}
        inherited_deadline = worker_lifecycle.effective_deadline()
        launch_time = monotonic()
        time_left = inherited_deadline - launch_time
        send_seconds = _scheduled_send_seconds()
        if time_left <= 0 or (require_full_budget and time_left < send_seconds):
            return False
        budget = min(time_left, send_seconds)
        deadline = min(inherited_deadline, launch_time + send_seconds)
        child = subprocess.Popen(["timeout", "--signal=KILL", "--kill-after=1", str(budget), *command],
                                 stdout=output, stderr=errors, start_new_session=True,
                                 pass_fds=(report_fd,), env=environment)
    except TimeoutError:
        return False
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
        return True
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


def _legacy_schedule_due(store: record_store.NumberedRecords, path: Path,
                         fields: dict[str, list[str]], moment: datetime) -> bool:
    legacy = fields.get("run_delivery")
    if legacy:
        stored = cast(object, json.loads(store.field(path.stem, "run_delivery")))
        if stored is not None:
            delivery = _read_run_delivery(stored)
            if any(notice.needs_check() for notice in delivery.notices):
                return True
            confirmation = delivery.confirmation
            if isinstance(confirmation, AwaitingConfirmation) and confirmation.deadline <= moment:
                return True
    if not fields.get("schedule"):
        return False
    stored_schedule = cast(object, json.loads(store.field(path.stem, "schedule")))
    next_run = _next_scheduled_run(_read_schedule(stored_schedule, series_run_limit))
    return isinstance(next_run, ScheduledRun) and next_run.start.astimezone(UTC) <= moment.astimezone(UTC)


def _scheduled_check(item: ListItem) -> ScheduledCheckState | ScheduledCheckAt:
    """Find the first time that the scheduler needs the record."""
    if any(notice.needs_check() for run in item.run_deliveries for notice in run.notices):
        return ScheduledCheckState.READY
    times = [run.confirmation.deadline for run in item.run_deliveries
             if isinstance(run.confirmation, AwaitingConfirmation)]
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
    if kind is RunNotice.OWNER_START and delivery.confirmation is AwaitingInstruction.OWNER:
        delivery = replace(delivery, confirmation=AwaitingConfirmation(moment + wait))
    uncertain = UncertainNotice(kind) if state is NoticeState.UNCERTAIN else DeliveryUncertainty.NONE
    _save(store, _with_run_delivery(item, delivery, moment, uncertain=uncertain))


def _deliver_scheduled_notice(store: record_store.NumberedRecords, identity: str, run_key: str,
                              kind: RunNotice, wait: timedelta, *, require_full_budget: bool) -> bool:
    """Return whether the deadline prevented the sender from starting."""
    operation_deadline.check()
    with ExitStack() as capture_files, ExitStack() as preparing:
        if preparing.enter_context(exclusive(store.lock_path(), wait=False)) is LockResult.BUSY:
            return False
        item = load(store.owner, identity)
        delivery = next((run for run in item.run_deliveries if run.key == run_key), None)
        if delivery is None:
            return False
        notice = next(entry for entry in delivery.notices if entry.kind is kind)
        if notice.state is NoticeState.SENDING:
            _settle_notice(store, item, delivery, kind, NoticeState.UNCERTAIN, wait)
            return False
        if notice.state is not NoticeState.READY:
            return False
        capture = ScheduledNoticeCapture(capture_files.enter_context(TemporaryFile()),
                                         capture_files.enter_context(TemporaryFile()),
                                         capture_files.enter_context(TemporaryFile()))
        operation_deadline.check()
        _save(store, _with_run_delivery(item, _change_notice(delivery, kind, NoticeState.SENDING), now()))
        result = NoticeState.ACCEPTED
        try:
            started = _send_scheduled_notice(identity, delivery, kind, capture, preparing.close,
                                             require_full_budget=require_full_budget)
        except (ListError, OSError, subprocess.SubprocessError) as error:
            print(f"the_list: {identity}: {kind}: {error}", file=sys.stderr)
            result = NoticeState.UNCERTAIN
        else:
            if not started:
                # A restore failure before replacement leaves SENDING, so the next pass records UNCERTAIN.
                _save(store, item)
                return True
    with exclusive(store.lock_path(), wait=False) as lock:
        if lock is LockResult.BUSY:
            return False
        item = load(store.owner, identity)
        current = next((run for run in item.run_deliveries if run.key == run_key), None)
        if current is not None and ScheduledNotice(kind, NoticeState.SENDING) in current.notices:
            _settle_notice(store, item, current, kind, result, wait)
    return False


def _fire_scheduled_item(store: record_store.NumberedRecords, identity: str, moment: datetime,
                         normal_window: timedelta) -> bool:
    """Return whether the item has notices deferred by a deadline."""
    with exclusive(store.lock_path(), wait=False) as lock:
        if lock is LockResult.BUSY:
            return False
        item = load(store.owner, identity)
        prepared = _prepare_scheduled_runs(item, moment, normal_window)
        if prepared != item:
            _save(store, prepared)
    if not any(notice.needs_check() for run in prepared.run_deliveries for notice in run.notices):
        return False
    wait = _confirmation_wait()
    attempted = deferred = False
    try:
        with operation_deadline.within(monotonic() + _SCHEDULED_ITEM_SENDS * _scheduled_send_seconds()):
            for delivery in prepared.run_deliveries:
                for notice in delivery.notices:
                    if not notice.needs_check():
                        continue
                    if (attempted and notice.state is NoticeState.READY
                            and _scheduled_send_budget_is_short(operation_deadline.remaining())):
                        deferred = True
                        continue
                    if _deliver_scheduled_notice(store, identity, delivery.key, notice.kind, wait,
                                                 require_full_budget=attempted):
                        deferred = True
                    attempted = attempted or notice.state is NoticeState.READY
    except TimeoutError:
        return True
    return deferred


def fire_scheduled(interval: timedelta) -> None:
    """Process due List runs under the natedev upkeep job lock."""
    if remote.local_machine() != staff.OWNER_MACHINE:
        return
    deadline = monotonic() + operation_deadline.remaining(_SCHEDULED_CHECK_SENDS * _scheduled_send_seconds())
    with operation_deadline.within(deadline):
        keeper = producer_id(staff.snapshot(), "morty")
        store = _store(keeper)
        cursor = store.folder() / ".scheduled-scan"
        try:
            previous = cursor.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            previous = ""
        paths = sorted(store.folder().glob("L*.md"))
        offset = bisect_right(paths, previous, key=lambda path: path.name)
        ordered = (*paths[offset:], *paths[:offset])
        last_inspected = previous
        resume_after = previous
        deferred_after = ""
        for index, path in enumerate(ordered):
            try:
                operation_deadline.check()
                last_inspected = path.name
                fields = record_store.read_header(path, keys=_SCHEDULED_CHECK_FIELDS)
                check = fields.get("scheduled_check", [])
                moment = now()
                if check == [_SCHEDULED_CHECK_IDLE]:
                    continue
                if check:
                    if check != [_SCHEDULED_CHECK_READY] and _required_time(check[0]) > moment:
                        continue
                elif not _legacy_schedule_due(store, path, fields, moment):
                    continue
                if _fire_scheduled_item(store, path.stem, moment, 2 * interval) and index and not deferred_after:
                    deferred_after = ordered[index - 1].name
            except TimeoutError:
                resume_after = last_inspected
                break
            except (ValueError, OSError) as error:
                print(f"the_list: {path.stem}: {error}", file=sys.stderr)
        resume_after = deferred_after or resume_after
        if resume_after != previous:
            write_text_atomic(cursor, resume_after + "\n")
        with suppress(TimeoutError):
            remind_unanswered_questions(store, staff.snapshot())


class QuestionReminder(StrEnum):
    """The two orders for a question of nate with no answer (List 2495)."""
    OWNER = "owner"
    PRODUCER = "producer"


_QUESTION_WATCH_FIELDS = frozenset({"questions", "state"})


def _question_receipts(keeper_folder: Path) -> Path:
    return keeper_folder / ".question-reminders"


def _question_receipt(receipts: Path, item: ListItem, question: question_record.Question,
                      reminder: QuestionReminder) -> Path:
    return receipts / f"{item.id}-{question.question_id}-{reminder.value}"


def _stored_moment(text: str) -> datetime | None:
    """Read a stored time. A time with no offset is UTC; a bad time gives None."""
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def question_wait_minutes() -> tuple[int, int]:
    """Return the owner wait and the producer wait of a question of nate, in minutes."""
    settings = conf.read("the_list")
    return settings.whole("question_answer.owner_minutes"), settings.whole("question_answer.producer_minutes")


def _question_reminder_due(item: ListItem, question: question_record.Question, receipts: Path,
                           moment: datetime) -> QuestionReminder | None:
    """Return the next order that is due, or None.

    The owner order comes first. The producer wait starts at the owner order's receipt,
    so the owner always gets its full wait.
    """
    owner_minutes, producer_minutes = question_wait_minutes()
    owner_receipt = _question_receipt(receipts, item, question, QuestionReminder.OWNER)
    try:
        owner_sent = _stored_moment(owner_receipt.read_text())
    except FileNotFoundError:
        asked = _stored_moment(question.asked_at)
        if asked is None or moment < asked + timedelta(minutes=owner_minutes):
            return None
        return QuestionReminder.OWNER
    if _question_receipt(receipts, item, question, QuestionReminder.PRODUCER).exists():
        return None
    if owner_sent is None:
        # An unreadable receipt starts the wait at its file time.
        owner_sent = datetime.fromtimestamp(owner_receipt.stat().st_mtime, UTC)
    if moment < owner_sent + timedelta(minutes=producer_minutes):
        return None
    return QuestionReminder.PRODUCER


def question_late(item: ListItem, keeper: staff.StaffId) -> bool:
    """List 2495: a question of nate is Late after its producer order was sent, until it has an answer."""
    if item.state is ItemState.CLOSED or not any(question.answer is None for question in item.questions):
        return False
    receipts = _question_receipts(folder(keeper))
    return any(question.answer is None
               and _question_receipt(receipts, item, question, QuestionReminder.PRODUCER).exists()
               for question in item.questions)


def _question_reminder_target(item: ListItem, question: question_record.Question, reminder: QuestionReminder,
                              keeper: staff.StaffId) -> staff.StaffId:
    if reminder is QuestionReminder.PRODUCER:
        return item.producer or keeper
    recipient = question.recipient_id(keeper)
    if recipient == keeper and not isinstance(item.owner, UnassignedOwner):
        return item.owner
    return recipient


def _question_reminder_text(item: ListItem, question: question_record.Question, reminder: QuestionReminder,
                            asked: datetime, owner_name: str, keeper: staff.StaffId) -> str:
    waited = "has no answer" if reminder is QuestionReminder.OWNER else f"still has no answer from {owner_name}"
    return (f"URGENT: nate asked question {question.question_id} on List item {item.number} at "
            f"{shown_time(asked, labeled=True)}, and it {waited}. Answer it now. Run this command:\n"
            f"~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py answer L{item.number} "
            f"--keeper {keeper} --question {question.question_id} --text '<your answer>'\n"
            f"nate's question: {question.words}")


def due_question_reminders(store: record_store.NumberedRecords, moment: datetime
                           ) -> list[tuple[ListItem, question_record.Question, QuestionReminder]]:
    """Return the orders that are due now. A Closed or Parked item gets no order."""
    receipts = _question_receipts(store.folder())
    due: list[tuple[ListItem, question_record.Question, QuestionReminder]] = []
    for path in sorted(store.folder().glob("L*.md")):
        operation_deadline.check()
        try:
            fields = record_store.read_header(path, keys=_QUESTION_WATCH_FIELDS)
            if fields.get("state") == [ItemState.CLOSED.value] or "null" not in "".join(fields.get("questions", [])):
                continue
            item = load(store.owner, path.stem)
            if item.parked_until is not NoTimestamp.UNSET:
                continue
            due.extend((item, question, reminder) for question in item.questions if question.answer is None
                       for reminder in (_question_reminder_due(item, question, receipts, moment),)
                       if reminder is not None)
        except (ListError, ValueError, OSError) as error:
            print(f"the_list: {path.stem}: question reminder: {error}", file=sys.stderr)
    return due


def remind_unanswered_questions(store: record_store.NumberedRecords, members: staff.StaffSnapshot) -> None:
    """Send the urgent orders for a question of nate with no answer (List 2495).

    The owner gets an order after the first wait. The producer gets one after the second wait,
    measured from the owner order. A receipt file keeps each order to one send.
    """
    receipts = _question_receipts(store.folder())
    moment = now()
    for item, question, reminder in due_question_reminders(store, moment):
        try:
            target = members.by_id(_question_reminder_target(item, question, reminder, store.owner))
            if target is None:
                continue
            owner = members.by_id(_question_reminder_target(item, question, QuestionReminder.OWNER, store.owner))
            asked = _stored_moment(question.asked_at) or moment
            receipt = _question_receipt(receipts, item, question, reminder)
            text = _question_reminder_text(item, question, reminder, asked,
                                           owner.name if owner is not None else "its owner", store.owner)
            _send_assignment_notice(target, text, urgent=True, once_key=f"list-question-late:{receipt.name}")
            receipts.mkdir(mode=0o700, exist_ok=True)
            write_text_atomic(receipt, now().isoformat() + "\n", new_file_mode=0o600)
        except (ListError, ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"the_list: {item.id}: question reminder: {error}", file=sys.stderr)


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
            raise ListError("Reopen the item before changing its schedule.")
        existing = item.schedule
        if operation is not ScheduleOperation.EDIT and item.state is not ItemState.SCHEDULED:
            raise ListError("This item has no active schedule.")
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
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
        _open(item)
        if item.evidence == evidence:
            return item
        changed = replace(item, evidence=evidence)
        _validate(changed)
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


def deliver(keeper: staff.StaffId, identity: str, facts: DeliveryFacts, *, source: str,
            assigned_to: staff.StaffRow | AllItems = AllItems.INCLUDED) -> ListEdit:
    """Move an item to Delivered with the fixed status that the script writes.

    The when comes from the clock. Without a proof the item stays Working as live, not proved yet.
    An item that went Delivered before the fixed status existed gets the status once,
    with the time it first went Delivered.
    """
    _ = _fact("where", facts.where)
    item = load(keeper, identity)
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
                   delivery=rule)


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
        if not isinstance(item.report, ListReport) or item.state is not ItemState.DELIVERED:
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
    return item.report.words if isinstance(item.report, ListReport) else added_words(item)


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


# An After link is a blocked_by entry with this condition (List 941): the item waits until the item before is done.
AFTER_CONDITION = "Delivered"
_BEFORE_DONE_STATES = _ON_MAIN_STATES | {ItemState.CLOSED}
FOLLOW_SOURCE = "the List"


def after_numbers(item: ListItem | ListSummary) -> tuple[int, ...]:
    """Give the numbers of the items that this item follows."""
    return tuple(dependency.number for dependency in item.blocked_by if dependency.condition == AFTER_CONDITION)


def before_done(item: ListItem | ListSummary) -> bool:
    """Tell if an item before ends its wait: it is Delivered or Closed."""
    return item.state in _BEFORE_DONE_STATES


def _done_before(keeper: staff.StaffId, number: int) -> bool:
    """Tell if the item before is done. A missing item is not done."""
    try:
        return before_done(load(keeper, f"L{number}"))
    except (OSError, ListError):
        return False


def _start_delay(value: object) -> int:
    """Read a start delay in whole hours. A Custom wait has no upper limit."""
    if type(value) is not int or value < 0:
        raise ListError("the start delay must be a whole number of hours, 0 or more")
    return value


def follow_start(item: ListItem, moment: datetime) -> ListItem:
    """Start a follower whose items before are done (List 1126).

    With no start delay it is Working at once. With a delay it is Scheduled to start that many hours later.
    A parked item or an item with a series keeps the start at once, because a schedule cannot replace either.
    """
    item = _with_marks(item, item.marks - {ItemMark.BLOCKED})
    if (not item.start_delay_hours or item.parked_until is not NoTimestamp.UNSET
            or item.schedule is not NoSchedule.UNSET):
        return _with_working_eta(replace(item, state=ItemState.WORKING))
    run = ScheduledRun(moment + timedelta(hours=item.start_delay_hours), item.next_step.strip() or item.title)
    return replace(item, state=ItemState.SCHEDULED, schedule=run)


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


def _start_event(changed: ListItem) -> ListEvent:
    fields: LogFields = {"state": changed.state}
    if changed.state is ItemState.SCHEDULED:
        fields["schedule"] = changed.schedule
    return FieldChange("Updated", fields)


def _start_followers(keeper: staff.StaffId, done: ListItem) -> None:
    """Start each Blocked item that follows only done items. The After index names the followers."""
    for number, befores in after_links(keeper).items():
        if done.number not in befores:
            continue
        try:
            follower = load(keeper, f"L{number}")
        except (OSError, ListError):
            continue
        if (ItemMark.BLOCKED in follower.marks and len(befores) == len(follower.blocked_by)
                and all(_done_before(keeper, before) for before in befores)):
            started = _change(keeper, follower.id, _start_follower, _start_event, FOLLOW_SOURCE)
            if (isinstance(started, SavedEdit) and ItemMark.BLOCKED in started.before.marks
                    and ItemMark.BLOCKED not in started.item.marks):
                _notify_started_follower(keeper, started.item, befores)


def _start_follower(item: ListItem, moment: datetime) -> ListItem:
    return follow_start(item, moment) if ItemMark.BLOCKED in item.marks else item


def _notify_started_follower(keeper: staff.StaffId, item: ListItem, befores: Iterable[int]) -> None:
    """List 1114, nate Dec 1: "notify". The owner gets one message when its waiting item starts."""
    if isinstance(item.owner, UnassignedOwner):
        return

    def before_text(number: int) -> str:
        try:
            return f"item {number} ({load(keeper, f'L{number}').title})"
        except (OSError, ListError):
            return f"item {number}"

    try:
        owner = staff.snapshot().by_id(item.owner)
        if owner is None:
            raise ListError("the owner has no staff row")
        done = ", ".join(before_text(number) for number in sorted(befores))
        run = follow_scheduled(item)
        when = ("The item is Working now." if run is None
                else f"The item starts at {shown_time(run.start, labeled=True)}.")
        _send_assignment_notice(owner, f"Item {item.number} can start: {item.title}\n"
                                + f"The items before it are done: {done}. {when}")
    except (ListError, OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError) as error:
        details = " ".join(str(error).splitlines())
        print(f"the_list: {item.id} started. The notice to its owner {item.owner} failed. {details}", file=sys.stderr)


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
        row = record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot())
        if row is None:
            raise ListError("The List keeper is unavailable.")
        keeper = row.id
    if not folder(keeper).is_dir():
        return
    try:
        _ = load(keeper, f"L{number}")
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


_after_index_lock = threading.Lock()
_after_indexes: dict[Path, dict[Path, _FolderRow]] = {}


def _folder_rows(keeper: staff.StaffId) -> Iterable[_FolderRow]:
    """Index the links of each item. A call reads again only the rows that changed."""
    store = _store(keeper)
    folder = store.folder()
    with _after_index_lock:
        known = _after_indexes.get(folder, {})
        rows: dict[Path, _FolderRow] = {}
        for path in folder.glob(f"{store.prefix}*.md"):
            stamp = record_store.file_stamp(path)
            row = known.get(path)
            if row is None or row.stamp != stamp:
                try:
                    item = load(keeper, path.stem)
                except (OSError, ListError, UnicodeError):
                    continue
                row = _FolderRow(stamp, item.number, after_numbers(item), item.related_to,
                                 tuple(new_item_sources(keeper, item)), tuple(tag.text for tag in item.tags))
            rows[path] = row
        _after_indexes[folder] = rows
    return rows.values()


def folder_tags(keeper: staff.StaffId) -> frozenset[str]:
    """Give each tag in one List folder."""
    return frozenset(tag for row in _folder_rows(keeper) for tag in row.tags)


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

    references: Mapping[int, ListSummary]
    sequence: SequenceLinkIndex
    sources: Mapping[int, NewItemSource]
    tags: frozenset[str]


def projection_links(rows: tuple[ListProjection, ...]) -> ListProjectionLinks:
    sequence, sources = _folder_sequence_links(rows)
    return ListProjectionLinks({row.number: row.summary for row in rows}, sequence, sources,
                               frozenset(tag for row in rows for tag in row.tags))


def list_folder_projections(keeper: staff.StaffId) -> ListProjectionScan:
    """Read the projections for one List folder."""
    return _projected_list_folder(keeper)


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

        def height(current: int, path: frozenset[int]) -> int:
            if current not in heights:
                later = [after for after in followers.get(current, ()) if after not in path]
                heights[current] = 1 + max((height(after, path | {current}) for after in later), default=-1)
            return heights[current]

        top = max(height(member, frozenset()) for member in sorted(members))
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


def _wait_after(keeper: staff.StaffId, item: ListItem, number: int) -> ListItem:
    """Add an After link. A New or Working item waits as Blocked until the item before it is done."""
    blocked = (*item.blocked_by, ItemDependency(number, AFTER_CONDITION))
    try:
        _check_links(item.number, {"blocked_by": blocked}, require_related=lambda _: None,
                     read_dependency=lambda link: load(keeper, f"L{link}"))
    except ListError as error:
        if str(error) != _LINK_CYCLE:
            raise
        raise ListError(f"Item {number} already comes after this item. An After link cannot make a circle.") from error
    waits = item.state in MARKABLE_STATES and not before_done(load(keeper, f"L{number}"))
    marks = item.marks | {ItemMark.BLOCKED} if waits else item.marks
    return replace(item, blocked_by=blocked, marks=marks)


def _drop_after(keeper: staff.StaffId, item: ListItem, number: int) -> ListItem:
    """Remove an After link. An item that waited on it starts when nothing else holds it."""
    blocked = tuple(link for link in item.blocked_by if (link.number, link.condition) != (number, AFTER_CONDITION))
    held = ItemMark.BLOCKED in item.marks and not _done_before(keeper, number)
    befores = tuple(link.number for link in blocked if link.condition == AFTER_CONDITION)
    starts = held and len(befores) == len(blocked) and all(_done_before(keeper, link) for link in befores)
    # The start delay belongs to the After links: it goes with the last one.
    item = replace(item, blocked_by=blocked, start_delay_hours=item.start_delay_hours if befores else 0)
    return follow_start(item, now()) if starts else item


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
            raise ListError("The linked items changed. Open the item again.")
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
            raise ListError("Link an item with Order After first.")
        if item.start_delay_hours != shown:
            raise ListError("The wait changed. Open the item again.")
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
        before = _related(rest[0])
        unlink = request.action == "unlink-item"
        if len(rest) == 2:
            if item.related_to != before or (number in after_numbers(item)) != unlink:
                raise ListError("The linked items changed. Open the item again.")
            return _drop_after(keeper, item, number) if unlink else _wait_after(keeper, item, number)
        if number not in before:
            raise ListError("Use a linked item shown on this page.")
        after = tuple(link for link in before if link != number)
        expected, related = (before, after) if unlink else (after, before)
        if item.related_to != expected:
            raise ListError("The linked items changed. Open the item again.")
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
        _ = load(keeper, f"L{number}")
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


def _save_sequence_links(store: _LockedListStore, item: ListItem, request: PageRequest) -> None:
    change, event = _link_edit(lambda _: item)
    _ = _change_locked(store.records().owner, item.id, change, event, PAGE_SOURCE, unread=True, page_action=request,
                       assigned_to=AllItems.INCLUDED, question_move=QuestionMove.OTHER, action_words="",
                       follow=None, review_keys=(), locked_store=store)


def _readable_sequence_members(keeper: staff.StaffId, numbers: Iterable[int]) -> Iterator[ListItem]:
    for number in numbers:
        try:
            yield load(keeper, f"L{number}")
        except (ListError, OSError, UnicodeError):
            continue


def save_sequence_add(keeper: staff.StaffId, identity: str, request: PageRequest) -> ListItem:
    """Add an item after a shown step or in parallel with it."""
    number, rest = _shown_link(request.words)
    if len(rest) != 2 or not isinstance(rest[0], str) or rest[0] not in tuple(LinkOrder):
        raise ListError("Use the Sequence shown on this page.")
    order, column = LinkOrder(rest[0]), _related(rest[1])
    with _LockedListStore.hold(keeper) as store:
        item = load(keeper, identity)
        try:
            added = load(keeper, f"L{number}")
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
            raise ListError("The Sequence changed. Open the item again.")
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
        _save_sequence_links(store, changed, request)
        return load(keeper, identity) if changed.number == item.number else item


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
        items = {owner: load(keeper, f"L{owner}") for owner in sorted(owners)}
        saved = {owner for owner, item in items.items()
                 if previous_page_request(item, request) is not NoPageRequest.ABSENT}
        if saved:
            # Check saved changes, then restore the previous view for the stale request check.
            saved_links = {link for link in changed_links if link.item in saved}
            actual = current.touching(before.members(source))
            if actual & saved_links != kept & saved_links:
                raise ListError("The Sequence changed. Open the item again.")
            current = SequenceLinkIndex((actual - saved_links) | (set(group) & saved_links))
        if current.group(source) != group:
            raise ListError("The Sequence changed. Open the item again.")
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
            _validate(changed)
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
                for changed in edits:
                    attempted.append(records.path(changed.id))
                    _save_sequence_links(store, changed, request)
            except BaseException as error:
                failed: list[str] = []
                for path in reversed(attempted):
                    try:
                        _ = copies[path].replace(path)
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
        return load(keeper, identity)


_LAUNCHER = "~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py"


def start_eta_command(keeper: staff.StaffId, identity: str) -> str:
    """Give the ETA command that an owner can run from a staff session."""
    return f'{_LAUNCHER} start {identity} --keeper {shlex.quote(keeper)} --eta "<Mon D HH:MM ZONE>"'
_PRODUCER_UPDATE_FIELDS = ("title", "done_when", "unit", "latest_status", "next_step", "eta", "state", "next_check",
                           "owner", "producer", "related_to", "blocked_by", "evidence", "add_evidence",
                           "needs_me_sentence",
                           "item_type", "description")
_PRODUCER_SCHEDULE_FIELDS = ("start", "do", "repeat", "scope")
_PRODUCER_MARK_OPTIONS = ("mark", "clear_mark")
_PRODUCER_UPDATE_OPTIONS = tuple("--" + field.replace("_", "-") for field in (
    *_PRODUCER_UPDATE_FIELDS, *_PRODUCER_MARK_OPTIONS))
PRODUCER_SCHEDULE_UPDATE_OPTIONS = (*_PRODUCER_UPDATE_OPTIONS, *("--" + field for field in _PRODUCER_SCHEDULE_FIELDS))


def _check_producer_update_fields(fields: Iterable[str]) -> None:
    refused_fields = set(fields).difference(_PRODUCER_UPDATE_FIELDS, _PRODUCER_SCHEDULE_FIELDS,
                                           _PRODUCER_MARK_OPTIONS)
    refused = sorted("--" + field.replace("_", "-") for field in refused_fields)
    if refused:
        raise ListError(f"producers can update only {', '.join(_PRODUCER_UPDATE_OPTIONS)}. "
                        + f"Refused options: {', '.join(refused)}")


def _check_owner_update_fields(fields: Iterable[str]) -> None:
    refused = sorted("--" + field.replace("_", "-") for field in set(fields) - {"latest_status", "next_step", "eta"})
    if refused:
        raise ListError("An owner can use only --latest-status, --next-step and --eta. "
                        + f"The List refuses {', '.join(refused)}.")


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
            fields: dict[str, object] = dict(event.fields)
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
            assigned_to: staff.StaffRow | AllItems | ListOwnerUpdateCaller = AllItems.INCLUDED,
            schedule_scope: ScheduleScope = ScheduleScope.UNSPECIFIED,
            say_schedule: bool = False, page_edit: PageRequest | NoPageRequest = NoPageRequest.ABSENT,
            delivery: DeliveryRule = DeliveryRule.FREE, state_rules: StateRules = StateRules.FREE,
            mark_edit: MarkEdit = NO_MARK_EDIT, members: staff.StaffSnapshot | None = None) -> ListEdit:
    scope: staff.StaffId | AllItems | ListOwnerUpdateCaller = AllItems.INCLUDED
    if isinstance(assigned_to, ListOwnerUpdateCaller):
        _check_owner_update_fields(changes)
        source = assigned_to.member.name
        scope = assigned_to
    elif assigned_to is not AllItems.INCLUDED:
        _check_producer_update_fields(changes)
        if base_kind(assigned_to.kind) != "producer":
            raise ListError("the assigned producer has no producer staff row")
        if assigned_to.awaits_legacy_removal:
            raise ListError(f"{assigned_to.name}: retired producer. Choose an active producer.")
        source = assigned_to.name
        scope = assigned_to.id
    changes = _resolve_unit_change(changes, members)

    def read_reference(number: int) -> ListItem:
        return load(keeper, f"L{number}")

    def require_related(number: int) -> None:
        _ = read_reference(number)

    # A type is a label, not work: a Closed item takes a new type and stays Closed (morty, 12-01).
    type_only = (set(changes) == {"item_type"} and mark_edit == NO_MARK_EDIT and not schedule_edits and not add_evidence
                 and isinstance(page_edit, NoPageRequest))
    sets_work_type = isinstance(kind := changes.get("item_type"), ItemType) and kind is not ItemType.QUESTION
    if isinstance(page_edit, PageRequest) and page_edit.action == "unpause":
        studio_unpause, unpause_words = True, page_edit.form_words
    else:
        studio_unpause, unpause_words = False, ""

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if mark_edit.set_marks and changes.get("state", item.state) not in MARKABLE_STATES:
            raise ListError("Only a New, Queued or Working item can have a mark.")
        if not type_only:
            _open(item)
        if isinstance(page_edit, PageRequest):
            if page_edit.action == "edit-description":
                if not picture_links.same_words(item_description(item), page_edit.form_words):
                    raise ListError("The description changed. Check the current description before saving.")
            elif page_edit.action == "edit-title" and not picture_links.same_words(item.title, page_edit.form_words):
                raise ListError("The title changed. Check the current title before saving.")
        elif "description" in changes and any(
                isinstance(entry.what, PageRequest) and entry.what.action == "edit-description" for entry in item.log):
            raise ListError("Nate saved this description in Studio. Only Nate can change it there.")
        if "title" in changes and changes["title"] != item.title:
            require_title_limit(changes["title"])
        state = changes.get("state", item.state)
        if state is ItemState.CLOSED and not type_only:
            raise ListError("use close to record closing words and a time")
        if delivery is DeliveryRule.SCRIPTED and item.state is ItemState.DELIVERED:
            raise ListError(FIXED_DELIVERY)
        if delivery is DeliveryRule.CONVERTED and (item.state is not ItemState.DELIVERED
                                                   or delivered_status_lines(item)):
            raise ListError(FIXED_DELIVERY)
        if delivery is DeliveryRule.FIXED and state is ItemState.DELIVERED and not isinstance(item.report, ListReport):
            if item.state is not ItemState.DELIVERED:
                raise ListError(DELIVER_COMMAND)
            if (changes.get("latest_status", item.latest_status) != item.latest_status
                    or changes.get("next_step", item.next_step) != item.next_step):
                raise ListError(FIXED_DELIVERY)
        changed = _with_item_changes(item, changes)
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
        if isinstance(item.report, ListReport) and changed.state != item.state:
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
            changed = _with_marks(changed, changed.marks)
        reset_eta = "eta" not in changes and _left_paused(item, changed)
        if reset_eta:
            changed = _with_item_changes(changed, {"eta": EtaStatus.NO_ETA_YET})
        if state_rules is StateRules.MODEL:
            _require_model_state(item.state, changed, changes)
        _validate(changed)
        _check_links(changed.number, changes, require_related=require_related, read_dependency=read_reference)
        if _schedule_fields(changed.schedule) != _schedule_fields(item.schedule):
            if schedule_edits or "schedule" in changes:
                _check_series_limit(changed.schedule)
            if say_schedule:
                _say_schedule(changed.schedule)
        return changed

    def event(changed: ListItem) -> FieldChange:
        field_changes = changes.copy()
        _ = field_changes.pop("tags", ())
        fields: LogFields = {**field_changes}
        if "state" in fields:
            fields["state"] = changed.state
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

    with (_lock_question_for_conversion(keeper, identity) if sets_work_type
          else nullcontext(ConversionSourceLock.NOT_REQUIRED)) as question_source:
        return _record_decision(_change(keeper, identity, edit, event, source, assigned_to=scope, page_action=page_edit,
                                        follow=unpause_notice, action_words=unpause_words))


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


def move_open_producer(keeper: staff.StaffId, identity: str, previous: staff.StaffId,
                       producer: staff.StaffId, *, source: str) -> ListItem:
    """Move an open item only while it belongs to the previous producer."""
    def edit(item: ListItem, _: datetime) -> ListItem:
        if item.state == ItemState.CLOSED or item.producer != previous:
            return item
        return replace(item, producer=producer)

    return _change(keeper, identity, edit, FieldChange("Updated", {"producer": producer}), source).item


def move_owner(keeper: staff.StaffId, identity: str, previous: staff.StaffId,
               owner: staff.StaffId, *, source: str) -> bool:
    """Change only the owner and log if the item still has the previous owner."""
    store = _store(keeper)
    with store.locked():
        fields, body = store.read(identity)
        if fields["owner"] != previous or owner == previous:
            return False
        fields["owner"] = owner
        event = ItemChange(now(), FieldChange("Updated", {"owner": owner}), source)
        _write_projected_list_item(store, identity, fields, body.removesuffix("\n") + "\n" + _stored_log_line(event))
    return True


@contextmanager
def require_no_open_producer_items(keeper: staff.StaffId, producer: staff.StaffId) -> Generator[None]:
    """Hold the List lock after confirming the producer has no open items."""
    store = _store(keeper)
    with store.locked():
        for path in store.folder().iterdir():
            if path.suffix == ".md" and store.valid_id(path.stem):
                item = load(keeper, path.stem)
                if item.state != ItemState.CLOSED and item.producer == producer:
                    raise ListError("new open items belong to the producer. Run agents retire again.")
        yield


def link(keeper: staff.StaffId, identity: str, reviews: Sequence[str], *, source: str) -> ListItem:
    """Assign the review keys to this item."""
    chosen = tuple(dict.fromkeys(reviews))
    _validate_review_keys(chosen)
    def edit(item: ListItem, _: datetime) -> ListItem:
        _open(item)
        return replace(item, reviews=tuple(dict.fromkeys((*item.reviews, *chosen))))
    with record_store.list_destination_lock():
        return _change(keeper, identity, edit, ReviewLinksChanged("Linked reviews", chosen), source,
                       review_keys=chosen).item


def link_published_change(destination: investigation.ListDestination, key: str) -> None:
    """Attach a published change to the work item and keep its state."""
    keys = (key,)
    _validate_review_keys(keys)

    def edit(item: ListItem, _: datetime) -> ListItem:
        return replace(item, reviews=tuple(dict.fromkeys((*item.reviews, *keys))))

    with record_store.list_destination_lock():
        identity = f"L{destination.number}"
        if any(key in row.item.reviews and not _same_list_item(row.keeper, row.item.id, destination.keeper, identity)
               for row in _scan_change_links(keys)):
            raise ListError(f"{identity}: another List item already holds {key}")
        _ = _change(destination.keeper, identity, edit, ReviewLinksChanged("Linked reviews", keys), "change review")


def unlink_published_change(destination: investigation.ListDestination, key: str) -> None:
    """List 2607 point 7: a withdrawn change leaves its work item and keeps the item state."""
    _ = _unlink_reviews(destination.keeper, f"L{destination.number}", (key,), source="change review", open_only=False)


def change_item_records() -> dict[str, ScannedListRow]:
    """Read each List number once and reject duplicate numbers."""
    result: dict[str, ScannedListRow] = {}
    for row in scan_list_records():
        identity = row.item.id
        if identity in result:
            raise ListError(f"{identity}: this List number exists in two List folders.")
        result[identity] = row
    return result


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
        if item.log[:2] == initial.log:
            expected = initial if item.reviews else replace(initial, reviews=())
            for entry in item.log[2:]:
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
    if (item.closing_words == WORKS_CLOSING_WORDS or _IMAGE_ANSWER_NEXT_STEP in item.next_step
            or isinstance(item.report, ListReport) and item.report.kind is ReportKind.CHANGE
            and item.report.evidence_key == key):
        return True
    for entry in item.log:
        event = entry.what
        if (isinstance(entry, ImageAnswerChange)
                or entry.source == _IMAGE_ANSWER_SOURCE and not isinstance(event, MarkedRead)
                or isinstance(event, ChangeVerdict)
                or isinstance(event, (PageRequest, PageFeedback)) and event.action in (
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
                     for entry in separate.log[2:])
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
    _validate_review_keys((key,))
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
    read_times = tuple(_read_through(entry) for entry in separate.item.log[2:] if isinstance(entry.what, MarkedRead))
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
            folders.add(_store(keeper.id).folder().resolve())
        for path in sorted(folders):
            path.mkdir(parents=True, exist_ok=True)
            _ = locks.enter_context(exclusive(path / ".lock"))
        yield


def change_backfill_keeper() -> staff.StaffId:
    keeper = record_store.list_keeper(conf.read_or_repository("console"), staff.snapshot())
    if keeper is None:
        raise ListError("The List keeper is unavailable.")
    journal = record_store.state_root() / ".list-exchange-allocation"
    if record_store.saved_path_exists(journal):
        raise ListError(f"{journal}: finish the pending List allocation before backfill")
    return keeper.id


def reserve_change_backfill_numbers(keeper: staff.StaffId, count: int, occupied: Collection[str]) -> list[int]:
    """Reserve current numbers under the List locks."""
    store = _store(keeper)
    number = store.next_number()
    numbers: list[int] = []
    while len(numbers) < count:
        if f"L{number}" not in occupied and not os.path.lexists(store.path(f"L{number}")):
            numbers.append(number)
        number += 1
    store.reserve_number(numbers[-1])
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
        raise ListError("The List keeper changed during backfill.")
    _require_active_producers((route.producer for route in routes.values()), members)
    return {owner: partial(_prepare_change_backfill_item, owner=owner, route=route) for owner, route in routes.items()}


def _prepare_change_backfill_item(number: int, title: str, key: str, kind: str, source: str, *,
                                  owner: staff.StaffId, route: ReportRoute) -> _PreparedChangeBackfillItem:
    item = replace(_change_item(number, title, owner, key, source, ItemType(kind), route,
                                requested_by=RequestedBy.NATE), unread_since=NoTimestamp.UNSET)
    return {"identity": item.id, "created": _time_text(item.opened), "text": change_backfill_item_text(item)}


def change_backfill_item_text(item: ListItem) -> str:
    fields, body = _item_record(item)
    header = "\n".join(f"{name}: {json.dumps(value, ensure_ascii=False)}" for name, value in fields.items())
    return f"---\n{header}\n---\n\n{body}"


def change_backfill_item_path(keeper: staff.StaffId, identity: str) -> Path:
    path = _store(keeper).path(identity)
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
        _, log = _item_sections(note.decoded_fields(), note.body)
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
    _validate_review_keys(reviews)
    return _replace_list_fields(after, note, {"reviews": json.dumps(reviews, ensure_ascii=False)}).encode()


@dataclass(frozen=True)
class ChangeBackfillRecord:
    """Give Review the fields and operations for one saved List item."""

    row: ScannedListRow

    @property
    def destination(self) -> investigation.ListDestination:
        return self.row.destination

    @property
    def keeper(self) -> staff.StaffId:
        return self.row.keeper

    @property
    def reviews(self) -> tuple[str, ...]:
        return self.row.item.reviews

    @property
    def created(self) -> str:
        return _time_text(self.row.item.opened)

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
                    numbers.add(investigation.ListDestination.decode(value).number)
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
            numbers.add(investigation.ListDestination.decode(value).number)
    numbers.update(_picture_referenced_numbers())
    return numbers


def mark_change_backfill_publication(keeper: staff.StaffId) -> None:
    _store(keeper).record_list_publication()


def closed_item_ids() -> frozenset[str]:
    """Name the List items that are closed."""
    return frozenset(row.item.id for row in scan_list_records() if row.item.state is ItemState.CLOSED)


def reported_change_keys(keys: Collection[str]) -> frozenset[str]:
    """Name the change keys that a List report holds as its evidence."""
    wanted = frozenset(keys)
    reported: set[str] = set()
    for row in _scan_change_links(wanted, include_report_and_log=True):
        if isinstance(report := row.item.report, ListReport):
            reported.update(wanted.intersection((report.evidence_key, report.original_evidence_key)))
    return frozenset(reported)


def _remap_change_log(entry: ItemChange, remap: Callable[[str], str]) -> ItemChange:
    event = entry.what
    if isinstance(event, ChangeVerdict):
        return replace(entry, what=ChangeVerdict(remap(event.evidence_key), event.words))
    if isinstance(event, ReviewLinksChanged):
        # original_question_link reads these keys, so they move with their rows.
        return replace(entry, what=ReviewLinksChanged(event.action, tuple(map(remap, event.keys))))
    return entry


def _assigned_review_keys(keys: Iterable[str], identity: str, assigned: Mapping[str, str | None]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(key for key in keys if assigned.get(key, identity) == identity))


def _scan_change_links(keys: Collection[str], *, include_report_and_log: bool = False) -> tuple[ScannedListRow, ...]:
    """Skip a damaged row only if its saved fields exclude the affected keys."""
    def check_key(key: str) -> str:
        _line(key, "change key")
        return "" if key in keys else key

    def skip_unreadable(keeper: staff.StaffId, identity: str) -> bool:
        try:
            store = _store(keeper)
            data = store.path(identity).read_bytes()
            if not data.decode("utf-8", errors="ignore").strip():
                # A file with no readable text holds no List fields.
                return True
            fields, body = store.parse_text(identity, data.decode("utf-8", errors="surrogateescape"))
            number = int(fields["number"])
            reviews = _review_keys(cast(object, json.loads(fields.get("reviews", "[]"))))
            _validate_review_keys(reviews)
            _ = "".join(reviews).encode()
            if number != int(identity[1:]) or any(key in keys for key in reviews):
                return False
            if not include_report_and_log:
                return True
            report = _read_report(fields.get("report", ""), fields.get("report_review_key", ""))
            if isinstance(report, ListReport):
                _ = (report.evidence_key + report.original_evidence_key).encode()
                if report.evidence_key in keys or report.original_evidence_key in keys:
                    return False
            _, log = _item_sections(fields, body)
            _ = log.encode()
            for line in log.removesuffix("\n").split("\n"):
                entry = _read_log_line(line.removesuffix("\r"), number, lambda value: _read_schedule(value, series_run_limit))
                _validate_log_source(entry.source)
                _validate_time(entry.time)
                if _remap_change_log(entry, check_key) != entry:
                    return False
            return True
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return False

    return scan_list_records(skip_unreadable=skip_unreadable, skip_recursive_rows=False)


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
                _ = changes.enter_context(_store(keeper).locked())
        _ = changes.enter_context(_keep_list_projection_on_error(store, store.path(identity)))
        for row in displaced:
            previous = _store(row.keeper)
            path = previous.path(row.item.id)
            _ = changes.enter_context(_keep_list_projection_on_error(previous, path))
            before = path.read_bytes().decode()
            remaining = _assigned_review_keys(row.item.reviews, row.item.id, assigned)
            updated = _replace_list_fields(before, issues.located_numbered_note(before),
                                           {"reviews": json.dumps(remaining, ensure_ascii=False)})
            write_bytes_atomic(path, updated.encode())
            _publish_list_projection(previous, path)
        yield


@contextmanager
def _keep_list_projection_on_error(store: record_store.NumberedRecords, path: Path) -> Generator[None]:
    try:
        with record_store.keep_file_on_error(path):
            yield
    except Exception:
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

    def moved_report_key(item: ListItem) -> str:
        report = item.report
        if isinstance(report, ListReport) and report.kind in (ReportKind.CHANGE, ReportKind.VALIDATION):
            key = names.key(report.evidence_key)
            if key != report.evidence_key:
                return key
        return ""

    rows = [row for row in records if review_keys(row.item) != row.item.reviews or moved_report_key(row.item)
            or any(_remap_change_log(entry, names.key) != entry for entry in row.item.log)]
    if locks is not None:
        for keeper in sorted({row.keeper for row in rows}):
            _ = locks.enter_context(_store(keeper).locked())
    updates: dict[Path, bytes] = {}
    for row in rows:
        identity = row.item.id
        store = _store(row.keeper)
        path = store.path(identity)
        with path.open(encoding="utf-8", newline="") as stream:
            before = stream.read()
        note = issues.located_numbered_note(before)
        fields = note.decoded_fields()
        item = _read_item(store, identity, fields, note.body)
        chosen = review_keys(item)
        changed: dict[str, str] = {}
        if chosen != item.reviews:
            changed["reviews"] = json.dumps(chosen, ensure_ascii=False)
        if key := moved_report_key(item):
            changed["report_review_key"] = key
        remapped = tuple(_remap_change_log(entry, names.key) for entry in item.log)
        updated = before
        if remapped != item.log:
            _, log = _item_sections(fields, note.body)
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


def unlink(keeper: staff.StaffId, identity: str, reviews: Sequence[str], *, source: str) -> ListItem:
    """Remove review keys while retaining the order of the other keys."""
    return _unlink_reviews(keeper, identity, reviews, source=source, open_only=False)


def _require_open_for_shown_unlink(item: ListItem) -> None:
    if item.state is ItemState.CLOSED:
        raise ListError(f"{item.id}: reopen the Closed item before changing it. "
                        + "Use --review-key to remove a review link.")


def _unlink_reviews(keeper: staff.StaffId, identity: str, reviews: Sequence[str], *, source: str,
                    open_only: bool) -> ListItem:
    chosen = tuple(dict.fromkeys(reviews))
    _validate_review_keys(chosen)
    def edit(item: ListItem, _: datetime) -> ListItem:
        if open_only:
            _require_open_for_shown_unlink(item)
        return replace(item, reviews=tuple(review for review in item.reviews if review not in chosen))
    with record_store.list_destination_lock():
        return _change(keeper, identity, edit, ReviewLinksChanged("Unlinked reviews", chosen), source).item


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
    item = load(keeper, identity)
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
        raise ListError("The source question changed. Try the edit again.")
    destination = investigation.ListDestination(keeper, item.number)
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


def make_work_item(keeper: staff.StaffId, identity: str, kind: WorkItemKind, *, source: str) -> ListItem:
    """Make a question a Working item and keep its number, words and log."""
    item_type = ItemType.PROPOSAL if kind is WorkItemKind.EFFICIENCY else ItemType(kind.value)

    def edit(item: ListItem, _: datetime) -> ListItem:
        if not isinstance(item.question_kind, QuestionItemKind):
            raise ListError("Only a question item can become a work item.")
        _require_filed_close_before_conversion(keeper, item, question_source)
        tag = WORK_ITEM_TAGS.get(kind)
        tags = item.tags if tag is None or tag in item.tags else (*item.tags, tag)
        # An answered question converts in each state, Closed included (List 1677).
        converted = replace(item, title=work_item_title(item.title, kind), state=ItemState.WORKING, item_type=item_type,
                            closed=NoTimestamp.UNSET, closing_words="",
                            native_question=NoQuestionItem.ORDINARY, keyless_question_kind=NoQuestionItem.ORDINARY, tags=tags)
        refusal_prompt = _refusal_prompt(item) if source == PAGE_SOURCE else None
        if refusal_prompt is not None:
            converted = _with_marks(converted, converted.marks - {ItemMark.NEEDS_ME})
            if refusal is None:
                exchanges = tuple(
                    replace(exchange, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
                    if (exchange.source_key, exchange.exchange_id) == refusal_prompt
                    and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN else exchange
                    for exchange in converted.filed_exchanges)
                converted = replace(converted, filed_exchanges=exchanges)
        return converted

    def event(item: ListItem) -> FieldChange:
        return FieldChange("Updated", {"title": item.title, "state": item.state, "item_type": item_type})

    # The edit logs the tag change after this entry.
    with (_studio_refusal(keeper, identity, source == PAGE_SOURCE) as refusal,
          _lock_question_for_conversion(keeper, identity) as question_source):
        return _change(keeper, identity, edit, event, source,
                       unread=False, question_move=QuestionMove.MAKE_WORK_ITEM, refusal=refusal).item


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
        _validate_time(until)
    if isinstance(notice, PageItemNotice) and until is not NoTimestamp.UNSET:
        notice = replace(notice, parked_until=_request_parking(until))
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
                raise ListError("This item is already delivered.")
        schedule = _remove_schedule(item.schedule, schedule_scope, expected_schedule)
        if isinstance(schedule, ScheduledSeries):
            return replace(item, schedule=schedule)
        state = ItemState.WORKING if item.state is ItemState.SCHEDULED else item.state
        parked = replace(item, state=state, schedule=schedule, parked_until=until)
        if (until is not NoTimestamp.UNSET and ItemMark.NEW_ANSWER in parked.marks
                and parked.question_kind is NoQuestionItem.ORDINARY):
            receipt = ItemChange(moment, event, source)
            if not unread_answer_ids(replace(parked, log=(*parked.log, receipt))):
                parked = _with_marks(parked, parked.marks - {ItemMark.NEW_ANSWER})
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


def _require_question_closer(item: ListItem, prompt: list_exchange.Exchange, caller: ListCloseCaller,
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
    question = "New question" if producer_may_close and item.state is ItemState.NEW else "question"
    raise ListError(f"Only {closers} can close this {question}.")


def _closed_item(item: ListItem, moment: datetime, words: str, source: str, schedule: Schedule) -> ListItem:
    if isinstance(schedule, ScheduledSeries):
        return replace(item, schedule=schedule)
    if item.state is ItemState.CLOSED:
        if item.closing_words == words:
            return item
        raise ListError("the item is already Closed with different closing words")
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
    if (not same_destination(withdrawal.destination, investigation.ListDestination(keeper, item.number))
            or item.native_question != NativeQuestionItem(QuestionItemKind.TO_NATE, prompt.source_key)
            or not _is_closed_staff_prompt(prompt)):
        raise ListError("The List withdrawal does not match the filed question.")
    if item.state is ItemState.CLOSED and item.closing_words == withdrawal.words:
        return item
    _require_question_move(item, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED)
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
                          save_close: Callable[[CloseWithoutRunSkip | SkipScheduledQuestionRun], ListItem]) -> ListItem:
    requested_words = words
    verifier = cast(Callable[[update_registration.QuestionRecord, ZoneInfo, staff.StaffSnapshot,
                             tuple[list_exchange.FiledExchange, ...]], _StaffQuestionExchangeReader],
                    import_module("scripts.review_links.answer_sources").ExchangeVerifier)
    _, owner_text, filename = key.split("/", 2)
    owner = staff_id(owner_text, "question owner")
    store = _store(keeper)
    with update_registration.filed_staff_question_lock(owner, filename), lock_exchange_source(key) as locked:
        with store.locked():
            members = staff.snapshot()
            member = members.by_current_session(caller.member.current_session)
            if member is None or member.id != caller.member.id:
                raise ListError("The current session no longer has the same staff row.")
            caller = replace(caller, member=member)
            item = load(keeper, identity)
            native = question_item_exchanges(item)
            if item.question_kind is not QuestionItemKind.TO_NATE or not native or _native_prompt(native).source_key != key:
                raise ListError("The source question changed. Try the close again.")
            cached = _native_prompt(native)
            destination = investigation.ListDestination(keeper, item.number)
            reserved = exchange_reservation(key)
            linked = [row.destination for row in scan_list_records()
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
                                    + "Ask the List keeper to resolve which question the reply answers.")
                raise ListError("The source has no question to Nate. Ask the List keeper to check the source link.")
            if initial.exchange_id != cached.exchange_id:
                raise ListError("The source exchange ID differs from the List exchange ID. "
                                + "Ask the List keeper to check the linked exchange.")
            if initial.asker != cached.asker:
                raise ListError("The source asker differs from the List asker. "
                                + "Ask the List keeper to verify the asker on both records.")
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
            _require_question_closer(item, initial, caller, members, producer_may_close=producer_may_close)
            if isinstance(answer, list_exchange.ExchangeAnswer):
                if item.state is ItemState.CLOSED:
                    raise ListError("The source question has Nate's answer. The saved close conflicts with that answer.")
                projected = _with_filed_exchanges(item, tuple(list_exchange.FiledExchange.from_exchange(exchange)
                                                             for exchange in accepted.exchanges), QuestionFiling.LIVE)
                _require_question_move(projected, QuestionMove.CLOSE, ItemState.CLOSED)
            else:
                _require_question_move(item, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED)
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
                list_state = (update_registration.WithdrawalListState.NEW if item.state is ItemState.NEW
                              else update_registration.WithdrawalListState.OTHER)
                closer_name = (update_registration.NoCloserName.ABSENT if base_kind(caller.member.kind) == "producer"
                               else caller.member.name)
                filing_close = update_registration.ListQuestionWithdrawal(destination, caller.member.id, source,
                    words, moment, list_state, closer_name=closer_name,
                    from_legacy_withdrawal=legacy_withdrawn and caller.member.id == initial.asker)
                record = update_registration.save_list_question_withdrawal(record, filing_close, replaces=previous)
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
                                              unresolved_reply_ids=accepted.conflicting_ids, withdrawal=filing_close)
                changed = load(keeper, identity)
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
        _notify_question_asker(changed, reservation, filing_close, record.asker, members)
    if requested_words != words and receipt_complete and not notice_pending:
        if ordinary_close or (isinstance(filing_close, update_registration.ListQuestionWithdrawal)
                              and filing_close.from_legacy_withdrawal):
            raise ListError("The source question was already withdrawn.")
        raise ListError("The source question is already withdrawn with different closing words.")
    return changed


def close(keeper: staff.StaffId, identity: str, words: str, *, source: str,
          notice: PageItemNotice | NoPageRequest = NoPageRequest.ABSENT,
          assigned_to: staff.StaffId | AllItems | ListCloseCaller = AllItems.INCLUDED,
          schedule_scope: ScheduleScope = ScheduleScope.UNSPECIFIED,
          expected_schedule: ScheduleExpectation | UseCurrentSchedule = UseCurrentSchedule.AT_WRITE) -> ListItem:
    _validate_closing_words(words)
    _validate_log_source(source)
    studio_remove = isinstance(notice, PageItemNotice) and notice.action == "remove"
    if isinstance(assigned_to, ListCloseCaller) and not studio_remove:
        if source in PAGE_SOURCES or load(keeper, identity).question_kind is QuestionItemKind.TO_NATE:
            source = assigned_to.member.name

    def save_close(action: CloseWithoutRunSkip | SkipScheduledQuestionRun = CloseWithoutRunSkip.ORDINARY) -> ListItem:
        refusal_prompt = _refusal_prompt(load(keeper, identity)) if source == PAGE_SOURCE else None
        studio_refusal = refusal_prompt is not None

        def edit(item: ListItem, moment: datetime) -> ListItem:
            skips_run = isinstance(action, SkipScheduledQuestionRun)
            if studio_refusal and _refusal_prompt(item) != refusal_prompt:
                raise ListError("The refusal question changed. Open the item again.")
            if isinstance(action, SkipScheduledQuestionRun):
                if (item.question_kind is not QuestionItemKind.TO_NATE
                        or item.native_question != NativeQuestionItem(QuestionItemKind.TO_NATE, action.source_key)):
                    raise ListError("The source question changed. Try the close again.")
            if isinstance(item.question_kind, QuestionItemKind):
                if studio_refusal:
                    _require_question_move(item, QuestionMove.CLOSE_WITHOUT_ANSWER, ItemState.CLOSED)
                    schedule = _remove_schedule(item.schedule, schedule_scope, expected_schedule, words=words)
                    closed = _closed_item(item, moment, words, source, schedule)
                    if studio_remove and refusal is None and closed.state is ItemState.CLOSED:
                        closed = _with_marks(closed, closed.marks - {ItemMark.NEEDS_ME})
                    return closed
                if studio_remove:
                    raise ListError("You cannot close a question from the Studio.")
                if item.question_kind is QuestionItemKind.FROM_NATE:
                    raise ListError("A question from nate cannot be closed this way.")
                native = question_item_exchanges(item)
                if not native or not isinstance(assigned_to, ListCloseCaller):
                    raise ListError(_QUESTION_CLOSE_REFUSAL)
                prompt = _native_prompt(native)
                _require_question_closer(item, prompt, assigned_to, staff.snapshot(),
                                         producer_may_close=skips_run and isinstance(
                                             prompt.answer, list_exchange.QuestionWithoutAnswer))
                move = QuestionMove.CLOSE_WITHOUT_ANSWER if skips_run else QuestionMove.CLOSE
                _require_question_move(item, move, ItemState.CLOSED)
                if prompt.answer is list_exchange.QuestionWithoutAnswer.OPEN and not skips_run:
                    raise ListError("The source question changed. Try the close again.")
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
                raise ListError("The source question changed. Try the close again.")
            return _closed_item(item, moment, words, source, schedule)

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
                                 else QuestionMove.CLOSE), refusal=refusal)
        return _record_decision(result).item

    if isinstance(assigned_to, ListCloseCaller) and not studio_remove:
        current = load(keeper, identity)
        native = question_item_exchanges(current)
        if current.question_kind is QuestionItemKind.TO_NATE and native:
            prompt = _native_prompt(native)
            if isinstance(prompt.answer, list_exchange.QuestionWithoutAnswer):
                try:
                    return _close_staff_question(keeper, identity, prompt.source_key, words, source, assigned_to,
                                                 schedule_scope, expected_schedule, save_close)
                except update_registration.RegistrationFailure as error:
                    raise ListError(str(error)) from error
    return save_close()


def _record_decision(edit: ListEdit) -> ListEdit:
    """Write a close of an efficiency or proposal item as a decline, and a new owner as an approval.

    The List write is saved first. A failed record write leaves the item as saved and prints a warning.
    """
    if not isinstance(edit, SavedEdit) or not isinstance(report := edit.item.report, ListReport):
        return edit
    if report.kind not in DECISION_REPORTS:
        return edit
    if edit.item.state is ItemState.CLOSED and edit.before.state is not ItemState.CLOSED:
        decision = ListDecision.DECLINED
    elif edit.item.state is not ItemState.CLOSED and edit.item.owner != edit.before.owner:
        decision = ListDecision.APPROVED
    else:
        return edit
    record = cast(Callable[[ListItem, ListDecision], None], import_module(DECISION_ITEMS).record_decision)
    try:
        record(edit.item, decision)
    except (OSError, ValueError) as error:
        print(f"L{edit.item.number}: the {report.kind.value.lower()} record keeps no {decision.value}: {error}",
              file=sys.stderr)
    return edit


def prepare_report_closure(kind: ReportKind, evidence_key: str, *, source: str) -> Callable[[str], None]:
    """Check the List before preparing to close the open items for a report."""
    destinations = tuple(entry.destination for entry in scan_list_records()
                         if entry.item.state is not ItemState.CLOSED and isinstance(report := entry.item.report, ListReport)
                         and report.kind is kind and report.evidence_key == evidence_key)

    def close_items(words: str) -> None:
        for destination in destinations:
            _ = close(destination.keeper, f"L{destination.number}", words, source=source)

    return close_items


def close_reports(kind: ReportKind, evidence_key: str, words: str, *, source: str) -> None:
    """Close each open List item that holds this report."""
    prepare_report_closure(kind, evidence_key, source=source)(words)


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
        if item.conversation is not None:
            item = replace(item, conversation=replace(item.conversation, turn=item.conversation.next_turn(reopen=True)))
        return replace(item, state=state, closed=NoTimestamp.UNSET, closing_words="", closed_by="", parked_until=NoTimestamp.UNSET)
    return _change(keeper, identity, edit, Reopened(), source, assigned_to=assigned_to,
                   question_move=QuestionMove.REOPEN).item


# List 1103: each owner has one queue in one order. queue_order keeps the order; the item keeps its state.
_QUEUE_FROM = frozenset({ItemState.NEW, ItemState.QUEUED, ItemState.WORKING})


def _queue_owner(item: ListItem) -> staff.StaffId:
    if isinstance(item.owner, UnassignedOwner):
        raise ListError(f"{item.id} has no owner. Set the owner first.")
    return item.owner


def queue_item(keeper: staff.StaffId, identity: str, *, top: bool, source: str) -> ListItem:
    """Put a New, Queued or Working item at the bottom, or the top, of its owner's queue."""
    owner = _queue_owner(load(keeper, identity))

    def edit(item: ListItem, _: datetime) -> ListItem:
        _open(item)
        if item.state not in _QUEUE_FROM:
            raise ListError(f"Only a New, Queued or Working item can go to a queue. {item.id} is {item.state}.")
        if _queue_owner(item) != owner:
            raise ListError(f"The owner of {item.id} changed. Try again.")
        return replace(item, state=ItemState.QUEUED, work_group="")

    with queue_order.locked(owner):
        queued = _change(keeper, identity, edit, lambda item: FieldChange("Updated", {"state": item.state}), source,
                         unread=False).item
        queue_order.write(owner, queue_order.placed(queue_order.read(owner), identity, top=top))
    return queued


def move_before(keeper: staff.StaffId, identity: str, target: str) -> None:
    """Move a Queued item to just before another Queued item of the same owner."""
    item, other = load(keeper, identity), load(keeper, target)
    owner = _queue_owner(item)
    for row in (item, other):
        if row.state is not ItemState.QUEUED or _queue_owner(row) != owner:
            raise ListError(f"Both items must be Queued for {owner}. {row.id} is {row.state} for {row.owner}.")
    with queue_order.locked(owner):
        queue_order.write(owner, queue_order.before(queue_order.read(owner), identity, target))


def start_item(keeper: staff.StaffId, identity: str, changes: ItemChanges, *, source: str) -> ListItem:
    """Start a New or Queued item: it goes to Working, with its ETA and work group."""
    fields: ItemChanges = {**changes, "state": ItemState.WORKING}

    def edit(item: ListItem, _: datetime) -> ListItem:
        _open(item)
        if item.state not in _QUEUE_FROM:
            raise ListError(f"Only a New, Queued or Working item can start. {item.id} is {item.state}.")
        changed = _with_item_changes(item, fields)
        _require_model_state(item.state, changed, fields)
        _validate(changed)
        return changed

    started = _change(keeper, identity, edit, FieldChange("Updated", {**fields}), source).item
    if isinstance(owner := started.owner, UnassignedOwner):
        return started
    with queue_order.locked(owner):
        order = queue_order.read(owner)
        if identity in order:
            queue_order.write(owner, tuple(entry for entry in order if entry != identity))
    return started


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

    A Question item has no work, so the queue and its counts leave it out (morty, 12-01).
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

    queued = sorted(rows(ItemState.QUEUED), key=lambda item: (order.get(item.id, len(order)), item.number))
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


_WORKING_CHANGE = FieldChange("Updated", {"state": ItemState.WORKING})


def _start_working(item: ListItem, moment: datetime, source: str) -> ListItem:
    entry = ItemChange(moment, _WORKING_CHANGE, source)
    return _with_working_eta(replace(item, state=ItemState.WORKING, log=(*item.log, entry)))


def _is_tell_move(log: tuple[ItemChange, ...], index: int) -> bool:
    """Find a state or mark change saved with Tell feedback."""
    event = log[index].what
    if index + 1 == len(log) or not (
            event == _WORKING_CHANGE or isinstance(event, FieldChange) and "marks" in event.fields
            and event.fields.keys() <= {"marks", "needs_me_sentence"}):
        return False
    feedback = log[index + 1]
    return (is_page_source(feedback.source) and feedback.time == log[index].time
            and isinstance(feedback.what, PageFeedback) and feedback.what.action == "tell")


_NO_LINKED_CHANGES: frozenset[str] = frozenset()


def _staff_field_update(event: LogContent, source: str) -> bool:
    """Find a field update from an owner or producer."""
    # Producer entries store the fields and the source.
    return (isinstance(event, OwnerUpdateChange)
            or (isinstance(event, FieldChange) and event.action == "Updated"
                and source.split(maxsplit=1)[:1] != ["nate"] and not event.fields.keys() <= {"state"}))


def _indexed_update_log(item: ListItem, linked_changes: frozenset[str], *,
                        include_question_field_updates: bool = False) -> Iterator[tuple[int, int, ItemChange]]:
    ignore_field_updates = not include_question_field_updates and _is_question_type(item)
    positions = tuple(index for index, entry in enumerate(item.log) if not isinstance(entry.what, TagsChanged)
                      and not (ignore_field_updates and _staff_field_update(entry.what, entry.source))
                      and not (isinstance(entry.what, ReturnedAnswer) and entry.what.identity.source_key in linked_changes))
    log = tuple(item.log[position] for position in positions)
    for index, entry in enumerate(log):
        if not (_own_page_entry(entry) or _is_tell_move(log, index)):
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


def _own_page_entry(entry: ItemChange) -> bool:
    """Find nate's own page entries. They do not change the unread update."""
    if entry.source == _IMAGE_ANSWER_SOURCE:
        return True
    if entry.source == TOP_PRIORITY_SOURCE and isinstance(entry.what, PageFeedback) and entry.what.studio_save_notice:
        return True
    return is_page_source(entry.source) and (isinstance(entry.what, MarkedRead) or entry.what == "Marked read"
                                             or _is_feedback(entry) or is_page_request_receipt(entry))


def _ask_or_park_change(log: tuple[ItemChange, ...], index: int) -> bool:
    change = log[index]
    event = change.what
    if isinstance(event, (AskOpened, AskWithdrawn, Unparked)) or isinstance(event, FieldChange) and event.action == "Parked":
        return True
    if index and isinstance(event, str) and event.startswith("Later: ") and is_page_source(change.source):
        park_entry = log[index - 1]
        return (park_entry.time == change.time and park_entry.source == change.source
                and isinstance(park_entry.what, FieldChange) and park_entry.what.action == "Parked")
    return False


def _question_ask_or_park_updates(item: ListItem) -> Iterator[tuple[int, UnreadUpdate | NoUnreadUpdate]]:
    for position, _, entry in reversed(tuple(_indexed_update_log(item, _NO_LINKED_CHANGES))):
        if not isinstance(entry, QuestionAskOrParkChange):
            break
        yield position, entry.seen_update


def question_read_updates(item: ListItem) -> tuple[UnreadUpdate | NoUnreadUpdate, ...]:
    """Give Studio the update fingerprints the server accepts for Mark read."""
    return tuple(dict.fromkeys((unread_update(item), *(seen for _, seen in _question_ask_or_park_updates(item)))))


def _kept_question_changes(log: tuple[ItemChange, ...], start: int, end: int) -> Iterator[ItemChange]:
    for index in range(end - 1, start - 1, -1):
        if _ask_or_park_change(log, index):
            yield log[index]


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


def _unread_changes(item: ListItem, *, include_park_receipts: bool = False) -> Generator[ItemChange]:
    """Give unread changes in reverse order. Exclude page feedback and its Tell state change.

    A read or a close ends the walk. A reopen is the last change that the walk gives.
    """
    if not isinstance(item.unread_since, datetime):
        return
    question = _is_question_type(item)
    for index in range(len(item.log) - 1, -1, -1):
        change = item.log[index]
        content = change.what
        if question and isinstance(content, MarkedReadKeepingUpdates):
            yield from _kept_question_changes(item.log, content.first_unseen, index)
            return
        if isinstance(content, MarkedRead) or content == "Marked read":
            if not include_park_receipts:
                return
            yield change
            continue
        if isinstance(content, FieldChange) and content.action == "Closed":
            return
        park_receipt = include_park_receipts and isinstance(content, PageRequest) and content.action == "park"
        if park_receipt or not (isinstance(content, TagsChanged) or _own_page_entry(change)
                                or (question and _staff_field_update(content, change.source))
                                or _is_tell_move(item.log, index)):
            yield change
        if isinstance(content, Reopened) or content == "Reopened":
            return


def _unread_question_replies(item: ListItem) -> Iterator[ItemChange]:
    return _question_reply_changes(reversed(item.log), item.legacy_read_replies)


def _question_reply_changes(log: Iterable[ItemChange], legacy_marks: frozenset[UnreadAnswerId]) -> Iterator[ItemChange]:
    read_times: list[datetime] = []
    for change in log:
        if change.source == _IMAGE_ANSWER_SOURCE:
            continue
        content = change.what
        if (isinstance(content, MarkedRead) or content == "Marked read"
                or isinstance(content, QuestionRequestReceipt) and content.followup):
            read_times.append(_read_through(change))
        elif isinstance(content, (QuestionAnswered, ReturnedAnswer)):
            identity = content.question_id if isinstance(content, QuestionAnswered) else content.identity
            if identity not in legacy_marks and question_path.answer_is_unread(change.time, read_times):
                yield change


def unread_reply_times(item: ListItem) -> dict[UnreadAnswerId, datetime]:
    """Find the time of each List reply that needs acknowledgment."""
    question = isinstance(item.question_kind, QuestionItemKind)
    changes = _unread_question_replies(item) if question else _unread_changes(item, include_park_receipts=True)
    replies = _reply_times(changes)
    if item.conversation is not None and isinstance(origin := item.native_question, NativeQuestionItem):
        prefix = origin.source_key + "/"
        reads = tuple(_read_through(entry) for entry in item.log if isinstance(entry.what, MarkedRead))
        for message in item.conversation.messages:
            if (message.request and message.action is list_exchange.ConversationAction.REPLY
                    and message.reply_to.startswith(prefix) and isinstance(message.time, datetime)
                    and question_path.answer_is_unread(message.time, reads)):
                replies[ReturnedAnswerId(origin.source_key, message.reply_to.removeprefix(prefix))] = message.time
    return replies


def _reply_times(changes: Iterable[ItemChange]) -> dict[UnreadAnswerId, datetime]:
    read_times: list[datetime] = []
    answers: dict[UnreadAnswerId, datetime] = {}
    for change in changes:
        content = change.what
        if isinstance(content, (QuestionAnswered, ReturnedAnswer)):
            if question_path.answer_is_unread(change.time, read_times):
                identity = content.question_id if isinstance(content, QuestionAnswered) else content.identity
                _ = answers.setdefault(identity, change.time)
        elif (isinstance(content, MarkedRead) or content == "Marked read"
              or isinstance(content, FieldChange) and content.action == "Parked"
              and content.fields.get("parked_until", NoTimestamp.UNSET) is not NoTimestamp.UNSET
              or isinstance(content, PageRequest) and content.action == "park"):
            read_times.append(_read_through(change))
    return answers


def unread_answer_ids(item: ListItem, *, linked_answers: Iterable[UnreadAnswerId] = ()) -> frozenset[UnreadAnswerId]:
    """Find replies that still need acknowledgment."""
    return frozenset(unread_reply_times(item)).union(linked_answers)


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
    raise ListError(QUESTION_CHANGED_REFUSAL)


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


def mark_read_after_action(keeper: staff.StaffId, identity: str, shown: ListItem) -> ListItem | None:
    """Mark the answers and changes that the page showed as read after an action of nate.

    `shown` is the item as the page showed it. The question state does not move.
    An answer or change that the page did not show keeps the item unread.
    """
    current = load(keeper, identity)
    if not (isinstance(current.unread_at, datetime) or unread_reply_times(current)
            or ItemMark.NEW_ANSWER in current.marks):
        return None
    seen = max((change.time for change in shown.log), default=NoTimestamp.UNSET)
    cutoff: Timestamp = NoTimestamp.UNSET

    def edit(item: ListItem, _moment: datetime) -> ListItem:
        nonlocal cutoff
        if set(unread_reply_times(item)) - set(unread_reply_times(shown)) or any(
                change not in shown.log and not is_page_source(change.source) for change in _unread_changes(item)):
            return item
        cutoff = seen
        return _with_marks(_clear_unread(item), item.marks - {ItemMark.NEW_ANSWER})

    return _change(keeper, identity, edit, MarkedRead(), PAGE_SOURCE, unread=False, reply_cutoff=lambda: cutoff).item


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
                raise ListError(NEW_ANSWER_REFUSAL)
            if changed and update is not ReadCurrentUpdate.CURRENT:
                read_event = _question_read_after_update(item, update)
            if not question_can_mark_read(item, frozenset(), shown_linked_answer=shown):
                raise ListError(QUESTION_CHANGED_REFUSAL)
            if isinstance(page_request, PageRequest) and page_request.words:
                if recipient is not ReadCurrentRecipient.CURRENT and recipient not in (
                        item.owner, keeper, feedback_recipient(item)):
                    raise ListError("The question recipient changed. Check it again before sending.")
                console_text.require_fast(page_request.words, "list field", refusal=ListError)
        if prepared is not None:
            prepared.save_changes()
            if shown:
                cutoff = prepared.cutoff
        elif shown and (question or not changed):
            cutoff = max(moment, max(current.values()))
        if question:
            if item.state is not ItemState.ANSWERED:
                return _clear_unread(item)
            # List 2495: a question to nate stays Working only while work is open: an agent's
            # question waits for nate, or Mark read sends words to the agent.
            # A follow-up of nate that still waits for its answer also keeps the item open.
            work_open = (has_open_question_to_nate(item)
                         or any(question.answer is None for question in item.questions)
                         or any(exchange.direction is list_exchange.Direction.ANSWER_TO_NATE
                                and exchange.answer is list_exchange.QuestionWithoutAnswer.OPEN
                                for exchange in item.filed_exchanges)
                         or (isinstance(read_event, MarkedReadKeepingUpdates)
                             and (item.parked_until is not NoTimestamp.UNSET or bool(open_asks(item))))
                         or (isinstance(page_request, PageRequest) and bool(page_request.words)))
            state = (ItemState.WORKING if item.question_kind is QuestionItemKind.TO_NATE and work_open
                     else ItemState.CLOSED)
            return _move_question(item, QuestionMove.READ, state, moment, source, closing_words="Read by nate")
        if later or (changed and (prepared is None or not shown)):
            return item
        if changed:
            return _with_marks(item, item.marks - {ItemMark.NEW_ANSWER})
        read = _with_marks(_clear_unread(item), item.marks - {ItemMark.NEW_ANSWER})
        if shown or not isinstance(page_request, PageRequest) or not _waits_for_nate(item, moment):
            return read
        return _with_marks(read, read.marks - {ItemMark.NEEDS_ME})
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
            published = load(store.owner, after.id)
        except (OSError, ValueError) as error:
            raise SavedReadFailed(f"the Go change could not be read again: {error}") from error
        if published.asks != after.asks:
            raise
    if changed:
        notify = cast(Callable[[str, Ask], None], import_module("scripts.production.go_notice").changed)
        for ask in changed:
            notify(f"{after.id}/{ask.ask_id}", ask)


def add_ask(keeper: staff.StaffId, identity: str, *, kind: AskKind, target: staff.StaffId, what: str, why: str,
            config: bool, requester: staff.StaffId, source: str,
            details: GoRequestDetails | NoGoDetails = NoGoDetails.LEGACY) -> Ask:
    """Open an ask for nate; the open ask makes the item unread."""
    _line(what, "--what")
    _line(why, "--why")
    _ = staff_id(target, "target")
    if kind is AskKind.APPROVAL and isinstance(details, GoRequestDetails):
        raise ListError("an approval cannot have Go request fields")

    def edit(item: ListItem, moment: datetime) -> ListItem:
        _open(item)
        team_owner = isinstance(details, GoRequestDetails) and requester == item.owner == details.team
        if requester not in (keeper, item.producer) and not team_owner:
            raise ListError("only the item's producer or morty can open an ask")
        ask = Ask(f"A{len(item.asks) + 1}", kind, what, why, target, config, moment, details)
        return replace(item, asks=(*item.asks, ask))
    return _change(keeper, identity, edit, lambda changed: AskOpened(changed.asks[-1]), source).item.asks[-1]


def withdraw_ask(keeper: staff.StaffId, identity: str, ask_id: str, reason: str, *, caller: staff.StaffRow) -> None:
    """Close an open ask and record the reason under the item lock."""
    reason = reason.strip()
    _line(reason, "--reason")
    console_text.require(reason, "list field", refusal=ListError)

    def edit(item: ListItem, moment: datetime) -> ListItem:
        if caller.id not in (keeper, item.producer):
            raise ListError("only the item's producer or morty can withdraw an ask")
        if not any(ask.ask_id == ask_id for ask in open_asks(item)):
            raise ListError(f"{identity} has no open ask {ask_id}")
        return replace(item, asks=tuple(replace(ask, status=AskWithdrawnState(moment)) if ask.ask_id == ask_id else ask
                                        for ask in item.asks))

    def event(changed: ListItem) -> AskWithdrawn:
        return AskWithdrawn(next(ask for ask in changed.asks if ask.ask_id == ask_id), reason)

    _ = _change(keeper, identity, edit, event, caller.name)


def _item_ask(item: ListItem, ask_id: str) -> Ask:
    for ask in item.asks:
        if ask.ask_id == ask_id:
            return ask
    raise ListError(f"{item.id} has no ask {ask_id}")


def _replace_ask(item: ListItem, changed: Ask) -> ListItem:
    return replace(item, asks=tuple(changed if ask.ask_id == changed.ask_id else ask for ask in item.asks))


def give_go(keeper: staff.StaffId, identity: str, ask_id: str, go_id: str, *, source: str) -> ListEdit:
    """Close the ask with the go id; mark the item read when no answerable ask stays open.

    When the Go closes the last answerable ask, clear the Needs me mark if no question stays open.
    The same write saves a notice that asks the item's producer for the next step, as Mark read does.
    """
    def edit(item: ListItem, moment: datetime) -> ListItem:
        _open(item)
        if not any(ask.ask_id == ask_id for ask in open_asks(item)):
            raise ListError("This ask is no longer open.")
        ask = _item_ask(item, ask_id)
        closed = _replace_ask(item, replace(ask, status=AskGiven(moment, go_id)))
        return _with_marks(closed, closed.marks - {ItemMark.NEEDS_ME}) if _waits_for_nate(closed, moment) else closed

    def event(changed: ListItem) -> GoGiven:
        return GoGiven(_item_ask(changed, ask_id))

    def stays_unread(changed: ListItem) -> bool:
        # Another open ask or an unread change other than an ask or a Go keeps the item unread.
        if unread_reply_times(changed):
            return True
        return bool(answerable_asks(changed, staff.snapshot())) or any(
            not isinstance(change.what, (AskOpened, GoGiven, GoStateChanged)) for change in _unread_changes(changed))

    def working(item: ListItem, changed: ListItem, moment: datetime) -> tuple[ItemChange, ...]:
        if not _cleared_needs_me(item, changed):
            return ()
        # As with Mark read, the read comes after the state change, so a later unread walk stops before it.
        read = () if stays_unread(changed) else (ItemChange(moment, MarkedRead(), PAGE_SOURCE),)
        notice = _next_step_notice(keeper, go_next_step_request(go_id), "nate gave the Go on", changed)
        return (*read, ItemChange(moment, notice, PAGE_SOURCE))
    before: list[ListItem] = []

    def save(item: ListItem, moment: datetime) -> ListItem:
        before.append(item)
        return edit(item, moment)
    try:
        return _change(keeper, identity, save, event, source, unread=stays_unread, follow=working)
    except AtomicDurabilityUnconfirmed:
        # The new content can be visible. Keep the Go when the saved ask holds this go id.
        try:
            published = load(keeper, identity)
        except (OSError, ValueError) as error:
            raise SavedReadFailed(f"the Go is saved; the item could not be read again: {error}") from error
        if not any(ask.ask_id == ask_id and ask.go_id == go_id and not ask.is_open for ask in published.asks):
            raise
        return SavedEdit(before[0] if before else published, published)


def _change_go(keeper: staff.StaffId, identity: str, ask_id: str, source: str, *, expected: GoState,
               transition: Callable[[Ask, datetime], AskStatus]) -> Ask:
    def edit(item: ListItem, moment: datetime) -> ListItem:
        ask = _item_ask(item, ask_id)
        if ask.kind is not AskKind.GO:
            raise ListError(f"{ask_id} is an approval ask")
        if ask.state is not expected:
            raise ListError(f"{ask_id} is {ask.state}; this change requires {expected}")
        return _replace_ask(item, replace(ask, status=transition(ask, moment)))

    def event(item: ListItem) -> GoStateChanged:
        return GoStateChanged(_item_ask(item, ask_id))

    def unread(item: ListItem) -> bool:
        return _item_ask(item, ask_id).is_open or isinstance(item.unread_since, datetime)

    saved = _change(keeper, identity, edit, event, source, unread=unread)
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
    _line(result, "Go result")

    def finish(ask: Ask, moment: datetime) -> GoDone | GoRefused:
        _require_go_team(ask, caller)
        if not isinstance(ask.status, GoRunning):
            raise ListError("the Go must be running")
        outcome = GoDone if state is GoResultState.DONE else GoRefused
        return outcome(ask.status.closed, ask.status.go_id, result, moment)

    return _change_go(keeper, identity, ask_id, caller.name, expected=GoState.RUNNING, transition=finish)


def _require_go_team(ask: Ask, caller: staff.StaffRow) -> None:
    if caller.id not in (ask.target, ask.team):
        raise ListError("only the Go team or target can change this request")


def close_go_in_tab(keeper: staff.StaffId, identity: str, ask_id: str, *, caller: staff.StaffRow) -> Ask:
    """Close an open request after nate gives the Go in the team tab."""
    def close(ask: Ask, moment: datetime) -> GoClosedInTab:
        _require_go_team(ask, caller)
        return GoClosedInTab(moment)
    return _change_go(keeper, identity, ask_id, caller.name, expected=GoState.OPEN, transition=close)


def close_go_no(keeper: staff.StaffId, identity: str, ask_id: str, *, source: str) -> Ask:
    """Close an open request when nate presses No."""
    return _change_go(keeper, identity, ask_id, source, expected=GoState.OPEN,
                      transition=lambda _ask, moment: GoClosedNo(moment))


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
    return any(question.answer is None for question in item.questions) or native_answer_pending(item)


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
               for question in item.questions)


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
    yield from (question for question in item.questions
                if question.answer is None and question.question_id in followup_ids)


def _waits_for_question_followup(item: ListItem) -> bool:
    return next(_pending_question_followups(item), None) is not None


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


def _staff_question_followup_refusal(item: ListItem | None, keeper: staff.StaffId,
                                     source: update_registration.QuestionRecord) -> str:
    if item is not None and (conversation := item.conversation) is not None:
        replies = conversation.replies()
        for message in reversed(conversation.messages):
            if (message.recipient is not None and message.action is list_exchange.ConversationAction.ASK
                    and message.id not in replies and message.id not in conversation.cancelled):
                return _followup_refusal(message.words, message.recipient, keeper, "morty")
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
            return _followup_refusal(ask.words, ask.recipient_id(keeper), keeper, "morty")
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
    store = _store(keeper)
    with store.locked():
        item = None
        if record_store.saved_path_exists(store.path(identity)):
            saved = load(keeper, identity)
            if saved.native_question == NativeQuestionItem(QuestionItemKind.TO_NATE, source_key):
                item = saved
        yield partial(_staff_question_followup_refusal, item, keeper)


def answerable_asks(item: ListItem, members: staff.StaffSnapshot) -> tuple[Ask, ...]:
    """Find the asks nate can answer on an open item with a staff target for each ask."""
    if item.state is ItemState.CLOSED:
        return ()
    return tuple(ask for ask in open_asks(item) if members.by_id(ask.target) is not None)


def _waits_for_nate(item: ListItem, moment: datetime) -> bool:
    """Return True for an unparked item that waits for nate with no open question and no ask that nate can answer."""
    return (ItemMark.NEEDS_ME in item.marks and not has_open_question(item)
            and not has_open_question_to_nate(item)
            and not answerable_asks(item, staff.snapshot()) and not parking_active(item.parked_until, moment))


_GO_NEXT_STEP = "-next-step"


def go_next_step_request(go_id: str) -> str:
    """Name the next-step notice of one Go. Its own name gives it a delivery key apart from the Go."""
    return go_id + _GO_NEXT_STEP


def next_step_go_id(request: str) -> str | None:
    """Find the go id of a Go's next-step notice, or None for each other request."""
    go_id = request.removesuffix(_GO_NEXT_STEP)
    return go_id if go_id != request else None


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
    words = (f"Studio: {done} item {item.number}, so it is now Working. Write its next step: "
             + f"`{_LAUNCHER} update --id {item.id}{keeper_option} --source {name} --next-step \"<step>\"`.")
    return PageFeedback(request, words, action="read",
                        form_words=form_words, recipient=item.producer)


def is_page_request_receipt(entry: ItemChange) -> bool:
    return is_page_source(entry.source) and (isinstance(entry.what, PageReceipt)
        or isinstance(entry.what, str) and entry.what.startswith(_LEGACY_RECEIPT))


def _is_feedback(entry: ItemChange) -> bool:
    return is_page_source(entry.source) and (isinstance(entry.what, PageFeedback)
        or isinstance(entry.what, str) and entry.what.startswith(_LEGACY_FEEDBACK))


def is_page_source(source: str) -> bool:
    """Tell if a log line records an action of nate on the Studio, also under its old name."""
    return source in PAGE_SOURCES


def _validate_page_source(source: str, *, origin: PageNoticeOrigin = PageNoticeOrigin.STUDIO, action: str = "") -> None:
    if origin is PageNoticeOrigin.CLI and action == "unpause":
        return
    if origin is PageNoticeOrigin.CLI and action == "action-words" and source == TOP_PRIORITY_SOURCE:
        return
    if not is_page_source(source):
        raise ListError("a Studio request must use the Studio source")


def _read_page_activity(fields: dict[str, object], source: str, *, receipt: bool) -> PageActivity:
    request = request_id(fields.get("request"))
    words, form_words = fields.get("words"), fields.get("form_words", "")
    action = fields.get("action")
    if not isinstance(words, str) or not isinstance(form_words, str):
        raise ListError("invalid List request log")
    parking_time = fields.get("parked_until", "")
    if not isinstance(parking_time, str) or (parking_time and action != "park"):
        raise ListError("invalid List request parking time")
    parked_until = _request_parking(parking_value(parking_time))
    if "unpark_no_change" in fields and (not receipt or action != "unpark"):
        raise ListError("invalid Unpark receipt")
    if receipt:
        _validate_page_source(source)
        if action == ReportVerdict.NOT_FIXED and request.startswith('change-verdict:list-') and not (words or form_words):
            return PageRequest(request, ReportVerdict.NOT_FIXED, '')
        if action not in ("read", "remove", "park", "unpark", "question", "works", "unlink-item",
                          "undo-unlink-item", "link-order", "link-item", "sequence-add", "sequence-unlink",
                          "start-delay", "edit-title", "edit-description", "unpause"):
            raise ListError("invalid List request receipt")
        if action not in ("read", ReportVerdict.WORKS) and not words.strip():
            raise ListError("invalid List request receipt")
        received = PageRequest(request, ReportVerdict.WORKS if action == "works" else action,
                               words, form_words, parked_until)
        if action == "question":
            followup = fields.get("followup", False)
            if not isinstance(followup, bool):
                raise ListError("invalid List question receipt")
            return QuestionRequestReceipt(received, _question_id(fields.get("question_id")), followup)
        if "unpark_no_change" in fields:
            reason = fields["unpark_no_change"]
            if reason not in (UnparkNoChangeReason.EXPIRED, UnparkNoChangeReason.NO_ACTIVE_PARKING):
                raise ListError("invalid Unpark outcome")
            return UnparkNoChangeReceipt(received, UnparkNoChangeReason(reason))
        return received
    state, alerted_to, target = fields.get("state"), fields.get("alerted_to", ""), fields.get("read_update", "")
    if state not in ("pending", "sent", "alerted") or not isinstance(alerted_to, str) or not isinstance(target, str):
        raise ListError("invalid List feedback log")
    if (action not in ("tell", "remove", "park", "unpark", "read", "unpause", "scheduled-assignee", "action-words", "not works")
            or action != ReportVerdict.NOT_FIXED and not words.strip()):
        raise ListError("invalid List feedback action")
    recipient = _field_text(fields.get("recipient", ""), "feedback recipient")
    additional = _field_text(fields.get("additional_recipient", ""), "additional feedback recipient")
    origin = PageNoticeOrigin(_field_text(fields.get("origin", PageNoticeOrigin.LIST_PAGE), "feedback origin"))
    _validate_page_source(source, origin=origin, action=action)
    priority: PriorityWordsRequest | NoPriorityWordsRequest = NoPriorityWordsRequest.ABSENT
    if "priority" in fields:
        value = fields["priority"]
        if not isinstance(value, dict) or action != "action-words" or not recipient:
            raise ListError("invalid priority words")
        saved = cast(dict[str, object], value)
        phase = saved.get("save")
        if phase not in tuple(PriorityWordsSave):
            raise ListError("invalid priority words save state")
        try:
            priority = PriorityWordsRequest(PriorityWordsSave(cast(str, phase)),
                                            staff.PriorityRequestKey.read(saved.get("delivery_key")))
        except staff.StaffRefused as error:
            raise ListError("invalid priority words delivery key") from error
    return PageFeedback(request, words, state, alerted_to,
                        UnreadUpdate(target) if target else NoUnreadUpdate.ABSENT,
                        ReportVerdict.NOT_FIXED if action == "not works" else action,
                        form_words, parked_until,
                        recipient=staff_id(recipient, "feedback recipient") if recipient else LegacyFeedbackRecipient.KEEPER,
                        additional_recipient=(staff_id(additional, "additional feedback recipient")
                                              if additional else NoAdditionalRecipient.ABSENT), origin=origin,
                        carries_action_words=fields.get("carries_action_words") is True,
                        action_words_unconfirmed=fields.get("action_words_unconfirmed") is True, priority=priority)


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
            and (saved.state != "pending" or (go_id := next_step_go_id(request)) is None or go_id in grants)}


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
    if notice is not None and notice.carries_action_words:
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
        changed = load(store.owner, item.id)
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
    prepared = replace(notice, priority=PriorityWordsRequest(PriorityWordsSave.PREPARED, key))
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
        if command is staff.RefuseUnappliedPriority.REQUEST:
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
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
        if origin is PageNoticeOrigin.CLI and item.state is ItemState.CLOSED:
            raise ListError(f"{item.id} is Closed. Only an open item can be the top priority item.")
        if assigned_to is not AllItems.INCLUDED and item.producer != assigned_to:
            raise ListError(f"{item.id} is assigned to another producer")
        previous = action_words_notice(item, request)
        if isinstance(previous, PageFeedback):
            if not picture_links.same_request_words((previous.form_words, words)):
                raise ListError("this request already has different words")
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
    current = action_words_notice(load(keeper, identity), request)
    if isinstance(current, PageFeedback) and (not isinstance(current.priority, PriorityWordsRequest)
                                               or current.priority.save is not PriorityWordsSave.PREPARED):
        return current
    if current is NoPageRequest.ABSENT and unprepared is UnpreparedPriorityWords.KEEP_UNKNOWN:
        return current
    store = _store(keeper)
    with exclusive(store.lock_path(), wait=wait) as locked:
        if locked is LockResult.BUSY:
            return current
        item = load(keeper, identity)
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
                    target = _request_parking(recorded[0])
            if target != request.parked_until:
                raise ListError("this request already has a different parking time")
            if not picture_links.same_request_words((key.form_words, request.form_words)):
                raise ListError("this request already has a different action or words")
        elif key.action == request.action and request.action in ("unpark", "unpause"):
            if not picture_links.same_request_words((key.form_words, request.form_words)):
                raise ListError("this request already has a different action or words")
        elif not key.matches(request):
            raise ListError("this request already has a different action or words")
    return previous


def _save_page_request(store: record_store.NumberedRecords, keeper: staff.StaffId,
                       item: ListItem, request: PageRequest) -> ListItem:
    try:
        _save(store, item)
    except AtomicDurabilityUnconfirmed:
        published = load(keeper, item.id)
        if previous_page_request(published, request) is NoPageRequest.ABSENT:
            raise
        return published
    return item


class NoQuestionAnswerer(StrEnum):
    ABSENT = "absent"


class _NoActiveMorty(Enum):
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class _QuestionAnswerer:
    """The caller and the active morty ID, if available."""
    member: staff.StaffRow
    morty: staff.StaffId | _NoActiveMorty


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
        current = load(self.keeper, item)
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
        return current.questions

    def add(self, item: str, question: question_record.Question) -> None:
        # ask_question holds the List lock from the receipt check through this write.
        assert isinstance(self.ask_request, PageRequest)
        current = load(self.keeper, item)
        self.save_request(replace(current, questions=(*current.questions, question)), self.ask_request, question)

    def save_request(self, item: ListItem, request: PageRequest, question: question_record.Question) -> None:
        moment = now()
        if self.followup and item.state in (ItemState.NEW, ItemState.ANSWERED):
            item = _move_question(item, QuestionMove.FOLLOW_UP, ItemState.WORKING, moment, PAGE_SOURCE)
        if self.followup:
            item = _with_marks(_clear_unread(item), item.marks - {ItemMark.NEW_ANSWER})
        receipt = ItemChange(moment, QuestionRequestReceipt(request, question.question_id, self.followup), PAGE_SOURCE)
        _ = _save_page_request(_store(self.keeper), self.keeper, replace(item, log=(*item.log, receipt)), request)

    def require_answerer(self, current: ListItem, question_id: str) -> _QuestionAnswerer:
        question = next((question for question in current.questions if question.question_id == question_id), None)
        if question is None or question.answer is not None:
            raise question_record.AnswerRefused("This item has no open question with that id.")
        answerer = self.answerer
        allowed = (self.keeper, question.recipient_id(self.keeper))
        if answerer is NoQuestionAnswerer.ABSENT or answerer.member.id not in (*allowed, answerer.morty):
            raise question_record.AnswerRefused("Only the question recipient or morty can answer.")
        return answerer

    def set_answer(self, item: str, question_id: str, answer: question_record.Answer) -> None:
        _ = self.require_answerer(load(self.keeper, item), question_id)
        key = console_text.key_for_identity("reply", f"list/{self.keeper}/{item}/{question_id}")
        # List 2495: an answer to a question of nate is never refused. A failed text saves in its simple form.
        answer = replace(answer, text=console_text.settle(answer.text, "reply", key=key).words)
        store = _store(self.keeper)
        with locked_store(self.keeper) as locked:
            current = load(self.keeper, item)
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
                              for saved in current.questions)
            moment = now()
            entry = ItemChange(moment, QuestionAnswered(question_id), answerer.member.name)
            changed = replace(current, questions=questions, updated=moment, unread_since=moment, log=(*current.log, entry))
            if isinstance(current.question_kind, QuestionItemKind):
                if current.question_kind is not QuestionItemKind.TO_NATE or not _waits_for_question_followup(changed):
                    if current.question_kind is QuestionItemKind.TO_NATE:
                        changed = _record_marks(changed, changed.marks - {ItemMark.NEEDS_ME}, moment, answerer.member.name)
                    changed = _move_question(changed, QuestionMove.REPLY, ItemState.ANSWERED, moment, answerer.member.name)
            elif changed.state in MARKABLE_STATES:
                changed = _record_marks(changed, changed.marks | {ItemMark.NEW_ANSWER}, moment, answerer.member.name)
            try:
                _save(store, changed)
            except AtomicDurabilityUnconfirmed:
                if load(self.keeper, item) != changed:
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


class _ListProducerSessionAvailability:
    def __init__(self, session: staff.StaffId) -> None:
        self.session: staff.StaffId = session
        self.lock: threading.Lock = threading.Lock()
        self.observation: _ListProducerAvailabilityObservation | _UncheckedListProducer = _UncheckedListProducer.UNCHECKED


class ListProducerAvailabilityCache:
    """Reuse a recent check for the same producer and session."""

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
            available = _check_list_producer_available(member)
            entry.observation = _ListProducerAvailabilityObservation(monotonic(), available)
            return available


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

    def ask_receiver(self, keeper: staff.StaffId, item: ListItem, unread_answers: frozenset[UnreadAnswerId], *,
                     shown_linked_answer: bool = False) -> ListQuestionReceiver:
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
    for path in record_store.owner_state_paths(record_store.state_root(), f"list/{identity}.md", strict=True):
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
    _ = load(keeper, identity)
    return keeper


def _image_answer_receipt(item: ListItem, key: str) -> ImageAnswerChange | None:
    return next((entry for entry in reversed(item.log)
                 if isinstance(entry, ImageAnswerChange) and entry.key == key), None)


def image_answer_producer(item: ListItem, key: str) -> staff.StaffId:
    """Use the producer saved with this answer when it has a List receipt."""
    receipt = _image_answer_receipt(item, key)
    return item.producer if receipt is None else receipt.producer


def save_image_answer(keeper: staff.StaffId, identity: str, key: str, words: str, *,
                      image_id: str, approved: bool,
                      prepare: Callable[[staff.StaffId], None] | None = None) -> staff.StaffId:
    """Save the answer before delivery. Return the producer for this answer."""
    _ = request_id(key)
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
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
        # A Delivered report waits for Works or Not fixed, so a picture answer keeps it as it is.
        awaits_check = item.state is ItemState.DELIVERED and isinstance(item.report, ListReport)
        if not awaits_check:
            changes["next_step"] = f"{producer_name}: {_IMAGE_ANSWER_NEXT_STEP}{image_id}"
        keeps_delivery = item.state is ItemState.DELIVERED and (approved or awaits_check)
        if item.state is ItemState.DELIVERED and not keeps_delivery:
            changes["state"] = ItemState.WORKING
            if (eta := working_eta(item.eta)) != item.eta:
                changes["eta"] = eta
        _require_question_move(item, QuestionMove.OTHER, changes.get("state", item.state))
        picture = re.compile(r"(?<![a-z0-9])" + re.escape(image_id) + r"(?![a-z0-9])", re.IGNORECASE)
        closed_go = GoClosedInTab(moment) if approved else GoClosedNo(moment)
        asks = tuple(replace(ask, status=closed_go if isinstance(ask.details, GoRequestDetails) else AskGiven(moment, key))
                     if ask.is_open and (picture.search(ask.what) or picture.search(ask.why)) else ask
                     for ask in item.asks)
        # A picture answer has no List reply cutoff.
        has_unread_replies = bool(unread_reply_times(item))
        changed = replace(item if has_unread_replies else _clear_unread(item), asks=asks)
        marks = changed.marks - {ItemMark.NEEDS_ME}
        if not has_unread_replies:
            marks -= {ItemMark.NEW_ANSWER}
        changed = _with_marks(changed, marks)
        log = item.log
        fields: LogFields = {**changes, **_mark_log_fields(item, changed)}
        if fields:
            log = (*log, ItemChange(moment, FieldChange("Updated", fields), _IMAGE_ANSWER_SOURCE))
        if not has_unread_replies and item.unread_since is not NoTimestamp.UNSET:
            log = (*log, ItemChange(moment, MarkedRead(), _IMAGE_ANSWER_SOURCE))
        answer = ImageAnswerChange(moment, words, _IMAGE_ANSWER_SOURCE, key, item.producer)
        _save_ask_changes(store, item, replace(_with_item_changes(changed, changes), updated=moment, log=(*log, answer)))
        return answer.producer


def save_feedback(keeper: staff.StaffId, identity: str, feedback: PageFeedback) -> PageFeedback:
    """Save pending feedback and any Tell state change in one locked write."""
    if not feedback.words.strip() or feedback.state != "pending":
        raise ListError("Enter a new request with feedback words.")
    store = _store(keeper)
    with store.locked():
        item = load(keeper, identity)
        request = feedback.key()
        previous = previous_page_request(item, request)
        if isinstance(previous, PageFeedback):
            return previous
        if isinstance(previous, PageRequest):
            raise ListError("this request has no feedback to deliver")
        moment = now()
        if feedback.action == "tell" and item.question_kind is NoQuestionItem.ORDINARY and not isinstance(item.report, ListReport):
            if item.state is ItemState.DELIVERED:
                item = _start_working(item, moment, PAGE_SOURCE)
            elif ItemMark.NEEDS_ME in item.marks:
                item = _record_marks(item, item.marks - {ItemMark.NEEDS_ME}, moment, PAGE_SOURCE)
        changed = replace(item, updated=moment, log=(*item.log, ItemChange(moment, feedback, PAGE_SOURCE)))
        _validate(changed)
        _ = _save_page_request(store, keeper, changed, request)
        return feedback


def deliver_feedback(keeper: staff.StaffId, identity: str, request: str,
                     send: Callable[[ListItem, PageFeedback], PageFeedback], *, retry_words: bool = False) -> None:
    """Claim one request in this process and release the List lock before sending."""
    store = _store(keeper)
    claim = store.path(identity), request
    with feedback_claims_lock:
        if claim in feedback_claims:
            return
        feedback_claims.add(claim)
    try:
        with store.locked():
            item = load(keeper, identity)
            feedback = feedback_requests(item).get(request)
        if feedback is None or not feedback.can_deliver():
            return
        words_retry = retry_words and feedback.carries_action_words
        if not (feedback.state == "pending"
                or (feedback.state == "alerted" and (feedback.action is ReportVerdict.NOT_FIXED
                                                     or feedback.studio_save_notice or words_retry))
                or (words_retry and feedback.action_words_unconfirmed)):
            return
        result = send(item, feedback)
        if result == feedback or result.state == "pending":
            return
        with store.locked():
            current = load(keeper, identity)
            latest = feedback_requests(current).get(request)
            if latest is None:
                return
            # The delivery result keeps the latest words after cleanup.
            if replace(latest, words=feedback.words, form_words=feedback.form_words) != feedback:
                return
            result = replace(result, words=latest.words, form_words=latest.form_words)
            moment = now()
            if latest.action in (ReportVerdict.NOT_FIXED, "unpause") or latest.studio_save_notice:
                log = tuple(replace(entry, what=result) if entry.what == latest else entry for entry in current.log)
            else:
                log = (*current.log, ItemChange(moment, result, PAGE_SOURCE))
            _save(store, replace(current, updated=moment, log=log))
    finally:
        with feedback_claims_lock:
            feedback_claims.remove(claim)


def feedback_notice_time(item: ListItem) -> Timestamp:
    """Keep the feedback notice until the next writer adds a log entry."""
    for entry in reversed(item.log):
        if not is_page_source(entry.source):
            break
        if isinstance(entry.what, PageFeedback) and entry.what.state == "pending" and entry.what.can_deliver():
            return entry.time
    return NoTimestamp.UNSET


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
    store = _store(keeper)
    renames: dict[str, int] = {}
    checks: dict[str, list[str]] = {heading: [] for heading in (
        _MOVE_NO_SENTENCE, _MOVE_NO_PERSON, _MOVE_NO_NUMBERS, _MOVE_EFFICIENCY, _MOVE_FREE_TAGS)}
    for identity in _item_identities(store):
        fields, _ = store.read(identity)
        item = load(keeper, identity)
        stored = fields.get("state", "")
        if stored in _LEGACY_STATES:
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
                (_MOVE_EFFICIENCY, isinstance(item.report, ListReport) and item.report.kind is ReportKind.EFFICIENCY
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
    for identity in _item_identities(_store(keeper)):
        item = load(keeper, identity)
        if _recorded_item_type(item) is NoItemType.ABSENT:
            moves.append((item, likely_type(item.title)))
    for item, kind in moves if write else ():
        def pick(current: ListItem, _moment: datetime, kind: ItemType = kind) -> ListItem:
            return replace(current, item_type=kind)

        _ = _change(keeper, item.id, pick, FieldChange("Updated", {"item_type": kind}), TYPE_MOVE_SOURCE, unread=False)
    heading = "items changed." if write else "items change. Dry run: no record changes."
    lines = [f"Item type move: {len(moves)} {heading}"]
    for kind in ItemType:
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
    for entry in scan_list_records():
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
    store = _store(keeper)
    lines: list[str] = []
    with store.locked() if write else nullcontext():
        for identity in _item_identities(store):
            fields, body = store.read(identity)
            old = fields["state"]
            if old not in LegacyWaitState and old not in ("Waiting for nate", ItemState.ANSWERED):
                continue
            item = _read_item(store, identity, fields, body)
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
                        and _stored_state(fields.get("state", "")) in
                        (ItemState.WORKING, ItemState.ANSWERED, *LegacyWaitState))
        if old not in LegacyEtaWord and not may_need_eta and "eta_move_request" not in fields:
            return
        item = _read_item(store, identity, fields, body)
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
        store = _store(current)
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
            _send_assignment_notice(member, words, accept_deferred=True)
        except (OSError, ListError, subprocess.SubprocessError) as error:
            print(f"the_list: ETA move request for {name} failed. {error}", file=sys.stderr)
            failed = True
            continue
        for row, request in items:
            store = _store(row.keeper)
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


def _cli_item_eta(item: ListItem) -> str:
    if ItemMark.PAUSED in item.marks:
        return "—"
    return eta_text(working_eta(item.eta) if item.state is ItemState.WORKING else item.eta)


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
        if item.state is ItemState.SCHEDULED and isinstance(item.schedule, ScheduledRun):
            state += " · Starts " + _schedule_time_text(item.schedule.start)
        elif item.state is ItemState.SCHEDULED and isinstance(item.schedule, ScheduledSeries):
            state += " · Starts " + _schedule_time_text(item.schedule.first.start)
            state += " · " + item.schedule.describe()
            next_run = item.schedule.next_run()
            state += " · next " + _schedule_time_text(next_run.run.start) if isinstance(next_run, SeriesRun) else " · no runs remain"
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
                 item.next_step, _cli_item_eta(item), "●" if isinstance(item.unread_since, datetime) else "—")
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


def _check_cli_text_limits(changes: ItemChanges, add_evidence: str | None) -> None:
    lengths: list[tuple[str, str, int]] = []
    for field, value in (("latest_status", changes.get("latest_status")), ("next_step", changes.get("next_step"))):
        if value is not None:
            lengths.append((f"max_chars.{field}", "--" + field.replace("_", "-"), len(value)))
    if "description" in changes:
        lengths.append(("max_chars.latest_status", "--description", len(changes["description"])))
    if "evidence" in changes:
        longest = max(map(len, changes["evidence"].splitlines()), default=0)
        lengths.append(("max_chars.evidence_line", "--evidence", longest))
    if add_evidence is not None:
        lengths.append(("max_chars.evidence_line", "--add-evidence", len(add_evidence)))
    if not lengths:
        return
    settings = conf.read("the_list")
    for key, option, length in lengths:
        limit = settings.origin(key, conf.positive_whole)
        if not isinstance(limit, conf.UsableLiveValue):
            raise ListError(f"{option} needs a valid {key} in {settings.source}")
        if length > limit.value:
            unit = "characters per line" if key == "max_chars.evidence_line" else "characters"
            raise ListError(f"{option} limit is {limit.value} {unit}. write it for nate: two short sentences")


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


def _check_cli_description_size(keeper: staff.StaffId, identity: str, description: str) -> None:
    def field_size(value: str) -> int:
        # Match the form encoding of URLSearchParams.
        return len(quote_plus(value, safe="*").replace("~", "%7E"))

    def form_size(old_words: str) -> int:
        words = json.dumps([old_words, "x"], ensure_ascii=False, separators=(",", ":"))
        return form_overhead + field_size(words)

    form_overhead = len(urlencode({"keeper": "", "id": "", "request": "0" * 32 + "." + "0" * 32,
                                   "token": "0" * 64, "action": "edit-description", "words": "", "until": ""}))
    form_overhead += field_size(identity)
    keeper_size = field_size(keeper)
    root = record_store.state_root()
    try:
        name_max = os.pathconf(root, "PC_NAME_MAX")
    except OSError:
        name_max = -1
    if name_max > 0:
        # A character uses at most four UTF-8 bytes. The form can triple each byte.
        longest_words = 12 * len(description)
        longest_keeper = max(keeper_size, 3 * name_max)
        if form_size("") + longest_words + longest_keeper <= LIST_POST_MAX_BYTES:
            return

    physical = list_folder_identity(keeper)
    # Studio can use another keeper for the same List folder.
    for path in root.glob("*/list"):
        if record_store.folder_identity(path) != physical:
            continue
        try:
            alias_size = field_size(path.parent.name)
        except UnicodeEncodeError:
            continue
        keeper_size = max(keeper_size, alias_size)
    if form_size(description) + keeper_size > LIST_POST_MAX_BYTES:
        byte_limit = f"{LIST_POST_MAX_BYTES:,}"
        raise ListError(f"The description must leave room for an edit in the List page's {byte_limit}-byte form limit.")


def _cli_changes(args: argparse.Namespace, members: staff.StaffSnapshot, add_evidence: str | None) -> ItemChanges:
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
        changes["item_type"] = _read_item_type(kind)
    state, next_check, eta, requested = (options.get(key) for key in ("state", "next_check", "eta", "requested_by"))
    if isinstance(state, str):
        changes["state"] = ItemState(state)
    if isinstance(next_check, str):
        changes["next_check"] = next_check_value(next_check)
    if isinstance(eta, str):
        changes["eta"] = _cli_eta(eta)
    if isinstance(requested, str):
        changes["requested_by"] = _requester(requested)
    blocked_by, related_to = options.get("blocked_by"), options.get("related_to")
    if isinstance(blocked_by, list):
        dependencies: list[ItemDependency] = []
        for text in cast(list[str], blocked_by):
            number, condition = text.split(":", 1)
            dependencies.append(ItemDependency(int(number.removeprefix("L").removeprefix("#")), condition))
        changes["blocked_by"] = tuple(dependencies)
    if isinstance(related_to, list):
        changes["related_to"] = tuple(int(text.removeprefix("L").removeprefix("#")) for text in cast(list[str], related_to))
    _check_cli_text_limits(changes, add_evidence)
    return changes


def _review_cli_fields(identity: tuple[str, ...] | review.QuestionKey, changes: ItemChanges,
                       add_evidence: str = "") -> list[review.QuestionKey]:
    """Check the fields before filing and retain the refused fields for retry."""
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
    console_text.require(tuple(words for _, words in fields), "list field", refusal=ListError)
    keys: list[review.QuestionKey] = []
    reasons: list[str] = []
    for name, words in fields:
        if not words.strip():
            continue
        key = (console_text.draft_key("list-field", *identity, name) if isinstance(identity, tuple)
               else console_text.draft_field_key(identity, name))
        keys.append(key)
        outcome = console_text.check(words, "list field", key=key)
        if reason := console_text.refusal_reason(outcome, "list field"):
            reasons.append(f"{name}: {reason}")
    if reasons:
        raise ListError("\n".join(reasons))
    return keys


def _cli_schedule_edits(args: argparse.Namespace) -> ScheduleChanges:
    options = cast(dict[str, object], vars(args))
    edits: ScheduleChanges = {}
    start, words, rule = options.get("start"), options.get("do"), options.get("repeat")
    if isinstance(start, str):
        edits["start"] = _scheduled_time(start)
    if isinstance(words, str):
        edits["words"] = words
    if isinstance(rule, str):
        edits["repeat"] = repeat_rule.parse(rule) if rule else RemoveRepeat.KEEP_ONE_RUN
    return edits

def _skip_unreadable(_keeper: staff.StaffId, _identity: str) -> bool:
    return True


def _cli_queue(args: argparse.Namespace, record: staff.StaffSnapshot, caller: staff.StaffRow) -> int:
    """Run queue, move or start for any staff session; the log names the caller."""
    list_keeper = record_store.list_keeper(conf.read_or_repository("console"), record)
    if list_keeper is None:
        raise ListError("The List keeper is unavailable.")
    identity = _cli_item_id(cast(str, args.id))
    keeper = _record_keeper(list_keeper.id, caller.id, identity, cast(staff.StaffId | None, args.keeper),
                            policy=_KeeperRouting.CONFIGURED)
    command = cast(str, args.command)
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


def _send_assignment_notice(recipient: staff.StaffRow, text: str, *, urgent: bool = False,
                            accept_deferred: bool = False, once_key: str = "") -> None:
    """An urgent notice passes the recipient's review hold at once."""
    delivery = ("--key", once_key, "--once-per-key") if once_key else ()
    command = session_send.send_argv("--to", recipient.id, "--recipient-kind", recipient.kind,
                                     "--from", "morty", "--text", text, *delivery, urgent=urgent)
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if (isinstance(outcome, send_result.ConfirmedSendOutcome)
            and (outcome.header.outcome in ("sent", "kept", "skipped")
                 or accept_deferred and outcome.header.outcome in ("queued", "held", "pending"))):
        return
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
                _send_assignment_notice(recipient, message, once_key=once_key)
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
    producer = next((row for row in staff.active(members, "producer") if row.id == item.producer), None)
    owner = next((row for kind in ("showrunner", "unit") for row in staff.active(members, kind) if row.id == item.owner),
                 None)
    producer_owner = any(row.id == item.owner for row in staff.active(members, "producer"))
    showrunner = ("The item has no assigned showrunner." if owner is None
                  else f"Its showrunner is {owner.name}." if base_kind(owner.kind) == "showrunner" else f"Its owner is {owner.name}.")
    item_text = f"item {item.number}: {item.title}"
    options = PRODUCER_SCHEDULE_UPDATE_OPTIONS if item.state is ItemState.SCHEDULED else _PRODUCER_UPDATE_OPTIONS
    update_options = ", ".join(f"`{option}`" for option in options)
    notices = (
        ("producer", item.producer, producer, f"You are the producer of {item_text}. {showrunner}\n"
         + f"Run `{_LAUNCHER} list --all --latest-status` to read it. "
         + f"Run `{_LAUNCHER} update --id {item.id}` to update it. Use any of {update_options}."),
        ("showrunner", item.owner, owner, f"The saved assignment for {item_text} needs a new producer."
         if producer is None else f"{producer.name} is the producer of {item_text}. "
         + f"Send design questions on this item to {producer.name}."),
    )
    status = 0
    for role, reference, recipient, message in notices:
        if role == "producer" and not notify_producer:
            continue
        if role == "showrunner" and producer_owner:
            continue
        try:
            if recipient is None:
                if role == "producer":
                    raise ListError(_NO_CURRENT_PRODUCER_ROW)
                if isinstance(reference, UnassignedOwner):
                    raise ListError("the item has no assigned showrunner")
                raise ListError("the owner has no current showrunner or unit staff row")
            _send_assignment_notice(recipient, message)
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
    with _store(keeper).locked(), goal.locked(producer):
        saved = goal.load(producer)
        item = load(keeper, identity)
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
        item = load(saved["keeper"], saved["item"])
        if item.producer != producer:
            if note is not None:
                raise ListError(f"{item.id} is assigned to another producer.")
            return goal.save(producer, saved, goal.ItemAvailability.UNAVAILABLE)
        if note is not None:
            blocked, faster = note
            _line(blocked, "Blocked by")
            _line(faster, "Faster if")
            saved["blocked"] = blocked.strip()
            saved["faster"] = faster.strip()
            saved["noted_at"] = now().isoformat(timespec="seconds")
            goal.write_goal(producer, saved)
        return goal.save(producer, saved, _goal_status(item))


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
            keeper = _record_keeper(_active_morty(members), producer.id, args.item, args.keeper,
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
_CALLER_FIRST_HELP = " (defaults to your folder if it holds the item, else morty's)"


class _KeeperRouting(StrEnum):
    CALLER_FIRST = "caller-first"
    CONFIGURED = "configured"


def _active_morty(members: staff.StaffSnapshot) -> staff.StaffId | _NoActiveMorty:
    try:
        return producer_id(members, "morty")
    except ListError:
        return _NoActiveMorty.UNAVAILABLE


def _record_keeper(morty: staff.StaffId | _NoActiveMorty, caller: staff.StaffId, identity: str,
                   chosen: staff.StaffId | None, *, policy: _KeeperRouting) -> staff.StaffId:
    """Select the List folder for the command.

    The locked write checks the caller against the saved record.
    """
    if chosen is not None:
        if not _store(chosen).folder().is_dir():
            raise ListError(f"no List folder for keeper {chosen}")
        return chosen
    if policy is _KeeperRouting.CALLER_FIRST:
        own = _store(caller)
        if own.valid_id(identity) and os.path.lexists(own.path(identity)):
            return caller
    if morty is _NoActiveMorty.UNAVAILABLE:
        raise ListError("default List routing requires one active morty staff row")
    return morty


@cache
def _parser(prog: str) -> argparse.ArgumentParser:
    """Build the command parser once for each program name. Parsing does not change it."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    scheduled = commands.add_parser("fire-scheduled", help="send the due scheduled run notices (the user unit runs it)")
    _ = scheduled.add_argument("--interval-seconds", type=float, required=True, help="the Herdr upkeep interval")
    confirm = commands.add_parser("confirm", help="confirm the current scheduled run")
    _ = confirm.add_argument("--id", required=True)
    _ = confirm.add_argument("--run", default="", help="the run ID in the start message")
    answer = commands.add_parser("answer", help="save an answer to a List question")
    _ = answer.add_argument("id", help="the List item ID, such as L1")
    _ = answer.add_argument("--question", required=True, help="the question ID, such as Q1")
    _ = answer.add_argument("--text", required=True, help="the answer to show on The List")
    _ = answer.add_argument(new_item_answer.NEW_ITEM_OPTION, default="", help=new_item_answer.NEW_ITEM_HELP)
    _ = answer.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + _CALLER_FIRST_HELP)
    ask = commands.add_parser("ask", help="ask nate for a Go or an approval on the List page")
    _ = ask.add_argument("id", help="the List item ID, such as L1")
    _ = ask.add_argument("--kind", required=True, choices=[kind.value for kind in AskKind])
    _ = ask.add_argument("--target", required=True, help="the staff ID of the session that needs the Go")
    _ = ask.add_argument("--what", required=True, help="the one change that nate approves")
    _ = ask.add_argument("--why", required=True, help="why the session needs nate's word")
    _ = ask.add_argument("--config", action="store_true", help="the change is a settings.json, CLAUDE.md or config change")
    _ = ask.add_argument("--team", help="the staff ID of the team that needs the Go")
    _ = ask.add_argument("--stops", help="what waits for the Go")
    _ = ask.add_argument("--command", dest="go_command", help="the refused command and reason on one line")
    for name in ("go-result", "go-close-in-tab"):
        go = commands.add_parser(name)
        _ = go.add_argument("id", help="the List item ID, such as L1")
        _ = go.add_argument("ask", help="the ask ID, such as A1")
        if name == "go-result":
            _ = go.add_argument("--state", required=True, choices=list(GoResultState))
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
    move = commands.add_parser("move", help="move a Queued item before another item in the same queue")
    _ = move.add_argument("id")
    _ = move.add_argument("--before", required=True, help="the Queued item that comes after it")
    start = commands.add_parser("start", help="start a New or Queued item: it goes to Working")
    _ = start.add_argument("id")
    _ = start.add_argument("--eta", help="the ETA, if the item has none")
    _ = start.add_argument("--work-group", help="the tip branch; items in one tip share it")
    for command in (queue, move, start):
        _ = command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + " (defaults to morty's)")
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
        elif name not in ("add", "list", "clean-evidence"):
            _ = command.add_argument("--id", required=True)
        if name == "update":
            _ = command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP
                                     + ". Producers and Morty must supply --keeper for a legacy item. "
                                     + "Owner updates refuse --keeper. They try a unique legacy folder "
                                     + "if the item is absent from the configured List folder.")
        elif name in ("deliver", "not-fixed"):
            _ = command.add_argument("--keeper", type=staff.StaffId, help=_KEEPER_HELP + " (defaults to morty's)")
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
            _ = command.add_argument("--needs-me-sentence", help="one sentence: what nate does for a Needs me item")
            _ = command.add_argument("--item-type", required=name == "add", choices=[kind.value for kind in ItemType])
            _ = command.add_argument("--state", type=_cli_state,
                                     choices=[state.value for state in ItemState if state is not ItemState.CLOSED])
            _ = command.add_argument("--mark", choices=list(ItemMark), type=ItemMark, action="append")
            _ = command.add_argument("--clear-mark", choices=list(ItemMark), type=ItemMark, action="append")
            _ = command.add_argument("--start", help="ISO time with an offset or [IANA zone]")
            _ = command.add_argument("--do", help="At that time, do this")
            _ = command.add_argument("--repeat", help="RFC 5545 rule, or empty to remove the repeat")
            _ = command.add_argument("--requested-by", metavar="nate|dwight|STAFF_ID")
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


def _cli_go_details(args: argparse.Namespace, kind: AskKind, record: staff.StaffSnapshot) -> GoRequestDetails | NoGoDetails:
    team, stops = cast(str | None, args.team), cast(str | None, args.stops)
    command = cast(str | None, args.go_command)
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


def _cli_open_ask(args: argparse.Namespace, record: staff.StaffSnapshot, keeper: staff.StaffId, caller: staff.StaffRow,
                  kind: AskKind, details: GoRequestDetails | NoGoDetails) -> None:
    identity = _cli_item_id(cast(str, args.id))
    target = staff.StaffId(cast(str, args.target))
    if record.by_id(target) is None:
        raise ListError("--target must name a staff id")
    what, why = cast(str, args.what), cast(str, args.why)
    key = console_text.draft_key("list-ask", keeper, identity, caller.id, kind, target)
    context = f"{why}\n\nChoices:\n- Wait: {details.stops}" if isinstance(details, GoRequestDetails) else why
    console_text.require(context, "question", identity=key, title=what, refusal=ListError,
                         keep_title=True)
    opened = add_ask(keeper, identity, kind=kind, target=target, what=what, why=why, config=cast(bool, args.config),
                     requester=caller.id, source=caller.name, details=details)
    console_text.clear_refusal(key)
    print(f"{identity} {opened.ask_id}")


def _check_cli_source_and_evidence(source: str | None, add_evidence: str | None) -> None:
    if source is not None and source_without_clock(source) != source:
        raise ListError("Omit the clock time from --source because the tool adds the time.")
    if add_evidence is not None:
        _line(add_evidence, "evidence to add")


def _cli_list_keeper(record: staff.StaffSnapshot) -> staff.StaffRow:
    keeper = record_store.list_keeper(conf.read_or_repository("console"), record)
    if keeper is None:
        raise ListError("The List keeper is unavailable.")
    return keeper


def _cli_owner_update(args: argparse.Namespace, record: staff.StaffSnapshot, caller: ListOwnerUpdateCaller) -> None:
    options = cast(dict[str, object], vars(args))
    _check_owner_update_fields(key for key, value in options.items()
                               if key not in {"command", "id"} and value is not None
                               and value is not ScheduleScope.UNSPECIFIED)
    identity = _cli_item_id(cast(str, args.id))
    keeper = _cli_list_keeper(record).id
    if not record_store.saved_path_exists(_store(keeper).path(identity)):
        keepers = {list_folder_identity(candidate): candidate for candidate in _list_folder_keepers(identity)}
        keeper = _single_list_folder_keeper(identity, keepers.values())
    keeper = _index_keeper(keeper)
    changes = _cli_changes(args, record, None)
    review_keys = _review_cli_fields((keeper, identity), changes)
    _ = _update(keeper, identity, changes, source=caller.member.name, assigned_to=caller,
                schedule_edits={}, delivery=DeliveryRule.FIXED, state_rules=StateRules.MODEL, members=record)
    for key in review_keys:
        console_text.clear_refusal(key)


def _print_top_priority(item: ListItem, record: staff.StaffSnapshot) -> None:
    owner = record.by_id(item.owner) if not isinstance(item.owner, UnassignedOwner) else None
    status = " ".join(item.latest_status.splitlines()) or "—"
    print(f"{item.id} {item.title}", f"State: {item.state.value}", f"ETA: {_cli_item_eta(item)}",
          f"Owner: {owner.name if owner is not None else item.owner}", f"Latest status: {status}", sep="\n")


class _NoReadableTopPriorityItem(Enum):
    ABSENT = "no readable row for the saved top priority number"


def _find_saved_top_priority(identity: str, producer: staff.StaffId) -> ListItem | _NoReadableTopPriorityItem:
    """Find the producer's row or return the first row with the saved number."""
    first: ListItem | _NoReadableTopPriorityItem = _NoReadableTopPriorityItem.ABSENT
    try:
        owners = sorted(record_store.state_root().iterdir())
    except OSError:
        return first
    seen: set[Path] = set()
    zone = _kept_zone()
    for owner in owners:
        try:
            if not stat.S_ISDIR(owner.lstat().st_mode):
                continue
            keeper = staff.StaffId(owner.name)
            physical = list_folder_identity(keeper)
            if physical in seen:
                continue
            seen.add(physical)
            item = _load(_store(keeper), identity, zone)
        except (OSError, ValueError, RecursionError):
            continue
        if item.producer == producer:
            return item
        if isinstance(first, _NoReadableTopPriorityItem):
            first = item
    return first


def _show_saved_top_priority(caller: staff.StaffRow, record: staff.StaffSnapshot) -> None:
    if isinstance(priority := caller.top_item, staff.NoTopItem):
        print(f"{caller.name} has no top priority item.")
        return
    identity = f"L{priority.number}"
    item = _find_saved_top_priority(identity, caller.id)
    if isinstance(item, _NoReadableTopPriorityItem):
        print(f"Cannot load {caller.name}'s top priority item {identity}.")
        return
    if item.producer != caller.id:
        producer = record.by_id(item.producer)
        name = producer.name if producer is not None else item.producer
        print(f"{caller.name}'s top priority item {identity} now belongs to {name}.")
        return
    if item.state is ItemState.CLOSED:
        print(f"{caller.name}'s top priority item {identity} is Closed.")
        return
    _print_top_priority(item, record)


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

    morty = producer_id(record, "morty")
    caller_id = filer.id if isinstance(filer, staff.StaffRow) else filer
    assigned_to: staff.StaffId | AllItems = AllItems.INCLUDED
    keeper = _cli_list_keeper(record).id
    changes = _resolve_unit_change(_cli_changes(args, record, add_evidence), record)
    title = cast(str, args.title)
    require_title_limit(title)
    if changes.get("state") is ItemState.DELIVERED:
        raise ListError(DELIVER_COMMAND)
    number = cast(int | None, args.number)
    if isinstance(filer, staff.StaffRow) and base_kind(filer.kind) == "producer" and filer.id != morty:
        if changes.get("producer", filer.id) != filer.id:
            raise ListError(f"To add an item, use --producer {filer.name} or your staff ID.")
        assigned_to = filer.id
        changes["producer"] = filer.id
        source = filer.name
    if number is not None and caller_id != morty:
        raise ListError("only morty can choose an item number")
    owner = changes.get("owner")
    if owner is None:
        raise ListError(OWNER_REFUSAL)
    draft = console_text.draft_key("list-field", keeper, "new", caller_id)
    review_keys = _review_cli_fields(draft, changes, add_evidence or "")
    if add_evidence is not None:
        changes["evidence"] = _append_evidence(changes.get("evidence", ""), add_evidence)
    schedule_edits = _cli_schedule_edits(args)
    if schedule_edits or changes.get("state") is ItemState.SCHEDULED:
        if changes.get("state") is not ItemState.SCHEDULED:
            raise ListError("use --state Scheduled with schedule fields")
        schedule = _schedule_edit(NoSchedule.UNSET, schedule_edits, ScheduleScope.UNSPECIFIED, now(),
                                  repeat_zone=RepeatInSelectedRunZone.KEEP)
        _validate_schedule(schedule)
        _check_series_limit(schedule)
        changes["schedule"] = schedule
        _say_schedule(schedule)
    default_requester = (RequestedBy.NATE if caller_id is list_exchange.Nate.USER
                         else filing_requester(caller_id, record))
    item = add(keeper, title, owner=owner, source=source,
               number=number if number is not None else NextNumber.AVAILABLE, changes=changes,
               assigned_to=assigned_to, state_rules=StateRules.MODEL, mark_edit=_cli_mark_edit(args),
               requested_by=changes.pop("requested_by", default_requester))
    for key in review_keys:
        console_text.clear_refusal(key)
    console_text.clear_draft_field_refusals(draft)
    print(item.id)
    return notify_producer_assignment(item, keeper, keeper, caller=caller_id)


def main(argv: list[str] | None = None) -> int:
    parser = _parser(os.path.basename(sys.argv[0]))
    args = parser.parse_args(argv)
    name = cast(str, args.command)
    top_priority_id = cast(str | None, args.id) if name == "top-priority" else None
    top_priority_words = cast(str | None, args.user_words) if name == "top-priority" else None
    if name in ("link", "unlink") and not cast(list[ReviewByShownId | ReviewByKey], args.reviews):
        parser.error("use --review or --review-key")
    if name == "top-priority" and cast(bool, args.clear) and top_priority_id is None:
        parser.error("top-priority --clear requires --id")
    try:
        if top_priority_id is not None and (top_priority_words is None or not top_priority_words.strip()):
            raise ListError("top-priority --id needs --user-words: the words nate used to ask for this change.")
        source = cast(str | None, getattr(args, "source", None))
        add_evidence = cast(str | None, getattr(args, "add_evidence", None))
        if name != "update":
            _check_cli_source_and_evidence(source, add_evidence)
        if name == "confirm" and sys.platform == "darwin":
            return _confirm_on_natedev(cast(str, args.id), cast(str, args.run))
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
                rows = owner_queue(owner, (row.item for row in scan_list_records(skip_unreadable=_skip_unreadable)),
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
            keeper = producer_id(record, "morty")
            identity = cast(str, args.id)
            confirm_scheduled(keeper, identity, caller, run_key=cast(str, args.run))
            print(f"confirmed {identity}")
            return 0
        if name in ("queue", "move", "start"):
            return _cli_queue(args, record, caller)
        if name == "update":
            if base_kind(caller.kind) in ("showrunner", "unit"):
                _cli_owner_update(args, record, ListOwnerUpdateCaller(caller))
                return 0
            _check_cli_source_and_evidence(source, add_evidence)
        if base_kind(caller.kind) != "producer" and name not in ("answer", "ask", "close", "go-result", "go-close-in-tab"):
            raise ListError("the current session must be a producer")
        if name == "top-priority" and top_priority_id is None:
            _show_saved_top_priority(caller, record)
            return 0
        if name == "answer":
            identity, question = cast(str, args.id), cast(str, args.question)
            answer_morty = _active_morty(record)
            keeper = _record_keeper(answer_morty, caller.id, identity, cast(staff.StaffId | None, args.keeper),
                                    policy=_KeeperRouting.CALLER_FIRST)
            answerer = _QuestionAnswerer(caller, answer_morty)
            text = new_item_answer.checked_text(cast(str, args.text), cast(str, args.new_item), keeper=keeper)
            item = load(keeper, identity)
            if item.conversation is not None:
                prior = next((message for message in item.conversation.messages
                              if message.request == f"reply/{question}"), None)
                key = console_text.key_for_identity("reply", f"list/{keeper}/{identity}/{question}")
                if prior is not None and prior.sender == caller.id and prior.words == console_text.saved_form(text, key):
                    print(f"answered {identity} {question}")
                    return 0
            result = question_answers.answer(ListQuestionStore(keeper, answerer=answerer), identity, question, text)
            if isinstance(result, question_answers.AnswerRefused):
                raise ListError(result.reason)
            print(f"answered {identity} {question}")
            return 0
        morty = producer_id(record, "morty")
        list_keeper = _cli_list_keeper(record)
        keeper = list_keeper.id
        if name == "ask":
            kind = AskKind(cast(str, args.kind))
            details = _cli_go_details(args, kind, record)
            if base_kind(caller.kind) != "producer" and not isinstance(details, GoRequestDetails):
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
        # Only morty updates every field of every item, in each keeper's folder.
        assigned_to = AllItems.INCLUDED if caller.id == morty else caller.id
        if name == "model-move":
            if caller.id != morty:
                raise ListError(f"only morty can run {name}")
            print(model_move_plan(keeper, record), end="")
            return 0
        if name == "type-move":
            if caller.id != morty:
                raise ListError(f"only morty can run {name}")
            print(type_move(keeper, record, write=cast(bool, args.write)), end="")
            return 0
        if name == "mark-move":
            if caller.id != morty:
                raise ListError(f"only morty can run {name}")
            print(mark_move(keeper, write=cast(bool, args.write)), end="")
            return 0
        if name == "eta-move":
            if caller.id != morty:
                raise ListError(f"only morty can run {name}")
            return _cli_eta_move(keeper, record, write=cast(bool, args.write))
        if name in ("move-review-bugs", "move-review-waits"):
            if caller.id != morty:
                raise ListError(f"only morty can run {name}")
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
                    parser.error("tag requires --source for morty")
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
                _check_producer_update_fields(key for key, value in options.items()
                                              if value is not None and key not in {"command", "id", "keeper", "source"}
                                              and value is not ScheduleScope.UNSPECIFIED)
            reassigns = cast(str | None, args.producer) is not None or cast(str | None, args.owner) is not None
            if keeper != list_keeper.id and reassigns:
                raise ListError("move the item to morty's List before you change its producer or owner")
            if assigned_to is AllItems.INCLUDED and source is None:
                parser.error("update requires --source for morty")
            mark_edit = _cli_mark_edit(args)
            if ItemMark.PAUSED in mark_edit.clear_marks:
                source = caller.name
            changes = _cli_changes(args, record, add_evidence)
            if (title := changes.get("title")) is not None and title != load(keeper, identity).title:
                require_title_limit(title)
            if "description" in changes:
                _check_cli_description_size(keeper, identity, changes["description"])
            review_keys = _review_cli_fields((keeper, identity), changes, add_evidence or "")
            scope = AllItems.INCLUDED if assigned_to is AllItems.INCLUDED else caller
            changed = _update(keeper, identity, changes, source=source or "",
                              add_evidence=add_evidence or "", assigned_to=scope, schedule_edits=_cli_schedule_edits(args),
                              schedule_scope=schedule_scope, say_schedule=True, delivery=DeliveryRule.FIXED,
                              state_rules=StateRules.MODEL, mark_edit=mark_edit, members=record)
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
                parser.error("deliver requires --source for morty")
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
                parser.error("not-fixed requires --source for morty")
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
                _print_top_priority(load(keeper, identity), record)
            return 0
        if assigned_to is not AllItems.INCLUDED and name not in ("park", "unpark", "close", "reopen"):
            raise ListError(f"only morty can run {name}")
        assert source is not None
        if name == "clean-evidence":
            changed, unchanged = clean_evidence(keeper, source=source)
            print(f"{changed} changed; {unchanged} unchanged")
        elif name in ("link", "unlink"):
            identity = cast(str, args.id)
            selections = cast(list[ReviewByShownId | ReviewByKey], args.reviews)
            current = load(keeper, identity)
            uses_shown_id = any(isinstance(selection, ReviewByShownId) for selection in selections)
            if name == "link":
                _open(current)
            elif uses_shown_id:
                _require_open_for_shown_unlink(current)
            from scripts.review_links import review_items, review_link

            needs_read = uses_shown_id or (name == "link" and any(selection.value not in current.reviews
                                                                 for selection in selections))
            known = ({item.key: item for item in review_items.read(review_link.review_root(), members=record)}
                     if needs_read else {})
            resolved: list[str] = []
            for selection in selections:
                if isinstance(selection, ReviewByKey):
                    if name == "link" and selection.value not in current.reviews and selection.value not in known:
                        raise ListError("unknown review key: " + selection.value)
                    resolved.append(selection.value)
                    continue
                matches = [item for item in known.values() if item.id == selection.value]
                if len(matches) > 1:
                    choices = ", ".join(f"{item.key} ({item.type.value})" for item in matches)
                    raise ListError(f"ambiguous review id: {selection.value}; {choices}")
                if not matches:
                    hint = (f"; use --review-key {selection.value}"
                            if name == "unlink" and selection.value in current.reviews else "")
                    raise ListError(f"unknown review id: {selection.value}{hint}")
                match, = matches
                if name == "unlink" and match.key not in current.reviews:
                    raise ListError(f"review id is not linked to this item: {selection.value}")
                resolved.append(match.key)
            if name == "link":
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
            current = load(keeper, identity)
            _ = reopen(keeper, identity, source=caller.name if _is_question_type(current) else source,
                       assigned_to=assigned_to)
        else:
            _ = mark_read(keeper, cast(str, args.id), source=source)
        return 0
    except (ValueError, staff.StaffRefused, OSError, UnicodeError) as error:
        print(f"the_list: {str(error).replace(chr(10), ' ')}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
