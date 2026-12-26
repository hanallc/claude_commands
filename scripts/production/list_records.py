"""Read and validate saved List items."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field as data_field, fields as data_fields, is_dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from enum import Enum, StrEnum
from functools import cache
from heapq import merge
from itertools import chain, dropwhile, islice, takewhile
from pathlib import Path
from typing import ClassVar, Literal, NewType, TypedDict, cast, override
from unicodedata import category
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from scripts.agents import staff_record
from scripts.lib import conf
from scripts.lib.user_zone import user_zone
from scripts.production import list_exchange, new_records
from scripts.production import delivery_state, record_store, repeat_rule, staff
from scripts.production.item_words import ItemMark as ItemMark, ItemState as ItemState, ItemType as ItemType, WorkStep as WorkStep
from scripts.review_links import list_draft, new_item_dialog, page_frame, picture_links, question_path, question_record
from scripts.review_links.validation_log import LegacyValidationLog, ValidationLogStart
from scripts.production.list_destination import ListDestination


class ListError(ValueError):
    """The item cannot accept the requested operation."""


class NotAnAnswerer(ListError, question_record.AnswerRefused):
    """The staff record does not let the agent answer the New item."""


class ActionChanged(ListError, question_record.AnswerRefused):
    """The item no longer permits the action on the signed form."""


AFTER_CONDITION = "Delivered"
REQUEST_USED_REFUSAL = "this request already has a different action or words"


MARKABLE_STATES = frozenset({ItemState.NEW, ItemState.QUEUED, ItemState.WORKING})


NO_ITEM_MARKS: frozenset[ItemMark] = frozenset()


class LegacyWaitState(StrEnum):
    NEEDS_ME = "Needs me"
    BLOCKED = "Blocked"
    PAUSED = "Paused"


class ReportKind(StrEnum):
    BUG = "Bug"
    ENHANCEMENT = "Enhancement"
    FEATURE = "Feature"
    INVESTIGATION = "Investigation"
    CHANGE = "Change"
    VALIDATION = "Validation"
    QUESTION = "Question"
    PROPOSAL = "Proposal"
    EFFICIENCY = "Efficiency"
    TASK = "Task"


OFFERED_TYPES = tuple(kind for kind in ItemType if kind not in (ItemType.PLAN, ItemType.SCHEDULED))
OFFERED_MARKS = tuple(mark for mark in ItemMark if mark is not ItemMark.WAITING_ON_QUESTION)


class NoStep(Enum):
    ABSENT = "no current step"


class NoPlan(Enum):
    ABSENT = "no parent plan"


class NoDesign(Enum):
    ABSENT = "no design decision"


@dataclass(frozen=True)
class DesignDetails:
    extra_keys: tuple[tuple[str, object], ...] = data_field(default=(), kw_only=True)


@dataclass(frozen=True)
class DesignNeeded(DesignDetails):
    """The owner must start the design."""


@dataclass(frozen=True)
class DesignStarted(DesignDetails):
    run: str
    started: datetime


@dataclass(frozen=True)
class DesignReady(DesignDetails):
    """The item has its design."""


@dataclass(frozen=True)
class DesignSkipped(DesignDetails):
    """The item needs no design."""


Design = DesignNeeded | DesignStarted | DesignReady | DesignSkipped


@dataclass(frozen=True)
class ListProof:
    id: str
    time: datetime
    source: str
    words: str
    link: str
    extra_keys: tuple[tuple[str, object], ...] = data_field(default=(), kw_only=True)


@dataclass(frozen=True)
class StepStarted:
    event_id: str
    working_count: int
    tool: str
    worker: str
    step: WorkStep
    started: datetime


@dataclass(frozen=True)
class NotBeforePassed:
    not_before: datetime


@dataclass(frozen=True)
class QueueDone:
    row: str


@dataclass(frozen=True)
class PlanApproved:
    revision: str
    button: Literal["Work on now", "Add to queue"]


@dataclass(frozen=True)
class UnknownLogEntry:
    raw: dict[str, object]


FormatEvent = StepStarted | NotBeforePassed | QueueDone | PlanApproved | UnknownLogEntry


class NoItemType(Enum):
    """The record or title supplies no type."""

    ABSENT = "no type"


# A failed change is a Bug and a validation is a Task (the List producer, item 941).
TYPE_BY_REPORT = {ReportKind.BUG: ItemType.BUG, ReportKind.ENHANCEMENT: ItemType.ENHANCEMENT,
                  ReportKind.FEATURE: ItemType.FEATURE,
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


CHANGE_VERDICT_NOTE = "Does not work for "


CHANGE_VERDICT_MULTILINE_NOTE = "Does not work (multiline) for "


CHANGE_VERDICT_SOURCE = "nate via Review"


ReportVerdict = page_frame.VerdictAction


@dataclass(frozen=True)
class RepairRevision:
    """Identify the repair and instructions that nate saw."""

    digest: str


class NoRepairRevision(Enum):
    ABSENT = "the item has no repair to check"


class RequestedBy(StrEnum):
    NATE = "nate"


SessionRequester = NewType("SessionRequester", str)


type ListRequester = RequestedBy | staff.StaffId | SessionRequester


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


EMPTY_TAG_LIST_TEXT = "none"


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
        validate_one_line(self.text, "tag")
        error = tag_character_error(self.text)
        if error:
            raise ListError(error)
        if "," in self.text:
            raise ListError("a tag cannot contain a comma")
        # List 2517: a tag name has no '#'. The page shows '#' before it, so a stored '#gpuhana' reads as 'gpuhana'.
        normalized = " ".join(self.text.lower().split()).lstrip("#").lstrip()
        if not normalized:
            raise ListError("a tag needs a name after '#'")
        if normalized == EMPTY_TAG_LIST_TEXT:
            raise ListError("'none' is reserved for an empty tag list")
        object.__setattr__(self, "text", normalized)


@dataclass(frozen=True)
class ItemChange:
    time: datetime
    what: LogContent
    source: str
    extra_keys: tuple[tuple[str, object], ...] = data_field(default=(), kw_only=True)
    verdict_action: bool = data_field(default=False, kw_only=True)
    activity_prefix: str = data_field(default="", kw_only=True)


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


@dataclass(frozen=True)
class PageRequest:
    """Identify the action and its input for a retry."""

    request: str
    action: Literal["change-feedback", "tell", "remove", "park", "unpark", "read", "question", "go-no", "scheduled-assignee", "follower-start", "action-words", "moved-form",
                    "producer-assignment", "owner-assignment", "scheduled-assignment", "start-assignment", "not-applied",
                    "unlink-item", "undo-unlink-item", "link-order", "link-item", "sequence-add", "sequence-unlink",
                    "start-delay", "edit-title", "edit-description", "unpause",
                    "answer-question", "turn-into", "choose-mockup", "work-on-now", "add-to-queue", "queue-move", "queue-top", "queue-bottom", ReportVerdict.WORKS, ReportVerdict.NOT_FIXED]
    words: str
    form_words: str = ""
    parked_until: Parking = NoTimestamp.UNSET

    def matches(self, submitted: PageRequest) -> bool:
        return (self.request == submitted.request and self.action == submitted.action
                and self.parked_until == submitted.parked_until
                and picture_links.same_request_words((self.words, submitted.words), (self.form_words, submitted.form_words)))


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


OWNER_MOVE_SOURCE = "Owner move"


class PageNoticeOrigin(StrEnum):
    LIST_PAGE = "List page"
    STUDIO = "Studio"
    CLI = "CLI"
    OWNER_MOVE = OWNER_MOVE_SOURCE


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
    action: Literal["tell", "remove", "park", "unpark", "read", "unpause", "go-no", "scheduled-assignee", "follower-start", "action-words", "moved-form",
                    "producer-assignment", "owner-assignment", "scheduled-assignment", "start-assignment", "not-applied",
                    ReportVerdict.NOT_FIXED] = "tell"
    form_words: str = ""
    parked_until: Parking = NoTimestamp.UNSET
    recipient: FeedbackRecipient = LegacyFeedbackRecipient.KEEPER

    additional_recipients: tuple[staff.StaffId, ...] = ()
    origin: PageNoticeOrigin = PageNoticeOrigin.LIST_PAGE
    carries_action_words: bool = False
    action_words_unconfirmed: bool = False
    priority: PriorityWordsRequest | NoPriorityWordsRequest = NoPriorityWordsRequest.ABSENT

    typed_words: bool = False
    choice_ids: tuple[str, ...] = ()
    delivered_at: Timestamp = NoTimestamp.UNSET
    recipient_names: tuple[tuple[staff.StaffId, str], ...] = ()
    confirmed_recipients: tuple[staff.StaffId, ...] = ()
    failed_recipients: tuple[staff.StaffId, ...] = ()

    @property
    def has_user_words(self) -> bool:
        return self.typed_words or self.carries_action_words

    @property
    def start_message(self) -> bool:
        """Tell if Start now of the owner queue wrote this message. It holds no words of nate (List 6313)."""
        return (self.action == "action-words" and self.origin is PageNoticeOrigin.STUDIO
                and not self.has_user_words and not self.form_words)

    @property
    def automatic_message(self) -> bool:
        return self.start_message or self.origin is PageNoticeOrigin.OWNER_MOVE

    @property
    def goes_to_producer(self) -> bool:
        """Tell if the message holds words of nate that the producer gets when a recipient left the staff."""
        return self.has_user_words or self.action in ("tell", "not-applied", "moved-form", "scheduled-assignee")

    @property
    def retry_after_alert(self) -> bool:
        # A record without saved failures is older than the automatic retry.
        return self.typed_words or self.studio_save_notice or self.automatic_message or bool(self.failed_recipients)

    def can_deliver(self) -> bool:
        return self.priority is NoPriorityWordsRequest.ABSENT or self.priority.save is PriorityWordsSave.SAVED

    @property
    def assignment_notice(self) -> bool:
        return self.action in ("producer-assignment", "owner-assignment", "scheduled-assignment", "start-assignment")

    @property
    def studio_save_notice(self) -> bool:
        return ((self.action == "action-words" and self.origin is PageNoticeOrigin.CLI)
                or (self.action in ("park", "unpause", "moved-form") and self.origin is PageNoticeOrigin.STUDIO)
                or (self.action == "read" and next_step_go_id(self.request) is None
                    and (self.origin is PageNoticeOrigin.STUDIO or bool(self.form_words.strip()))))

    def key(self) -> PageRequest:
        return PageRequest(self.request, self.action, self.words, self.form_words, self.parked_until)

    def recipient_id(self, keeper: staff.StaffId) -> staff.StaffId:
        return keeper if self.recipient is LegacyFeedbackRecipient.KEEPER else self.recipient

    def recipient_ids(self, keeper: staff.StaffId) -> tuple[staff.StaffId, ...]:
        recipient = self.recipient_id(keeper)
        return tuple(dict.fromkeys((recipient, *self.additional_recipients)))

    def with_failures(self, people: tuple[staff.StaffId, ...], members: staff.StaffSnapshot) -> PageFeedback:
        """Keep the name if a recipient leaves the staff before delivery."""
        names = dict(self.recipient_names)
        for person in people:
            if person not in names and (row := members.by_id(person)) is not None:
                names[person] = row.name
        return replace(self, failed_recipients=people, recipient_names=tuple(names.items()))

    def remaining_recipients(self, keeper: staff.StaffId) -> tuple[staff.StaffId, ...]:
        return tuple(person for person in self.recipient_ids(keeper) if person not in self.confirmed_recipients)


class AskKind(StrEnum):
    GO = "go"
    APPROVAL = "approval"
    CHOICE = "choice"


ASK_ID = re.compile(r"A[1-9][0-9]*")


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
    CHOICE = "choice ask"
    APPROVAL = "approval ask"
    LEGACY = "Go ask without team details"


@dataclass(frozen=True)
class GoRequestDetails:
    team: staff.StaffId
    stops: str
    command: str = ""


@dataclass(frozen=True)
class ChoiceDetails:
    answers: tuple[str, ...]
    then: str

    def __post_init__(self) -> None:
        if not 2 <= len(self.answers) <= 4 or len({" ".join(a.split()) for a in self.answers}) != len(self.answers):
            raise ListError("a choice needs 2 to 4 different answers")
        for answer in self.answers:
            validate_one_line(answer, "--answer")
        validate_one_line(self.then, "--then")


type AskDetails = GoRequestDetails | NoGoDetails | ChoiceDetails


@dataclass(frozen=True)
class ChoiceAnswered:
    closed: datetime
    go_id: str
    answer: str
    state: ClassVar[GoState] = GoState.GIVEN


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


type AskStatus = AskOpen | AskGiven | ChoiceAnswered | GoRunning | GoDone | GoRefused | GoClosedInTab | GoClosedNo | AskWithdrawnState


@dataclass(frozen=True)
class Ask:
    """Record a question, a Go request or an approval request on the List page."""

    ask_id: str
    kind: AskKind
    what: str
    why: str
    target: staff.StaffId
    config: bool
    opened: datetime
    details: AskDetails = NoGoDetails.LEGACY
    status: AskStatus = AskOpen()

    def __post_init__(self) -> None:
        if self.kind is AskKind.APPROVAL and self.details is NoGoDetails.LEGACY:
            object.__setattr__(self, "details", NoGoDetails.APPROVAL)

    @property
    def state(self) -> GoState:
        return self.status.state

    @property
    def team(self) -> staff.StaffId | NoGoDetails:
        if isinstance(self.details, ChoiceDetails):
            return NoGoDetails.CHOICE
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
        return self.status.go_id if isinstance(self.status, (AskGiven, ChoiceAnswered, GoRunning, GoResult)) else ""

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


PAGE_SOURCE = "nate via Studio"
TOP_PRIORITY_SOURCE = "nate via top-priority"


# Log lines saved before List 503 name the Studio by its old name. They keep that name.
PAGE_SOURCES = (PAGE_SOURCE, "nate via List")


IMAGE_ANSWER_SOURCE = "nate via Images"


_LEGACY_RECEIPT = "List request receipt: "


# Old records start page feedback with "Feedback to <the List producer's name>: ".
_LEGACY_FEEDBACK = re.compile(r"Feedback to [\w-]+: ")


TAG_CHANGE_NOTE = "Tags: "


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
class AwaitingArrival:
    """The sender holds the instruction. The producer hears of it at the report time."""
    report_at: datetime


@dataclass(frozen=True)
class AwaitingConfirmation:
    deadline: datetime


class RunResult(StrEnum):
    CONFIRMED = "confirmed"
    NOT_CONFIRMED = "not confirmed"
    MANUALLY_SETTLED = "manually settled"


RunConfirmation = AwaitingInstruction | AwaitingArrival | AwaitingConfirmation | RunResult


class RunNotice(StrEnum):
    OWNER_START = "owner start"
    PRODUCER_START = "producer start"
    PRODUCER_HELD = "producer held"
    PRODUCER_TIMEOUT = "producer timeout"
    # Only older records hold this phone push; the List never sends it.
    USER_TIMEOUT = "user timeout"


START_NOTICES = (RunNotice.OWNER_START, RunNotice.PRODUCER_START)


def run_start_notices(owner: staff.StaffId, producer: staff.StaffId) -> tuple[RunNotice, ...]:
    """One person who is the owner and the producer gets the instruction only."""
    return (RunNotice.OWNER_START,) if owner == producer else START_NOTICES


TIMEOUT_NOTICES = (RunNotice.PRODUCER_TIMEOUT,)


_OLDER_TIMEOUT_NOTICES = (RunNotice.USER_TIMEOUT, RunNotice.PRODUCER_TIMEOUT)


class NoticeState(StrEnum):
    READY = "ready"
    SENDING = "sending"
    HELD = "held"
    ACCEPTED = "accepted"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class ScheduledNotice:
    kind: RunNotice
    state: NoticeState = NoticeState.READY

    def needs_check(self) -> bool:
        return self.kind is not RunNotice.USER_TIMEOUT and self.state in (NoticeState.READY, NoticeState.SENDING, NoticeState.HELD)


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

    def end_hold(self, state: NoticeState = NoticeState.ACCEPTED) -> RunDelivery:
        """Settle the instruction and drop a held message that the producer did not get yet."""
        return replace(self, notices=tuple(
            replace(notice, state=state) if notice.kind is RunNotice.OWNER_START else notice for notice in self.notices
            if notice != ScheduledNotice(RunNotice.PRODUCER_HELD)))

    def log_text(self) -> str:
        due = schedule_time_text(self.run.start)
        match self.confirmation:
            case RunResult.CONFIRMED:
                status = "Confirmed."
            case RunResult.NOT_CONFIRMED:
                status = "No confirmation."
            case RunResult.MANUALLY_SETTLED:
                status = "Settled by a manual state change."
            case AwaitingInstruction.OWNER:
                status = "Sending the instruction."
            case AwaitingArrival():
                status = "Instruction held. Not delivered yet."
            case AwaitingConfirmation():
                owner = next(notice for notice in self.notices if notice.kind is RunNotice.OWNER_START)
                status = ("Instruction sent. Waiting for confirmation." if owner.state is NoticeState.ACCEPTED
                          else "Instruction uncertain. Waiting for confirmation.")
        if self.run.start_feedback and any(notice.kind in START_NOTICES and notice.state is NoticeState.UNCERTAIN
                                           for notice in self.notices):
            status += " Delivery of Nate's words is uncertain."
        return f"Scheduled run due {due}. {status}"


class QuestionItemKind(StrEnum):
    TO_NATE = "question to nate"
    FROM_NATE = "question from nate"


class NoQuestionItem(Enum):
    ORDINARY = "ordinary List item"


@dataclass(frozen=True)
class NativeQuestionItem:
    kind: QuestionItemKind
    source_key: str


class FoundWorkAnswer(StrEnum):
    ADD = "add"
    DENY = "deny"
    START = "start"
    QUEUE = "queue"

    @property
    def label(self) -> str:
        return {self.ADD: "Add it to this item", self.DENY: "Deny it",
                self.START: "New item, work on now", self.QUEUE: "New item, add to queue"}[self]


class WordsOnly(Enum):
    ANSWER = "words"


class NoNewItem(Enum):
    ABSENT = "no new item"


@dataclass(frozen=True)
class WaitingWork:
    pass


@dataclass(frozen=True)
class ContinuingWork:
    pass


@dataclass(frozen=True)
class FoundWork:
    title: str
    words: str
    done_when: str
    item_type: ItemType
    recommended: FoundWorkAnswer
    reason: str


@dataclass(frozen=True)
class AgentQuestionOpen:
    pass


@dataclass(frozen=True)
class AgentQuestionAnswer:
    time: datetime
    words: str
    answer: FoundWorkAnswer | WordsOnly
    number: int | NoNewItem = NoNewItem.ABSENT


@dataclass(frozen=True)
class AgentQuestionWithdrawal:
    time: datetime
    reason: str


@dataclass(frozen=True)
class AgentQuestion:
    question_id: str
    request: str
    asker: staff.StaffId
    words: str
    opened: datetime
    subject: WaitingWork | ContinuingWork | FoundWork
    status: AgentQuestionOpen | AgentQuestionAnswer | AgentQuestionWithdrawal = AgentQuestionOpen()


@dataclass(frozen=True)
class AgentQuestionAsked:
    question: AgentQuestion


@dataclass(frozen=True)
class AgentQuestionAnswered:
    question: AgentQuestion


@dataclass(frozen=True)
class AgentQuestionWithdrawn:
    question: AgentQuestion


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
    question_history: str = ""
    record_details: new_records.RecordDetails = data_field(default_factory=dict)
    question_registration: str = ""
    conversation: list_exchange.Conversation | None = None

    part_of: int | NoPlan = NoPlan.ABSENT
    design: Design | NoDesign = NoDesign.ABSENT
    working_count: int = 0
    not_before: Timestamp = NoTimestamp.UNSET
    later_reports: tuple[ListReport, ...] = ()
    proofs: tuple[ListProof, ...] = ()
    agent_questions: tuple[AgentQuestion, ...] = ()
    display_only: bool = data_field(default=False, compare=False, repr=False)
    # A display row has no messages. It names the questions of nate that wait in its conversation here.
    waiting_question_ids: tuple[str, ...] = data_field(default=(), compare=False, repr=False)
    # The open questions of nate on the changes of the item, for the Late mark of a display row.
    waiting_change_question_ids: tuple[str, ...] = data_field(default=(), compare=False, repr=False)
    # The agent that nate asked in New item, while that question waits. A display row has no record that names it.
    asked_agent: staff.StaffId | None = data_field(default=None, compare=False, repr=False)
    # A published row has no log, so it carries the result of the_list.nate_waits_for_team.
    published_team_turn: bool | None = data_field(default=None, compare=False, repr=False)
    # A published row also carries the result of the_list.tell_waits.
    published_tell_waits: bool | None = data_field(default=None, compare=False, repr=False)
    unknown_fields: tuple[tuple[str, str], ...] = ()
    unknown_sections: tuple[tuple[str, str], ...] = ()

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
        late = _late_answers(self)
        for index in range(len(self.log) - 1, -1, -1):
            entry = self.log[index]
            if index in late:
                continue
            if isinstance(entry.what, (QuestionAnswered, ReturnedAnswer)):
                if entry.time == self.unread_since:
                    return
                break
            if (isinstance(entry.what, MarkedRead) and read_through(entry) >= self.unread_since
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
                not bug and (not isinstance(ask_report(self), ListReport) or self.state is not ItemState.DELIVERED)):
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


def native_question_origins(exchanges: Iterable[list_exchange.FiledExchange]) -> set[NativeQuestionItem]:
    return {NativeQuestionItem(kind, exchange.source_key) for exchange in exchanges
            if isinstance(kind := native_question_kind(exchange), QuestionItemKind)}


class AllItems(StrEnum):
    INCLUDED = "all items"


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


class LogFields(ItemFieldChanges, total=False):
    part_of: int | NoPlan
    design: Design | NoDesign
    working_count: int
    not_before: datetime
    eta: Eta | LegacyEtaWord
    state: ItemState | LegacyWaitState
    parked_until: Parking
    closing_words: str
    closer_name: str


DISPLAY_LOG_FIELDS = LogFields.__annotations__.keys() - {"part_of", "design", "working_count", "not_before"}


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
        event = super().__new__(cls, f"{CHANGE_VERDICT_NOTE}{evidence_key}: " + " ".join(words.splitlines()))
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


def read_through(change: ItemChange) -> datetime:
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
class GoReturned:
    """Keep why the action of a checked Go did not start. The Go is valid again."""

    ask: Ask
    reason: str


@dataclass(frozen=True)
class GoNotDelivered:
    """Show nate that the Go message did not reach one recipient."""

    ask: Ask
    recipient: staff.StaffId


PageReceipt = PageRequest | QuestionRequestReceipt | UnparkNoChangeReceipt


PageActivity = PageFeedback | PageReceipt


ListEvent = (AgentQuestionAsked | AgentQuestionAnswered | AgentQuestionWithdrawn | FormatEvent | FieldChange | TagsChanged | QuestionAnswered | ReturnedAnswer | QuestionClosed | MarkedRead | Reopened
             | Unparked | ReviewLinksChanged | EvidenceCopyRemoved | AskOpened
             | AskWithdrawn | GoGiven | GoStateChanged | GoReturned | GoNotDelivered | PageActivity)


LogContent = str | ListEvent


class UnallocatedQuestions(record_store.NumberedRecords):
    """Use the private Q number until a List producer can allocate a public number."""

    def __init__(self, owner: staff.StaffId) -> None:
        super().__init__(owner, "unallocated-list", "L", "List question", ListError)

    @override
    def path(self, identity: str) -> Path:
        return super().path(identity).with_name(f"Q{identity[1:]}.md")


def question_store(path: Path) -> record_store.NumberedRecords:
    owner = staff.StaffId(path.parent.parent.name)
    return UnallocatedQuestions(owner) if path.parent.name == "unallocated-list" else item_store(owner)


def load_question_item(path: Path, sources: list[Path] | None = None) -> ListItem:
    return load_from_store(question_store(path), "L" + path.stem[1:], kept_zone(), sources=sources)


def item_store(keeper: staff.StaffId) -> record_store.NumberedRecords:
    return list_draft.list_records(keeper, ListError)


def folder(keeper: staff.StaffId) -> Path:
    return item_store(keeper).folder()


def list_folder_identity(keeper: staff.StaffId) -> Path:
    return record_store.folder_identity(folder(keeper))


def short_list_time(moment: datetime, zone: tzinfo | None) -> str:
    local = moment.astimezone(zone)
    return f"{local:%b} {local.day} {local:%H:%M %Z}"


def time_value(text: str) -> Timestamp:
    """Read an offset time or a local date; an empty field has no timestamp."""
    if not text:
        return NoTimestamp.UNSET
    value = datetime.fromisoformat(text)
    if len(text) == 10:
        value = value.replace(tzinfo=user_zone())
    validate_time(value)
    return value


def read_parking_time(text: str) -> question_path.LaterValue:
    def local_date(value: datetime) -> datetime:
        if len(text) != 10:
            validate_time(value)
        return value.replace(tzinfo=user_zone())

    return question_path.read_later(text, local_date)


def parking_value(text: str) -> Parking:
    return read_parking_time(text) if text else NoTimestamp.UNSET


def later_value(parking: Parking) -> question_path.Later:
    return question_path.NO_LATER if parking is NoTimestamp.UNSET else parking


def request_parking(value: Parking) -> Parking:
    return value.astimezone(UTC) if isinstance(value, datetime) else value


def required_time(text: str) -> datetime:
    value = time_value(text)
    if not isinstance(value, datetime):
        raise ListError("a required time is empty")
    return value


def scheduled_time(text: str) -> datetime:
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
            _ = validate_schedule_time(value.replace(tzinfo=named))
            raise ListError("the start offset does not match its time zone")
        value = local
    _ = validate_schedule_time(value)
    return value


def validate_schedule_time(value: datetime) -> datetime:
    try:
        return repeat_rule.start_instant(value)
    except ValueError as error:
        raise ListError(str(error)) from None


def schedule_time_text(value: datetime) -> str:
    zone = value.tzinfo
    return value.isoformat() + (f"[{zone.key}]" if isinstance(zone, ZoneInfo) else "")


def scheduled_run_fields(run: ScheduledRun) -> dict[str, object]:
    fields: dict[str, object] = {"start": schedule_time_text(run.start), "do": run.words}
    if run.start_feedback:
        fields["start_feedback"] = run.start_feedback
    return fields


def _read_scheduled_run(fields: dict[str, object]) -> ScheduledRun:
    return ScheduledRun(scheduled_time(field_text(fields.get("start"), "start")),
                        field_text(fields.get("do"), "do"),
                        field_text(fields.get("start_feedback", ""), "start_feedback"))


def schedule_fields(schedule: Schedule) -> dict[str, object] | None:
    if isinstance(schedule, NoSchedule):
        return None
    first = schedule.first if isinstance(schedule, ScheduledSeries) else schedule
    fields = scheduled_run_fields(first)
    if isinstance(schedule, ScheduledSeries):
        fields.update(repeat=schedule.rule.rrule, run_allowance=schedule.run_allowance,
                      runs_before=schedule.run_number_offset, runs_used=schedule.runs_used,
                      finished_runs=sorted(schedule.finished_runs))
        if isinstance(schedule.following_runs, RetainedFollowingRuns):
            fields["following_runs"] = sorted(schedule.following_runs.numbers)
        fields["exceptions"] = [
            {"number": entry.number, "removed": True, "words": entry.run.words} if isinstance(entry.run, SkippedRun)
            else {"number": entry.number, **scheduled_run_fields(entry.run)}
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


def decode_schedule(raw: object, legacy_allowance: Callable[[], int]) -> Schedule:
    if raw is None:
        return NoSchedule.UNSET
    fields = json_fields(raw)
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
            entry = json_fields(raw_row)
            number = entry.get("number")
            if type(number) is not int:
                raise ListError("a schedule exception needs a run number")
            if entry.keys() in ({"number", "removed"}, {"number", "removed", "words"}) and entry["removed"] is True:
                run: ScheduledRun | SkippedRun = SkippedRun(field_text(entry.get("words", ""), "skip words"))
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
        schedule = ScheduledSeries(first, repeat_rule.parse(field_text(fields["repeat"], "repeat")), run_allowance,
                                   run_number_offset, tuple(exceptions), runs_used, finished, following_runs)
    validate_schedule(schedule)
    return schedule


def read_run_delivery(raw: object) -> RunDelivery:
    fields = json_fields(raw)
    index = fields.get("log_index")
    if type(index) is not int:
        raise ListError("invalid scheduled run log reference")
    confirm_by = field_text(fields.get("confirm_by"), "confirm_by")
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
        name = field_text(fields["confirmation"], "confirmation")
        if name == "waiting for confirmation":
            confirmation: RunConfirmation = AwaitingConfirmation(required_time(confirm_by))
        elif name == "waiting for arrival":
            confirmation = AwaitingArrival(required_time(confirm_by))
        else:
            if confirm_by:
                raise ListError("unexpected scheduled run confirmation deadline")
            confirmation = AwaitingInstruction.OWNER if name == AwaitingInstruction.OWNER else RunResult(name)
    else:
        # An earlier delivery can have attempted a send without saving acceptance.
        pending = fields.get("pending")
        if not isinstance(pending, list):
            raise ListError("invalid pending scheduled run notices")
        outstanding = tuple(RunNotice(field_text(kind, "pending notice")) for kind in cast(list[object], pending))
        result = field_text(fields.get("result"), "result")
        if result == "waiting":
            confirmation = (AwaitingInstruction.OWNER if RunNotice.OWNER_START in outstanding
                            else AwaitingConfirmation(required_time(confirm_by)))
        else:
            confirmation = RunResult(result)
        kinds = (*START_NOTICES, *TIMEOUT_NOTICES) if confirmation is RunResult.NOT_CONFIRMED else START_NOTICES
        notices = [ScheduledNotice(kind, NoticeState.SENDING if kind in outstanding else NoticeState.ACCEPTED)
                   for kind in kinds]
    return RunDelivery(field_text(fields.get("key"), "key"),
                       _read_scheduled_run(fields),
                       field_text(fields.get("title"), "title"),
                       staff_id(field_text(fields.get("owner"), "owner"), "run owner"),
                       staff_id(field_text(fields.get("producer"), "producer"), "run producer"),
                       index, confirmation, tuple(notices))


def _read_run_deliveries(fields: dict[str, str]) -> tuple[RunDelivery, ...]:
    if "run_deliveries" not in fields:
        legacy = cast(object, json.loads(fields.get("run_delivery", "null")))
        return (read_run_delivery(legacy),) if legacy is not None else ()
    rows = cast(object, json.loads(fields["run_deliveries"]))
    if not isinstance(rows, list):
        raise ListError("invalid scheduled run deliveries")
    return tuple(read_run_delivery(row) for row in cast(list[object], rows))


def _validate_scheduled_run(run: ScheduledRun) -> None:
    _ = validate_schedule_time(run.start)
    if not field_text(run.words, "do").strip():
        raise ListError("a Scheduled item needs words for At that time, do this")


def validate_schedule(schedule: object) -> None:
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
            _ = field_text(entry.run.words, "skip words")


def series_run_limit() -> int:
    settings = conf.read("the_list")
    limit = settings.origin("series_run_limit", conf.positive_whole)
    if not isinstance(limit, conf.UsableLiveValue):
        raise ListError(f"a repeat needs a valid series_run_limit in {settings.source}")
    return limit.value


def time_text(value: Timestamp) -> str:
    return value.isoformat() if isinstance(value, datetime) else ""


ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[0-9:.+Z-]+)?")


def next_check_value(text: str) -> NextCheck:
    if not text or ISO_TIME.fullmatch(text):
        return time_value(text)
    validate_one_line(text, "next check")
    return CheckCondition(text)


def next_check_text(value: NextCheck) -> str:
    return value.text if isinstance(value, CheckCondition) else time_text(value)


def eta_value(text: str) -> Eta:
    if text in LegacyEtaWord:
        return EtaStatus.NO_ETA_YET
    if text in EtaStatus:
        return EtaStatus(text)
    parts = text.split("/")
    if len(parts) not in (1, 2) or not all(ISO_TIME.fullmatch(part) for part in parts):
        validate_one_line(text, "ETA")
        return EtaDescription(text)
    if len(parts) == 1:
        return required_time(text)
    earliest, latest = (required_time(part) for part in parts)
    if earliest > latest:
        raise ListError("the ETA range ends before it starts")
    return EtaRange(earliest, latest)


def eta_text(value: Eta | LegacyEtaWord) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, EtaRange):
        return f"{value.earliest.isoformat()}/{value.latest.isoformat()}"
    return value.text if isinstance(value, EtaDescription) else value.value


def eta_value_kind(eta: Eta | LegacyEtaWord) -> Literal["text", "time or status"]:
    return "text" if isinstance(eta, EtaDescription) else "time or status"


def read_eta(text: str, kind: str) -> Eta:
    if kind == "text":
        validate_one_line(text, "ETA")
        return EtaStatus.NO_ETA_YET if text in LegacyEtaWord else EtaDescription(text)
    if kind == "time or status":
        if len(text) == 10 and ISO_TIME.fullmatch(text):
            return date.fromisoformat(text)
        eta = eta_value(text)
        if not isinstance(eta, EtaDescription):
            return eta
    raise ListError("the ETA value must match its kind")


def validate_one_line(value: str, name: str) -> None:
    if not value.strip() or value.splitlines() != [value]:
        raise ListError(f"{name} must have one nonempty line")


def validate_log_line(value: str, name: str) -> None:
    if not value.strip() or "\n" in value or "\r" in value:
        raise ListError(f"{name} must have one nonempty line")


def validate_log_source(source: str) -> None:
    validate_log_line(source, "source")
    if " — " in source:
        raise ListError("A log source cannot contain its separator.")


def staff_id(value: str, name: str) -> staff.StaffId:
    """Read a staff ID in a List record."""
    if not value or Path(value).name != value or value in (".", ".."):
        raise ListError(f"invalid {name} staff id")
    return staff.StaffId(value)


def field_text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise ListError(f"invalid List field: {name}")
    return value


# Records written before item 941 keep the old state names.
LEGACY_STATES = {"Waiting for nate": LegacyWaitState.NEEDS_ME, "Repaired": ItemState.DELIVERED, "Done": ItemState.CLOSED}


# A Done record has no closed time. It reads as Closed at its last update.
_LEGACY_DONE = "Done"


def read_stored_state(value: str) -> ItemState | LegacyWaitState:
    if value in LEGACY_STATES:
        return LEGACY_STATES[value]
    if value in LegacyWaitState:
        return LegacyWaitState(value)
    if value not in ItemState:
        raise ListError("invalid item state")
    return ItemState(value)


def read_marks(value: object) -> frozenset[ItemMark]:
    if not isinstance(value, list):
        raise ListError("marks must be a list")
    marks: set[ItemMark] = set()
    for mark in cast(list[object], value):
        word = field_text(mark, "mark")
        if word not in ItemMark:
            raise ListError(f"invalid item mark: {word}")
        marks.add(ItemMark(word))
    return frozenset(marks)


def ordered_marks(marks: frozenset[ItemMark]) -> list[ItemMark]:
    return [mark for mark in ItemMark if mark in marks]


def with_marks(item: ListItem, marks: frozenset[ItemMark]) -> ListItem:
    sentence = item.needs_me_sentence if ItemMark.NEEDS_ME in marks else ""
    return replace(item, marks=marks, needs_me_sentence=sentence)


def read_requester(value: str) -> ListRequester:
    if value in RequestedBy:
        return RequestedBy(value)
    if staff_record.valid_staff_id(value):
        return staff.StaffId(value)
    if value.endswith(new_item_dialog.NO_STAFF_ROW):
        session = value.removesuffix(new_item_dialog.NO_STAFF_ROW)
        if new_item_dialog.valid_filing_session(session):
            return SessionRequester(value)
    raise ListError(f"invalid requester {value!r}: give nate, a staff ID or a filing session")


REQUESTER_REPAIR = "~/.claude/scripts/lib/py ~/.claude/scripts/production/repair_list_requesters.py --write"


def _saved_requester(value: str) -> ListRequester:
    """Read a saved requester; the refusal names the repair of an old record that holds a producer name (List 3016)."""
    try:
        return read_requester(value)
    except ListError as error:
        raise ListError(f"{error}. The List producer repairs old records with: {REQUESTER_REPAIR}") from None


def _validate_unit(value: str) -> None:
    if value and value.splitlines() != [value]:
        raise ListError("unit must have one line")


def validate_time(value: Timestamp) -> None:
    if isinstance(value, datetime) and value.utcoffset() is None:
        raise ListError("a time must have a time zone")


def validate_closing_words(value: str) -> None:
    if not value.strip():
        raise ListError("closing words must not be empty")


def _validate_dependencies(entries: tuple[ItemDependency, ...], number: int) -> None:
    for dependency in entries:
        if dependency.number < 1 or dependency.number == number:
            raise ListError("an item cannot depend on itself or a nonpositive number")
        validate_one_line(dependency.condition, "dependency condition")
    if len({entry.number for entry in entries}) != len(entries):
        raise ListError("a dependency number must occur only once")


def _validate_related(entries: tuple[int, ...], number: int) -> None:
    if any(entry < 1 or entry == number for entry in entries):
        raise ListError("a related number must name another positive item")


def validate_review_keys(keys: tuple[str, ...]) -> None:
    if len(set(keys)) != len(keys):
        raise ListError("a review key must occur only once")
    for key in keys:
        validate_one_line(key, "review key")


def validate_ask(ask: Ask) -> None:
    if ASK_ID.fullmatch(ask.ask_id) is None or ask.kind not in AskKind:
        raise ListError("invalid List ask")
    validate_one_line(ask.what, "ask what")
    validate_one_line(ask.why, "ask why")
    _ = staff_id(ask.target, "ask target")
    for moment in (ask.opened, ask.closed):
        validate_time(moment)
    if isinstance(ask.status, (AskGiven, ChoiceAnswered, GoRunning, GoResult)):
        if not ask.go_id or any(char.isspace() for char in ask.go_id):
            raise ListError("a grant needs a go id without spaces")
    if ask.kind is AskKind.CHOICE:
        if not isinstance(ask.details, ChoiceDetails):
            raise ListError("a choice needs answers and a Then line")
        if isinstance(ask.status, ChoiceAnswered):
            if ask.status.answer not in ask.details.answers:
                raise ListError("the answer must match a choice")
        elif not isinstance(ask.status, (AskOpen, AskWithdrawnState)):
            raise ListError("invalid choice status")
        return
    if isinstance(ask.status, ChoiceAnswered):
        raise ListError("only a choice can have an answer")
    if ask.kind is AskKind.APPROVAL:
        if ask.details is not NoGoDetails.APPROVAL or not isinstance(ask.status, (AskOpen, AskGiven, AskWithdrawnState)):
            raise ListError("an approval cannot have Go request fields")
    elif isinstance(ask.details, GoRequestDetails):
        _ = staff_id(ask.details.team, "Go team")
        validate_one_line(ask.details.stops, "Go stops")
        if len(ask.details.command) > 200:
            raise ListError("Go command must have at most 200 characters")
        if ask.details.command:
            validate_one_line(ask.details.command, "Go command")
    elif ask.details is not NoGoDetails.LEGACY:
        raise ListError("invalid Go request details")
    if isinstance(ask.status, GoResult):
        validate_one_line(ask.status.result, "Go result")
        validate_time(ask.status.result_at)


def _validate_asks(asks: tuple[Ask, ...]) -> None:
    for ask in asks:
        validate_ask(ask)
    if len({ask.ask_id for ask in asks}) != len(asks):
        raise ListError("an ask id must occur only once")


_ASK_FIELDS: frozenset[str] = frozenset(("ask_id", "kind", "what", "why", "target", "config", "opened", "closed", "go_id"))


def _read_ask(value: object) -> Ask:
    fields = json_fields(value)
    withdrawn = fields.get("withdrawn") is True
    expected = set(_ASK_FIELDS)
    if withdrawn:
        expected.add("withdrawn")
    explicit_state = "state" in fields
    if explicit_state:
        expected.add("state")
    if not expected <= fields.keys():
        raise ListError("invalid List ask")
    text = {name: field_text(fields[name], name) for name in _ASK_FIELDS if name != "config"}
    if not isinstance(fields["config"], bool) or text["kind"] not in AskKind:
        raise ListError("invalid List ask")
    kind = AskKind(text["kind"])
    if explicit_state and kind is AskKind.CHOICE:
        raise ListError("a choice cannot have a Go state")
    if explicit_state and kind is not AskKind.GO:
        raise ListError("an approval cannot have Go request fields")
    details: AskDetails = NoGoDetails.APPROVAL if kind is AskKind.APPROVAL else NoGoDetails.LEGACY
    if explicit_state and {"team", "stops", "command"} & fields.keys():
        expected.update(("team", "stops"))
        if "command" in fields:
            expected.add("command")
        details = GoRequestDetails(staff.StaffId(field_text(fields.get("team"), "team")),
                                   field_text(fields.get("stops"), "stops"),
                                   field_text(fields.get("command", ""), "command"))
    state = (GoState(field_text(fields["state"], "state")) if explicit_state else
             GoState.WITHDRAWN if withdrawn else GoState.GIVEN if text["closed"] else GoState.OPEN)
    if kind is AskKind.CHOICE:
        expected.update(("answers", "then"))
        answers = fields.get("answers")
        if not isinstance(answers, list):
            raise ListError("a choice needs a list of answers")
        details = ChoiceDetails(tuple(field_text(a, "answer") for a in cast(list[object], answers)),
                                field_text(fields.get("then"), "then"))
        if state is GoState.GIVEN:
            expected.add("answer")
    if state in (GoState.DONE, GoState.REFUSED):
        expected.update(("result", "result_at"))
    if (fields.keys() != expected or (withdrawn and state is not GoState.WITHDRAWN)
            or bool(text["closed"]) != (state is not GoState.OPEN)
            or bool(text["go_id"]) != (state in (GoState.GIVEN, GoState.RUNNING, GoState.DONE, GoState.REFUSED))):
        raise ListError("invalid List ask")
    status = _read_ask_status(state, text, fields)
    ask = Ask(text["ask_id"], kind, text["what"], text["why"], staff.StaffId(text["target"]),
              fields["config"], required_time(text["opened"]), details, status)
    validate_ask(ask)
    return ask


def _read_ask_status(state: GoState, text: dict[str, str], fields: dict[str, object]) -> AskStatus:
    if state is GoState.OPEN:
        return AskOpen()
    closed = required_time(text["closed"])
    match state:
        case GoState.GIVEN:
            if "answer" in fields:
                return ChoiceAnswered(closed, text["go_id"], field_text(fields["answer"], "answer"))
            return AskGiven(closed, text["go_id"])
        case GoState.RUNNING:
            return GoRunning(closed, text["go_id"])
        case GoState.DONE | GoState.REFUSED:
            result = GoDone if state is GoState.DONE else GoRefused
            return result(closed, text["go_id"], field_text(fields["result"], "result"),
                          required_time(field_text(fields["result_at"], "result_at")))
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


FOUND_WORK_TYPES = (ItemType.BUG, ItemType.ENHANCEMENT, ItemType.FEATURE, ItemType.INVESTIGATION, ItemType.TASK)


def validate_agent_question(q: AgentQuestion) -> None:
    if not re.fullmatch(r"W[1-9][0-9]*", q.question_id) or not q.words.strip():
        raise ListError("A question needs an ID and words.")
    _ = request_id(q.request)
    _ = staff_id(q.asker, "asker")
    _validate_required_time(q.opened)
    subject = q.subject
    if isinstance(subject, FoundWork):
        validate_one_line(subject.title, "found work title")
        if (subject.item_type not in FOUND_WORK_TYPES or not subject.reason.strip()
                or not subject.done_when.strip() or subject.words != q.words):
            raise ListError("Found work needs a valid type, words, a result and a reason.")
    status = q.status
    if isinstance(status, AgentQuestionOpen):
        return
    _validate_required_time(status.time)
    if isinstance(status, AgentQuestionWithdrawal):
        if not status.reason.strip():
            raise ListError("Give a reason to withdraw the question.")
        return
    if isinstance(subject, FoundWork) != isinstance(status.answer, FoundWorkAnswer):
        raise ListError("Choose a valid answer for this question.")
    if status.answer is WordsOnly.ANSWER and not status.words.strip():
        raise ListError("Enter an answer.")
    creates = status.answer in (FoundWorkAnswer.START, FoundWorkAnswer.QUEUE)
    if creates != isinstance(status.number, int) or isinstance(status.number, int) and status.number < 1:
        raise ListError("Invalid new item number for the answer.")


def agent_question_fields(q: AgentQuestion) -> dict[str, object]:
    fields: dict[str, object] = {"id": q.question_id, "request": q.request, "asker": q.asker,
                                 "words": q.words, "opened": time_text(q.opened)}
    subject = q.subject
    if isinstance(subject, FoundWork):
        fields.update(subject="found", title=subject.title, done_when=subject.done_when,
                      item_type=subject.item_type, recommended=subject.recommended, reason=subject.reason)
    else:
        fields["subject"] = "waits" if isinstance(subject, WaitingWork) else "continues"
    status = q.status
    if isinstance(status, AgentQuestionOpen):
        fields["status"] = "open"
    elif isinstance(status, AgentQuestionWithdrawal):
        fields.update(status="withdrawn", time=time_text(status.time), withdrawal=status.reason)
    else:
        fields.update(status="answered", time=time_text(status.time), reply=status.words, answer=status.answer.value)
        if isinstance(status.number, int):
            fields["number"] = status.number
    return fields


def _read_agent_question(value: object) -> AgentQuestion:
    fields = json_fields(value)

    def text(key: str) -> str:
        return field_text(fields[key], key)

    words = text("words")
    subject: WaitingWork | ContinuingWork | FoundWork
    match text("subject"):
        case "waits":
            subject = WaitingWork()
        case "continues":
            subject = ContinuingWork()
        case "found":
            subject = FoundWork(text("title"), words, text("done_when"), ItemType(text("item_type")),
                                FoundWorkAnswer(text("recommended")), text("reason"))
        case _:
            raise ListError("Invalid question subject.")
    status: AgentQuestionOpen | AgentQuestionAnswer | AgentQuestionWithdrawal
    match text("status"):
        case "open":
            status = AgentQuestionOpen()
        case "withdrawn":
            status = AgentQuestionWithdrawal(required_time(text("time")), text("withdrawal"))
        case "answered":
            answer = WordsOnly.ANSWER if text("answer") == "words" else FoundWorkAnswer(text("answer"))
            number = fields.get("number", NoNewItem.ABSENT)
            if type(number) is not int and number is not NoNewItem.ABSENT:
                raise ListError("Invalid found work number.")
            status = AgentQuestionAnswer(required_time(text("time")), text("reply"), answer, number)
        case _:
            raise ListError("Invalid question status.")
    question = AgentQuestion(text("id"), text("request"), staff_id(text("asker"), "asker"), words,
                             required_time(text("opened")), subject, status)
    validate_agent_question(question)
    if fields.keys() != agent_question_fields(question).keys():
        raise ListError("Invalid fields for this question.")
    return question


def validate_item_text(item: ListItem) -> None:
    validate_one_line(item.title, "title")
    if item.needs_me_sentence:
        validate_one_line(item.needs_me_sentence, "Needs me sentence")
    if item.state is ItemState.CLOSED:
        validate_closing_words(item.closing_words)
    if item.state is ItemState.DELIVERED and isinstance(ask_report(item), ListReport):
        validate_one_line(item.next_step, "how to try the repair")
    for name, value in (("next_step", item.next_step), ("latest_status", item.latest_status),
                        ("evidence", item.evidence), ("done_when", item.done_when)):
        _ = field_text(value, name)


def validate_item(item: ListItem) -> None:
    if item.number < 1:
        raise ListError("number must be positive")
    if item.part_of is not NoPlan.ABSENT:
        _ = _part_of(item.part_of, item.number)
    _ = _working_count(item.working_count)
    if item.design is not NoDesign.ABSENT:
        _validate_design(item.design)
    if item.not_before is not NoTimestamp.UNSET:
        _validate_required_time(item.not_before)
    validate_item_text(item)
    _ = staff_id(item.owner, "owner")
    _ = staff_id(item.producer, "producer")
    _validate_unit(item.unit)
    if item.state not in ItemState:
        raise ListError("invalid item state")
    if not item.marks.issubset(ItemMark):
        raise ListError("invalid item mark")
    if item.work_group:
        validate_one_line(item.work_group, "work group")
    _ = _start_delay(item.start_delay_hours)
    if item.state is ItemState.ANSWERED and not is_question_type(item):
        raise ListError("Only a question can be Answered.")
    _ = read_requester(item.requested_by)
    if item.item_type is not NoItemType.ABSENT:
        _ = read_item_type(item.item_type)
    for moment in (item.opened, item.updated, item.unread_since, item.closed):
        validate_time(moment)
    if not isinstance(item.parked_until, ParkUntilDelivered):
        validate_time(item.parked_until)
    if isinstance(item.eta, EtaDescription) and item.eta.text in LegacyEtaWord:
        raise ListError("Use No ETA yet for the ETA.")
    _ = read_eta(eta_text(item.eta), eta_value_kind(item.eta))
    _ = next_check_value(next_check_text(item.next_check))
    if (item.state == ItemState.CLOSED) != isinstance(item.closed, datetime):
        raise ListError("only a Closed item must have a closed time")
    validate_schedule(item.schedule)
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
    validate_review_keys(item.reviews)
    _validate_asks(item.asks)
    seen_questions: set[str] = set()
    for index, q in enumerate(item.agent_questions, 1):
        validate_agent_question(q)
        if q.question_id != f"W{index}" or q.request in seen_questions:
            raise ListError("Invalid question number or duplicate request.")
        seen_questions.add(q.request)
    if item.later_reports and item.report is NoListReport.ABSENT:
        raise ListError("later reports require a first report")
    for report in item_reports(item):
        validate_one_line(report.evidence_key, "report evidence key")
        if report.original_evidence_key:
            validate_one_line(report.original_evidence_key, "original report evidence key")
        if not report.words.strip():
            raise ListError("a List report needs the original words")
        start = report.validation_log
        if isinstance(start, ValidationLogStart) and (
                report.kind is not ReportKind.VALIDATION or report.submission_scope
                or type(start.first_result_index) is not int or start.first_result_index < 0):
            raise ListError("invalid validation log position")
    for proof in item.proofs:
        _ = _identifier(proof.id, "proof ID")
        _ = _identifier(proof.source, "proof source")
        _ = field_text(proof.link, "proof link")
        if not field_text(proof.words, "proof words").strip():
            raise ListError("missing proof words")
        _validate_required_time(proof.time)
    _ = field_text(item.description, "description")
    seen_runs: set[str] = set()
    seen_logs: set[int] = set()
    for delivery in item.run_deliveries:
        _validate_scheduled_run(delivery.run)
        validate_one_line(delivery.title, "scheduled run title")
        confirmation = delivery.confirmation
        if isinstance(confirmation, AwaitingConfirmation):
            validate_time(confirmation.deadline)
        if isinstance(confirmation, AwaitingArrival):
            validate_time(confirmation.report_at)
        timeouts = (TIMEOUT_NOTICES, _OLDER_TIMEOUT_NOTICES) if confirmation is RunResult.NOT_CONFIRMED else ((),)
        kinds = {notice.kind for notice in delivery.notices}
        # An older run of one person has both start notices.
        starts = (START_NOTICES, run_start_notices(delivery.owner, delivery.producer))
        if (len(delivery.notices) != len(kinds)
                or kinds - {RunNotice.PRODUCER_HELD} not in [{*start, *timeout} for start in starts for timeout in timeouts]
                or not re.fullmatch("[a-f0-9]{32}", delivery.key)
                or delivery.key in seen_runs or delivery.log_index in seen_logs
                or not 0 <= delivery.log_index < len(item.log)
                or item.log[delivery.log_index].what != delivery.log_text()):
            raise ListError("invalid scheduled run delivery or log reference")
        owner = next(notice for notice in delivery.notices if notice.kind is RunNotice.OWNER_START)
        if (confirmation is AwaitingInstruction.OWNER and not owner.needs_check()
                or isinstance(confirmation, AwaitingConfirmation) and owner.needs_check()
                or isinstance(confirmation, AwaitingArrival) != (owner.state is NoticeState.HELD)
                or confirmation is AwaitingInstruction.OWNER and RunNotice.PRODUCER_HELD in kinds):
            raise ListError("invalid owner instruction state for confirmation")
        seen_runs.add(delivery.key)
        seen_logs.add(delivery.log_index)
    for change in item.log:
        event = change.what
        if isinstance(event, StepStarted):
            _ = _identifier(event.event_id, "event ID")
            _ = _working_count(event.working_count)
            _ = _identifier(event.tool, "tool")
            _ = _identifier(event.worker, "worker")
            if event.step not in WorkStep:
                raise ListError("invalid work step")
            _validate_required_time(event.started)
        elif isinstance(event, QueueDone):
            _ = _identifier(event.row, "queue row")
        elif isinstance(event, PlanApproved):
            _ = _identifier(event.revision, "plan revision")
            _ = _approval_button(event.button)
        elif isinstance(event, NotBeforePassed):
            _validate_required_time(event.not_before)
        elif isinstance(event, FieldChange):
            values = event.fields
            if "part_of" in values and values["part_of"] is not NoPlan.ABSENT:
                _ = _part_of(values["part_of"], item.number)
            if "working_count" in values:
                _ = _working_count(values["working_count"])
            if "design" in values and values["design"] is not NoDesign.ABSENT:
                _validate_design(values["design"])
            if "not_before" in values:
                _validate_required_time(values["not_before"])
        if isinstance(change, ImageAnswerChange):
            if not change.what.strip() or change.source != IMAGE_ANSWER_SOURCE:
                raise ListError("invalid image answer log")
        elif isinstance(change.what, str):
            validate_log_line(change.what, "log text")
        if isinstance(change.what, PageFeedback):
            _validate_page_source(change.source, origin=change.what.origin, action=change.what.action)
        elif isinstance(change.what, PageActivity):
            _validate_page_source(change.source)
        validate_log_source(change.source)
        validate_time(change.time)


def read_dependencies(value: object) -> tuple[ItemDependency, ...]:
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


def read_related_items(value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ListError("related_to must be a list")
    entries = cast(list[object], value)
    if any(type(number) is not int for number in entries):
        raise ListError("related_to must contain item numbers")
    return tuple(cast(list[int], entries))


def read_review_keys(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ListError("reviews must be a list of keys")
    entries = cast(list[object], value)
    if any(not isinstance(entry, str) for entry in entries):
        raise ListError("reviews must be a list of keys")
    return tuple(cast(list[str], entries))


def work_type(item: ListItem) -> bool:
    """Check if a producer gave the item a work type; then question rules do not apply."""
    return isinstance(item.item_type, ItemType) and item.item_type is not ItemType.QUESTION


def recorded_item_type(item: ListItem) -> ItemType | NoItemType:
    """Read the type from the saved choice, report or native question."""
    if isinstance(item.item_type, ItemType):
        return item.item_type
    if isinstance(report := ask_report(item), ListReport):
        return TYPE_BY_REPORT[report.kind]
    if item.question_kind is not NoQuestionItem.ORDINARY:
        return ItemType.QUESTION
    return NoItemType.ABSENT


def item_type(item: ListItem | ListSummary) -> ItemType | NoItemType:
    """Recognize a legacy Bug title when the record supplies no type."""
    if isinstance(item, ListSummary):
        return item.kind
    kind = recorded_item_type(item)
    if (kind is NoItemType.ABSENT and item.keyless_question_kind is NoQuestionItem.ORDINARY
            and title_type(item.title) is ItemType.BUG):
        return ItemType.BUG
    return kind


def is_question_type(item: ListItem | ListSummary) -> bool:
    if isinstance(item, ListSummary):
        return item.is_question
    return (item_type(item) is ItemType.QUESTION
            or not work_type(item) and item.keyless_question_kind is not NoQuestionItem.ORDINARY)


def title_type(title: str) -> ItemType | NoItemType:
    """Read a type from a title that starts with one, as in "Bug: the page is slow"."""
    word, colon, _ = title.partition(":")
    if not colon:
        return NoItemType.ABSENT
    return next((kind for kind in OFFERED_TYPES if kind.value.casefold() == word.strip().casefold()), NoItemType.ABSENT)


def read_item_type(text: str) -> ItemType:
    if text not in ItemType:
        raise ListError(f"item_type must be one of {', '.join(kind.value for kind in OFFERED_TYPES)}")
    return ItemType(text)


def _validate_tags(tags: tuple[Tag, ...]) -> None:
    if len(tags) != len(set(tags)):
        raise ListError("an item cannot have duplicate tags")


def read_tags(value: object) -> tuple[Tag, ...]:
    if not isinstance(value, list):
        raise ListError("tags must be a list")
    # An older record can hold '#x' and 'x'. They are now one tag, so keep the first.
    tags = tuple(dict.fromkeys(Tag(field_text(entry, "tag")) for entry in cast(list[object], value)))
    _validate_tags(tags)
    return tags


def item_reports(item: ListItem) -> tuple[ListReport, ...]:
    return (item.report, *item.later_reports) if isinstance(item.report, ListReport) else ()


def _published_change(item: ListItem, report: ListReport) -> bool:
    return report.kind is ReportKind.CHANGE and report.evidence_key in item.record_details


def held_change_keys(item: ListItem) -> tuple[str, ...]:
    """Give the key of each published change that this item holds."""
    return tuple(report.evidence_key for report in item_reports(item) if _published_change(item, report))


def ask_reports(item: ListItem) -> tuple[ListReport, ...]:
    """Give each report that is not a published change."""
    return tuple(report for report in item_reports(item) if not _published_change(item, report))


def ask_report(item: ListItem) -> ListReport | NoListReport:
    """Give the report that this item answers. A published change is not that report."""
    return next(iter(ask_reports(item)), NoListReport.ABSENT)


def report_with_key(item: ListItem, key: str, scope: str = "") -> ListReport | NoListReport:
    match: ListReport | NoListReport = NoListReport.ABSENT
    for report in item_reports(item):
        if report.evidence_key == key:
            return report
        if match is NoListReport.ABSENT and scope and report.submission_scope == scope:
            match = report
    return match


def with_report(item: ListItem, report: ListReport) -> ListItem:
    first = item.report
    if isinstance(first, ListReport) and first.kind is report.kind and first.evidence_key == report.evidence_key:
        return replace(item, report=report)
    later = item.later_reports
    for index, saved in enumerate(later):
        if saved.kind is report.kind and saved.evidence_key == report.evidence_key:
            return replace(item, later_reports=(*later[:index], report, *later[index + 1:]))
    if isinstance(first, NoListReport):
        return replace(item, report=report)
    return replace(item, later_reports=(*item.later_reports, report))


def map_reports(item: ListItem, change: Callable[[ListReport], ListReport]) -> ListItem:
    first = change(item.report) if isinstance(item.report, ListReport) else item.report
    return replace(item, report=first, later_reports=tuple(map(change, item.later_reports)))


def with_proof(item: ListItem, proof: ListProof) -> ListItem:
    if any(saved.id == proof.id for saved in item.proofs):
        return item
    return replace(item, proofs=(*item.proofs, proof))


def change_verdicts(item: ListItem, key: str) -> tuple[ChangeVerdict, ...]:
    return tuple(entry.what for entry in item.log
                 if isinstance(entry.what, ChangeVerdict) and entry.what.evidence_key == key)


def shown_step(item: ListItem | ListSummary) -> WorkStep | NoStep:
    if isinstance(item, ListSummary):
        return item.step
    if item.state is not ItemState.WORKING:
        return NoStep.ABSENT
    seen: set[str] = set()
    latest: StepStarted | NoStep = NoStep.ABSENT
    for change in item.log:
        event = change.what
        if not isinstance(event, StepStarted) or event.event_id in seen:
            continue
        seen.add(event.event_id)
        if event.working_count == item.working_count and (isinstance(latest, NoStep) or event.started >= latest.started):
            latest = event
    return latest.step if isinstance(latest, StepStarted) else NoStep.ABSENT


def _part_of(value: object, number: int) -> int:
    if type(value) is not int or value < 1 or value == number:
        raise ListError("part_of must name another positive item number")
    return value


def _working_count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ListError("working_count must be a nonnegative integer")
    return value


def _identifier(value: object, name: str) -> str:
    text = field_text(value, name)
    validate_one_line(text, name)
    return text


def _approval_button(value: str) -> Literal["Work on now", "Add to queue"]:
    if value not in ("Work on now", "Add to queue"):
        raise ListError("invalid plan button")
    return value


def _validate_required_time(value: object) -> None:
    if not isinstance(value, datetime):
        raise ListError("a required time is missing")
    validate_time(value)


def _validate_design(design: object) -> None:
    if not isinstance(design, Design):
        raise ListError("invalid design")
    if isinstance(design, DesignStarted):
        _ = _identifier(design.run, "design run")
        _validate_required_time(design.started)


def _read_design(raw: object) -> Design:
    fields = json_fields(raw)
    match fields:
        case {"value": "needed", **extra}:
            return DesignNeeded(extra_keys=tuple(extra.items()))
        case {"value": "ready", **extra}:
            return DesignReady(extra_keys=tuple(extra.items()))
        case {"value": "skipped", **extra}:
            return DesignSkipped(extra_keys=tuple(extra.items()))
        case {"value": "started", "run": run, "started": str(started), **extra}:
            return DesignStarted(_identifier(run, "design run"), required_time(started), extra_keys=tuple(extra.items()))
        case _:
            raise ListError("invalid design")


def with_extra_keys(fields: dict[str, object], extra: tuple[tuple[str, object], ...]) -> dict[str, object]:
    for key, value in extra:
        if key in fields:
            raise ListError(f"duplicate List key: {key}")
        fields[key] = value
    return fields


def design_fields(design: Design) -> dict[str, object]:
    if isinstance(design, DesignStarted):
        return with_extra_keys({"value": "started", "run": design.run,
                                "started": design.started.isoformat()}, design.extra_keys)
    name = {DesignReady: "ready", DesignSkipped: "skipped", DesignNeeded: "needed"}[type(design)]
    return with_extra_keys({"value": name}, design.extra_keys)


def encode_log_fields(fields: LogFields) -> dict[str, object]:
    values: dict[str, object] = dict(fields)
    if "part_of" in fields and fields["part_of"] is NoPlan.ABSENT:
        values["part_of"] = None
    if "working_count" in fields and fields["working_count"] == 0:
        values["working_count"] = None
    if "design" in fields:
        design = fields["design"]
        values["design"] = None if isinstance(design, NoDesign) else design_fields(design)
    if "not_before" in fields:
        values["not_before"] = fields["not_before"].isoformat()
    if "schedule" in fields:
        values["schedule"] = schedule_fields(fields["schedule"])
    if "producer" in fields:
        values["producer"] = staff_id(fields["producer"], "producer")
    if "eta" in fields:
        eta = fields["eta"]
        values["eta"] = {"value": eta_text(eta), "kind": eta_value_kind(eta)}
    if "next_check" in fields:
        values["next_check"] = next_check_text(fields["next_check"])
    if "parked_until" in fields:
        values["parked_until"] = question_path.write_later(later_value(fields["parked_until"]))
    if "blocked_by" in fields:
        values["blocked_by"] = [(dependency.number, dependency.condition) for dependency in fields["blocked_by"]]
    if "marks" in fields:
        values["marks"] = ordered_marks(fields["marks"])
    return values


def json_fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ListError("a log object must contain named fields")
    return cast(dict[str, object], value)


def _read_log_fields(raw: object, number: int, read_schedule: Callable[[object], Schedule]) -> LogFields:
    values: dict[str, object] = {}
    for field, value in json_fields(raw).items():
        if field not in LogFields.__annotations__:
            values[field] = value
        elif field == "part_of":
            values[field] = NoPlan.ABSENT if value is None else _part_of(value, number)
        elif field == "working_count":
            values[field] = 0 if value is None else _working_count(value)
        elif field == "design":
            values[field] = NoDesign.ABSENT if value is None else _read_design(value)
        elif field == "not_before":
            values[field] = required_time(field_text(value, field))
        elif field == "schedule":
            values[field] = read_schedule(value)
        elif field == "eta":
            eta = json_fields(value)
            text, kind = eta.get("value"), eta.get("kind")
            if not isinstance(text, str) or not isinstance(kind, str):
                raise ListError("invalid log ETA")
            if text in LegacyEtaWord and kind == "time or status":
                values[field] = LegacyEtaWord(text)
            elif text in LegacyEtaWord and kind == "text":
                values[field] = EtaDescription(text)
            else:
                values[field] = read_eta(text, kind)
        elif field == "blocked_by":
            dependencies = read_dependencies(value)
            _validate_dependencies(dependencies, number)
            values[field] = dependencies
        elif field == "related_to":
            related = read_related_items(value)
            _validate_related(related, number)
            values[field] = related
        elif field == "start_delay_hours":
            values[field] = _start_delay(value)
        elif field == "marks":
            values[field] = read_marks(value)
        else:
            text = field_text(value, field)
            match field:
                case "owner":
                    identity = staff_id(text, field)
                    values[field] = UnassignedOwner(text) if text in UnassignedOwner else identity
                case "producer":
                    values[field] = staff_id(text, field)
                case "state":
                    values[field] = read_stored_state(text)
                case "item_type":
                    values[field] = read_item_type(text)
                case "requested_by":
                    values[field] = _saved_requester(text)
                case "next_check":
                    values[field] = next_check_value(text)
                case "parked_until":
                    values[field] = parking_value(text)
                case _:
                    if field == "title" or field in ("needs_me_sentence", "work_group") and text:
                        validate_one_line(text, field)
                    elif field == "unit":
                        _validate_unit(text)
                    elif field == "closing_words":
                        validate_closing_words(text)
                    elif field == "closer_name":
                        validate_one_line(text, field)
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
            return encode_log_fields({"eta": LegacyEtaWord(text)})["eta"]
        if text.startswith(("EtaRange(", "EtaDescription(")):
            eta = _legacy_repr(ast.parse(text, mode="eval").body)
            if isinstance(eta, (EtaRange, EtaDescription)):
                return encode_log_fields({"eta": eta})["eta"]
            raise ListError("invalid ETA in old List log")
        candidate = text.replace(" ", "T", 1)
        eta = eta_value(candidate if ISO_TIME.fullmatch(candidate) else text)
        return encode_log_fields({"eta": eta})["eta"]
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
    if source == CHANGE_VERDICT_SOURCE:
        if note.startswith(CHANGE_VERDICT_NOTE):
            key, separator, words = note.removeprefix(CHANGE_VERDICT_NOTE).partition(": ")
            if separator:
                return ChangeVerdict(key, words)
        elif note.startswith(CHANGE_VERDICT_MULTILINE_NOTE):
            key, separator, encoded = note.removeprefix(CHANGE_VERDICT_MULTILINE_NOTE).partition(": ")
            if separator:
                with suppress(ValueError):
                    words = cast(object, json.loads(encoded))
                    if isinstance(words, str):
                        return ChangeVerdict(key, words)
    action, _, fields = note.partition(" ")
    try:
        feedback = _LEGACY_FEEDBACK.match(note)
        if is_page_source(source) and (feedback or note.startswith(_LEGACY_RECEIPT)):
            receipt = feedback is None
            prefix = _LEGACY_RECEIPT if feedback is None else feedback.group()
            activity = json_fields(cast(object, json.loads(note.removeprefix(prefix))))
            if not receipt:
                _ = activity.setdefault("action", "tell")
            return _read_page_activity(activity, source, receipt=receipt)
        if note.startswith("Parked until "):
            date = note.removeprefix("Parked until ")
            until = NoTimestamp.UNSET if date == "not parked" else required_time(date)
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
            if field not in DISPLAY_LOG_FIELDS:
                return note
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


def read_question_id(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"Q[1-9][0-9]*", value) is None:
        raise ListError("invalid List question ID")
    return value


def _read_field_change(action: Literal["Added", "Updated", "Parked", "Closed"], raw: object, number: int,
                       read_schedule: Callable[[object], Schedule]) -> FieldChange:
    fields = _read_log_fields(raw, number, read_schedule)
    keys = fields.keys() & LogFields.__annotations__.keys()
    if action in ("Parked", "Closed"):
        keys -= {"marks", "needs_me_sentence"}
    item_fields = ItemFieldChanges.__annotations__.keys() | {"state", "eta", "part_of", "design", "working_count", "not_before"}
    match action:
        case "Added":
            valid = {"title", "owner", "producer", "state", "eta", "next_step", "latest_status"} <= fields.keys()
            valid = valid and keys <= item_fields
        case "Updated":
            allowed = item_fields | ({"parked_until"} if "schedule" in fields else set[str]())
            valid = bool(fields) and keys <= allowed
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
    text = note.removeprefix(TAG_CHANGE_NOTE)
    if text == EMPTY_TAG_LIST_TEXT:
        return TagsChanged(())
    try:
        tags = read_tags(text.split(", "))
    except ListError:
        return note
    bare = ", ".join(part.removeprefix("#") for part in text.split(", "))
    return TagsChanged(tags) if bare == ", ".join(tag.text for tag in tags) else note


# A known action must pass its existing checks after we separate extra keys.
# Keep an unrecognized action or shape intact when its time and source are valid.
_ACTION_KEYS = {
    "Agent asked": {"question"}, "Agent answered": {"question"}, "Agent withdrew": {"question"},
    "Added": {"fields"}, "Updated": {"fields", "owner_update"}, "Parked": {"fields", "request"},
    "Closed": {"fields"}, "Answered": {"question_id"}, "Does not work": {"evidence_key", "words"},
    "Returned answer": {"source_key", "exchange_id", "words"}, "Question closed with item": {"question"},
    "Marked read": {"first_unseen", "through"}, "Reopened": set[str](),
    "Unparked": {"delivered_change", "delivered_item"}, "Linked reviews": {"keys"}, "Unlinked reviews": {"keys"},
    "Removed Evidence copy": {"copy"}, "Ask opened": {"ask"}, "Ask withdrawn": {"ask", "reason"},
    "Choice answered": {"ask"}, "Answer not delivered": {"ask", "recipient"},
    "Go given": {"ask"}, "Go state changed": {"ask"}, "Go returned": {"ask", "reason"}, "Go not delivered": {"ask", "recipient"},
    "Step started": {"event_id", "working_count", "tool", "worker", "step", "started"},
    "Not before passed": {"not_before"}, "Queue done": {"row"}, "Plan approved": {"revision", "button"},
}


def read_log_line(line: str, number: int, read_schedule: Callable[[object], Schedule]) -> ItemChange:
    if line.startswith("- {"):
        fields = json_fields(cast(object, json.loads(line[2:])))
        time, source = fields.pop("time"), fields.pop("source")
        if not isinstance(time, str) or not isinstance(source, str):
            raise ListError("invalid log time or source")
        moment = required_time(time)
        if "action" in fields:
            name = fields["action"]
            if not isinstance(name, str) or name not in _ACTION_KEYS:
                return ItemChange(moment, UnknownLogEntry({"time": time, "source": source, **fields}), source)
            allowed = _ACTION_KEYS[name]
        else:
            allowed = {"note", "image_answer"} if "note" in fields else {"feedback", "receipt"}
            if allowed.isdisjoint(fields):
                return ItemChange(moment, UnknownLogEntry({"time": time, "source": source, **fields}), source)
        extra = tuple((k, v) for k, v in fields.items() if k not in allowed and k not in ("action", "seen_update"))
        for key, _ in extra:
            del fields[key]
        has_seen_update = "seen_update" in fields
        seen_update = fields.pop("seen_update", "")
        content: LogContent
        match fields:
            case {"action": "Step started", "event_id": event_id, "working_count": count, "tool": tool,
                  "worker": worker, "step": str(step), "started": str(started)}:
                content = StepStarted(_identifier(event_id, "event ID"), _working_count(count),
                                      _identifier(tool, "tool"), _identifier(worker, "worker"),
                                      WorkStep(step), required_time(started))
            case {"action": "Not before passed", "not_before": str(wake)}:
                content = NotBeforePassed(required_time(wake))
            case {"action": "Queue done", "row": row}:
                content = QueueDone(_identifier(row, "queue row"))
            case {"action": "Plan approved", "revision": revision, "button": str(button)}:
                content = PlanApproved(_identifier(revision, "plan revision"), _approval_button(button))
            case {"note": str(note)} if len(fields) == 1 and note.startswith(TAG_CHANGE_NOTE):
                content = _read_tag_note(note)
            case {"note": str(note)} if len(fields) == 1:
                content = _read_legacy_note(note, source, number, read_schedule)
            case {"note": str(note), "image_answer": {"key": str(key), "producer": str(producer)}} if len(fields) == 2 and not has_seen_update:
                return ImageAnswerChange(required_time(time), note, source, request_id(key),
                                          staff_id(producer, "image answer producer"), extra_keys=extra)
            case {"action": "Parked", "fields": values, "request": request} if len(fields) == 3:
                parking = _read_field_change("Parked", values, number, read_schedule)
                content = PageParkingChange("Parked", parking.fields, request_id(request))
            case {"action": "Updated", "fields": values, "owner_update": True} if len(fields) == 3:
                update = _read_field_change("Updated", values, number, read_schedule)
                content = OwnerUpdateChange("Updated", update.fields)
            case {"action": action, "fields": values} if len(fields) == 2 and action in ("Added", "Updated", "Parked", "Closed"):
                content = _read_field_change(action, values, number, read_schedule)
            case {"action": "Answered", "question_id": question_id} if len(fields) == 2:
                content = QuestionAnswered(read_question_id(question_id))
            case {"action": "Does not work", "evidence_key": str(key), "words": str(words)} if len(fields) == 3:
                content = ChangeVerdict(key, words)
            case {"action": "Returned answer", "source_key": str(key), "exchange_id": str(exchange_id),
                  "words": str(words)} if len(fields) == 4:
                validate_log_line(key, "exchange source key")
                validate_log_line(exchange_id, "exchange ID")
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
                content = MarkedReadKeepingUpdates(first_unseen=first, through=required_time(through))
            case {"action": "Marked read", "through": str(through)} if len(fields) == 2:
                content = MarkedRead(required_time(through))
            case {"action": "Reopened"} if len(fields) == 1:
                content = Reopened()
            case {"action": "Unparked", "delivered_change": str(key)} if len(fields) == 2:
                validate_one_line(key, "review key")
                content = UnparkedForDelivery(LinkedChangeDelivered(key))
            case {"action": "Unparked", "delivered_item": True} if len(fields) == 2:
                content = UnparkedForDelivery(ItemDelivered.RECORDED)
            case {"action": "Unparked"} if len(fields) == 1:
                content = Unparked()
            case {"action": action, "keys": values} if len(fields) == 2 and action in ("Linked reviews", "Unlinked reviews"):
                keys = read_review_keys(values)
                validate_review_keys(keys)
                if not keys:
                    raise ListError("a review link event must name a review key")
                content = ReviewLinksChanged(action, keys)
            case {"action": "Removed Evidence copy", "copy": copy} if len(fields) == 2 and copy in ("checkins.json", "the List row"):
                content = EvidenceCopyRemoved(copy)
            case {"action": "Agent asked" | "Agent answered" | "Agent withdrew", "question": value}:
                agent = _read_agent_question(value)
                if fields["action"] == "Agent asked" and isinstance(agent.status, AgentQuestionOpen):
                    content = AgentQuestionAsked(agent)
                elif fields["action"] == "Agent answered" and isinstance(agent.status, AgentQuestionAnswer):
                    content = AgentQuestionAnswered(agent)
                elif fields["action"] == "Agent withdrew" and isinstance(agent.status, AgentQuestionWithdrawal):
                    content = AgentQuestionWithdrawn(agent)
                else:
                    raise ListError("Invalid question event.")
            case {"action": "Ask opened", "ask": value} if len(fields) == 2:
                ask = _read_ask(value)
                if not ask.is_open:
                    raise ListError("an opened ask has no close time")
                content = AskOpened(ask)
            case {"action": "Ask withdrawn", "ask": value, "reason": str(reason)} if len(fields) == 3:
                ask = _read_ask(value)
                if not ask.withdrawn:
                    raise ListError("an ask withdrawal needs a withdrawn ask")
                validate_one_line(reason, "withdrawal reason")
                content = AskWithdrawn(ask, reason)
            case {"action": "Go given" | "Choice answered", "ask": value} if len(fields) == 2:
                ask = _read_ask(value)
                if not ask.go_id or (fields["action"] == "Choice answered") != (ask.kind is AskKind.CHOICE):
                    raise ListError("a Go needs a closed ask with a go id")
                content = GoGiven(ask)
            case {"action": "Go state changed", "ask": value} if len(fields) == 2:
                ask = _read_ask(value)
                if ask.kind is not AskKind.GO or ask.state in (GoState.GIVEN, GoState.WITHDRAWN):
                    raise ListError("invalid Go state change")
                content = GoStateChanged(ask)
            case {"action": "Go returned", "ask": value, "reason": str(reason)} if len(fields) == 3:
                ask = _read_ask(value)
                if ask.kind is not AskKind.GO or ask.state is not GoState.GIVEN:
                    raise ListError("a returned Go needs a given Go request")
                validate_one_line(reason, "Go result")
                content = GoReturned(ask, reason)
            case {"action": "Go not delivered" | "Answer not delivered", "ask": value, "recipient": str(recipient)} if len(fields) == 3:
                ask = _read_ask(value)
                _ = staff_id(recipient, "Go recipient")
                if not ask.go_id or (fields["action"] == "Answer not delivered") != (ask.kind is AskKind.CHOICE):
                    raise ListError("an undelivered Go needs a closed ask with a go id")
                content = GoNotDelivered(ask, staff.StaffId(recipient))
            case {"feedback": feedback} if len(fields) == 1:
                content = _read_page_activity(json_fields(feedback), source, receipt=False)
            case {"receipt": receipt} if len(fields) == 1:
                content = _read_page_activity(json_fields(receipt), source, receipt=True)
            case _:
                raise ListError("invalid List log entry")
        prefix = ""
        if extra and isinstance(content, PageActivity) and isinstance(original := fields.get("note"), str):
            feedback = _LEGACY_FEEDBACK.match(original)
            prefix = feedback.group() if feedback else _LEGACY_RECEIPT
        verdict_action = bool(extra) and fields.get("action") == "Does not work"
        if has_seen_update:
            if not isinstance(seen_update, str) or not re.fullmatch(r"(?:[a-f0-9]{64})?", seen_update):
                raise ListError("invalid Question update before an ask or park")
            return QuestionAskOrParkChange(moment, content, source,
                                            UnreadUpdate(seen_update) if seen_update else NoUnreadUpdate.ABSENT, extra_keys=extra,
                                            verdict_action=verdict_action, activity_prefix=prefix)
        return ItemChange(moment, content, source, extra_keys=extra,
                          verdict_action=verdict_action, activity_prefix=prefix)
    if not line.startswith("- "):
        raise ListError("invalid log line")
    dated, source = line[2:].rsplit(" — ", 1)
    date, clock, note = dated.split(" ", 2)
    return ItemChange(required_time(date + "T" + clock), _read_legacy_note(note, source, number, read_schedule), source)


@dataclass(frozen=True)
class _DecodedItem:
    """An item with the saved text and the user zone that it was decoded in."""
    text: str
    zone: ZoneInfo
    item: ListItem
    size: int


_decoded_items: OrderedDict[Path, _DecodedItem] = OrderedDict()
_decoded_items_bytes = 0
_list_cache_lock = threading.Lock()


def _detail_cache_limit() -> int:
    return conf.read_or_repository("the_list").value("detail_cache_bytes", conf.positive_whole)


def _unseen_size(value: object, seen: set[int]) -> int:
    if isinstance(value, Enum) or id(value) in seen:
        return 0
    seen.add(id(value))
    total = sys.getsizeof(value)
    if isinstance(value, (tuple, list, frozenset, set)):
        return total + sum(_unseen_size(child, seen) for child in cast(Iterable[object], value))
    if isinstance(value, dict):
        return total + sum(_unseen_size(key, seen) + _unseen_size(child, seen)
                           for key, child in cast(dict[object, object], value).items())
    if is_dataclass(value) and not isinstance(value, type):
        attributes = cast(dict[str, object] | None, getattr(value, "__dict__", None))
        if attributes is not None:
            return total + _unseen_size(attributes, seen)
        return total + sum(_unseen_size(cast(object, getattr(value, descriptor.name)), seen)
                           for descriptor in data_fields(value))
    return total


def _decoded_size(text: str, item: ListItem) -> int:
    """Count the item data and the original text once per entry."""
    seen: set[int] = set()
    return _unseen_size(text, seen) + _unseen_size(item, seen)


def _forget_decoded_item(path: Path) -> None:
    global _decoded_items_bytes
    if (old := _decoded_items.pop(path, None)) is not None:
        _decoded_items_bytes -= old.size


def _trim_decoded_items(limit: int) -> None:
    while _decoded_items_bytes > limit:
        _forget_decoded_item(next(iter(_decoded_items)))


def _keep_decoded_item(path: Path, item: _DecodedItem, limit: int) -> None:
    global _decoded_items_bytes
    with _list_cache_lock:
        _forget_decoded_item(path)
        if item.size <= limit:
            _decoded_items[path] = item
            _decoded_items_bytes += item.size
        _trim_decoded_items(limit)


@dataclass(frozen=True)
class _HeldItem:
    """An item with the file state and the user zone that it was read in."""
    stamp: tuple[int, ...]
    zone: ZoneInfo
    item: ListItem


_held_items: ContextVar[dict[str, _HeldItem] | None] = ContextVar("held List items", default=None)


@contextmanager
def held_list_items() -> Generator[None]:
    """Read each List item once in this context, and again only when its file changed.

    Each read still looks at the file, so a change by another process is always seen. The detail cache keeps a
    part of the List only; a push that adds many entries reads the whole List several times for each entry.
    """
    if _held_items.get() is not None:
        yield
        return
    token = _held_items.set({})
    try:
        yield
    finally:
        _held_items.reset(token)


_kept_items: dict[str, _HeldItem] = {}
_kept_items_lock = threading.Lock()
_kept_items_complete = False


def full_list_kept() -> bool:
    """Say if this process keeps the items of a complete read. The first read fills the items one by one."""
    return _kept_items_complete and bool(_kept_items)


def read_kept_items(read: Callable[[], dict[str, ScannedListRow]]) -> dict[str, ScannedListRow]:
    """Read the full List. Keep its items in this process for the next full read.

    A page build and each press read the full List, and the detail cache keeps only a part of it. Threads that
    read at the same time wait for one read of the files. Each read still looks at each file, and a read of one
    item uses the kept item too.
    """
    global _kept_items_complete
    if _held_items.get() is not None:
        return read()
    with _kept_items_lock:
        token = _held_items.set(_kept_items)
        try:
            rows = read()
        finally:
            _held_items.reset(token)
        if len(_kept_items) > len(rows):
            present = {id(row.item) for row in rows.values()}
            for path in [path for path, held in _kept_items.items() if id(held.item) not in present]:
                del _kept_items[path]
        _kept_items_complete = True
        return rows


def _held_item(held: Mapping[str, _HeldItem], path: str, zone: ZoneInfo | None) -> ListItem | None:
    """The held item, or None when the scan did not read it or its file or the user zone changed."""
    if (saved := held.get(path)) is not None and saved.zone == zone and saved.stamp == _file_stamp(path):
        return saved.item
    return None


def _file_stamp(path: str) -> tuple[int, ...] | None:
    """The state of a file, or None when it cannot be read; the item read then gives the error."""
    try:
        state = os.stat(path)
    except OSError:
        return None
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns


def forget_deleted_items(seen: set[Path]) -> None:
    with _list_cache_lock:
        for path in _decoded_items.keys() - seen:
            if not path.is_file():
                _forget_decoded_item(path)


class AllowanceRead:
    """Note when a legacy repeat takes its run allowance from the settings."""

    def __init__(self) -> None:
        self.read: bool = False

    def __call__(self) -> int:
        self.read = True
        return series_run_limit()


def kept_zone() -> ZoneInfo | None:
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
    return load_from_store(item_store(keeper), identity, kept_zone(), sources=sources)


def load_from_store(store: record_store.NumberedRecords, identity: str, zone: ZoneInfo | None, *,
                    sources: list[Path] | None = None, retain: bool = True) -> ListItem:
    """Decode a saved item again only when its text or the user zone changed."""
    path = store.path(identity)
    held = _held_items.get()
    if (saved := _held_item(_kept_items if held is None else held, str(path), zone)) is not None:
        if sources is not None:
            sources.append(path)
        return saved
    # The state comes before the text: a write between them leaves an old state, so the next read reads the file.
    stamp = _file_stamp(str(path)) if held is not None else None
    try:
        text = store.text(identity, sources=sources, path=path)
    except ListError:
        if not path.is_file():
            with _list_cache_lock:
                _forget_decoded_item(path)
        raise
    if held is not None:
        fields, body = store.parse_text(identity, text)
        allowance = AllowanceRead()
        item = read_item(store, identity, fields, body, allowance=allowance)
        if stamp is not None and zone is not None and not allowance.read:
            held[str(path)] = _HeldItem(stamp, zone, item)
        return item
    limit = _detail_cache_limit() if retain or path in _decoded_items else None
    with _list_cache_lock:
        kept = _decoded_items.get(path)
        if zone is not None and kept is not None and kept.text == text and kept.zone == zone:
            if retain:
                _decoded_items.move_to_end(path)
            if limit is not None:
                _trim_decoded_items(limit)
            return kept.item
        _forget_decoded_item(path)
        if limit is not None:
            _trim_decoded_items(limit)
    fields, body = store.parse_text(identity, text)
    allowance = AllowanceRead()
    item = read_item(store, identity, fields, body, allowance=allowance)
    # Settings can change a legacy allowance with no change to the saved text.
    if retain and limit is not None and zone is not None and not allowance.read:
        size = _decoded_size(text, item) + sys.getsizeof(path)
        _keep_decoded_item(path, _DecodedItem(text, zone, item, size), limit)
    return item


def read_report(value: str, review_key: str = "") -> ListReport | NoListReport:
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
        validate_one_line(review_key, "report evidence key")
        validate_one_line(report.evidence_key, "original report evidence key")
        return replace(report, evidence_key=review_key, original_evidence_key=report.evidence_key)
    validate_one_line(report.evidence_key, "report evidence key")
    return report


def read_native_question(fields: dict[str, str], exchanges: tuple[list_exchange.FiledExchange, ...]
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


NEXT_STEP_SECTION = "## Next step\n\n"


_ITEM_SECTIONS = (("next_step", "Latest status"), ("latest_status", "Evidence"),
                  ("evidence", "Done when"), ("done_when", "Log"))


KNOWN_HEADERS = frozenset("""
    id number title owner producer unit state next_check eta eta_kind unread_since parked_until blocked_by
    related_to reviews tags marks requested_by opened updated closed closing_words closed_by eta_move_request
    schedule description new_item_draft_id scheduled_check run_deliveries run_delivery questions question_history
    record_details question_registration conversation filed_exchanges question_kind question_source_key legacy_read_replies
    asks agent_questions item_type work_group start_delay_hours needs_me_sentence report report_review_key next_step_length
    latest_status_length evidence_length done_when_length part_of design working_count not_before later_reports later_report_review_keys
    proofs sections
""".split())


def _array(text: str, name: str) -> list[object]:
    raw = cast(object, json.loads(text))
    if not isinstance(raw, list):
        raise ListError(f"{name} must be a list")
    return cast(list[object], raw)


def read_later_reports(fields: dict[str, str]) -> tuple[ListReport, ...]:
    if "later_reports" not in fields and "later_report_review_keys" not in fields:
        return ()
    rows = _array(fields.get("later_reports", "[]"), "later_reports")
    if rows and not fields.get("report"):
        raise ListError("later reports require a first report")
    keys = (_array(fields["later_report_review_keys"], "later_report_review_keys")
            if "later_report_review_keys" in fields else [""] * len(rows))
    if len(keys) != len(rows):
        raise ListError("each later report needs one review key slot")
    reports: list[ListReport] = []
    for row, key in zip(rows, keys):
        report = read_report(json.dumps(row), field_text(key, "later report review key"))
        if not isinstance(report, ListReport):
            raise ListError("missing later report")
        reports.append(report)
    return tuple(reports)


def _proof(raw: object) -> ListProof:
    match json_fields(raw):
        case {"id": identity, "time": str(time), "source": source, "words": str(words), "link": str(link), **extra}:
            return ListProof(_identifier(identity, "proof ID"), required_time(time),
                             _identifier(source, "proof source"), words, link, extra_keys=tuple(extra.items()))
        case _:
            raise ListError("invalid proof")


def _split_item(fields: dict[str, str], body: str) -> tuple[list[str], tuple[tuple[str, str], ...], str]:
    if not body.startswith(NEXT_STEP_SECTION):
        raise ListError("missing Next step section")
    body = body[len(NEXT_STEP_SECTION):]
    texts: list[str] = []
    sections: list[tuple[str, int]] = []
    if "sections" in fields:
        for row in _array(fields["sections"], "sections"):
            match row:
                case [str(heading), int(length)] if type(length) is int and length >= 0:
                    validate_one_line(heading, "section heading")
                    sections.append((heading, length))
                case _:
                    raise ListError("invalid List section")
    for key, name in _ITEM_SECTIONS:
        following = sections[0][0] if sections and name == "Log" else name
        text, body = record_store.split_section(body, int(fields[key + "_length"]), following)
        texts.append(text)
    unknown: list[tuple[str, str]] = []
    for index, (heading, length) in enumerate(sections):
        following = sections[index + 1][0] if index + 1 < len(sections) else "Log"
        text, body = record_store.split_section(body, length, following)
        unknown.append((heading, text))
    return texts, tuple(unknown), body


def item_sections(fields: dict[str, str], body: str) -> tuple[list[str], str]:
    texts, _, log = _split_item(fields, body)
    return texts, log


def project_conversation_questions(item: ListItem) -> ListItem:
    return replace(item, questions=list_exchange.project_questions(item.questions, item.conversation))


def decode_item(store: record_store.NumberedRecords, fields: dict[str, str], body: str,
                 exchanges: tuple[list_exchange.FiledExchange, ...],
                 origin: NativeQuestionItem | NoQuestionItem, *,
                 keyless_kind: QuestionItemKind | NoQuestionItem = NoQuestionItem.ORDINARY,
                 allowance: Callable[[], int] | None = None) -> ListItem:
    texts, sections, body = _split_item(fields, body)
    log_lines = body.removesuffix("\n").split("\n") if body else []
    number = int(fields["number"])
    legacy_allowance = cache(series_run_limit if allowance is None else allowance)
    schedule = decode_schedule(cast(object, json.loads(fields.get("schedule", "null"))), legacy_allowance)

    def read_log_schedule(raw: object) -> Schedule:
        return decode_schedule(raw, lambda: schedule.run_allowance if isinstance(schedule, ScheduledSeries) else legacy_allowance())

    changes = tuple(read_log_line(line.removesuffix("\r"), number, read_log_schedule) for line in log_lines)
    for index, entry in enumerate(changes):
        if isinstance(entry, QuestionAskOrParkChange) and not ask_or_park_change(changes, index):
            raise ListError("only a Question ask or park can record a previous update")
        if isinstance(entry.what, MarkedReadKeepingUpdates):
            first = entry.what.first_unseen
            if not (0 <= first < index and ask_or_park_change(changes, first)):
                raise ListError("a kept Question update must point to an earlier ask or park")
    tags = (read_tags(cast(object, json.loads(fields["tags"]))) if "tags" in fields
            else next((event.tags for change in reversed(changes) if isinstance(event := change.what, TagsChanged)), ()))
    closed, closing_words = time_value(fields["closed"]), fields["closing_words"]
    if fields["state"] == _LEGACY_DONE:
        closed, closing_words = time_value(fields["updated"]), _LEGACY_DONE
    stored_state = read_stored_state(fields["state"])
    eta, eta_kind = fields["eta"], fields["eta_kind"]
    retired_eta = (RetiredEta(LegacyEtaWord(eta), "text" if eta_kind == "text" else "time or status")
                   if eta in LegacyEtaWord else NoRetiredEta.ABSENT)
    item = ListItem(number, fields["title"],
                    UnassignedOwner(fields["owner"]) if fields["owner"] in UnassignedOwner else staff.StaffId(fields["owner"]),
                    staff.StaffId(fields.get("producer", store.owner)),
                    fields["unit"], stored_state if isinstance(stored_state, ItemState) else ItemState.WORKING,
                    next_check_value(fields["next_check"]),
                    read_eta(eta, eta_kind),
                    time_value(fields["unread_since"]), parking_value(fields["parked_until"]),
                    read_dependencies(cast(object, json.loads(fields["blocked_by"]))),
                    read_related_items(cast(object, json.loads(fields["related_to"]))), _saved_requester(fields["requested_by"]),
                    time_value(fields["opened"]), time_value(fields["updated"]), closed,
                    closing_words, texts[0], texts[1], texts[2], texts[3], changes,
                    read_review_keys(cast(object, json.loads(fields.get("reviews", "[]")))),
                    delivery_state.read_list_questions(fields.get("questions", "[]")), schedule,
                    _read_run_deliveries(fields), list_draft.read_list_draft(fields),
                    _read_asks(fields.get("asks", "[]")),
                    read_report(fields.get("report", ""), fields.get("report_review_key", "")),
                    exchanges, origin, _read_legacy_reply_marks(fields.get("legacy_read_replies", "[]")), tags=tags,
                    item_type=read_item_type(fields["item_type"]) if "item_type" in fields else NoItemType.ABSENT,
                    needs_me_sentence=fields.get("needs_me_sentence", ""), description=fields.get("description", ""),
                    work_group=fields.get("work_group", ""),
                    start_delay_hours=_start_delay(int(fields.get("start_delay_hours", "0"))),
                    keyless_question_kind=keyless_kind,
                    marks=read_marks(cast(object, json.loads(fields.get("marks", "[]")))),
                    retired_eta=retired_eta, eta_move_request=EtaMoveRequest(fields.get("eta_move_request", "")),
                    closed_by=fields.get("closed_by", ""),
                    question_history=fields.get("question_history", ""),
                    record_details=new_records.decode(fields.get("record_details", "")),
                    question_registration=fields.get("question_registration", ""),
                    conversation=list_exchange.decode_conversation(fields.get("conversation", "")),
                    part_of=_part_of(int(fields["part_of"]), number) if "part_of" in fields else NoPlan.ABSENT,
                    design=_read_design(cast(object, json.loads(fields["design"]))) if "design" in fields else NoDesign.ABSENT,
                    working_count=_working_count(int(fields.get("working_count", "0"))),
                    not_before=required_time(fields["not_before"]) if "not_before" in fields else NoTimestamp.UNSET,
                    later_reports=read_later_reports(fields),
                    proofs=tuple(_proof(row) for row in _array(fields["proofs"], "proofs")) if "proofs" in fields else (),
                    agent_questions=tuple(_read_agent_question(row) for row in _array(fields["agent_questions"], "agent_questions"))
                    if "agent_questions" in fields else (),
                    unknown_fields=tuple((key, value) for key, value in fields.items() if key not in KNOWN_HEADERS
                                         and not ("question_registration" in fields and key in record_store.QUESTION_PUSH_HEADERS)),
                    unknown_sections=sections)
    return _project_wait_state(project_conversation_questions(item), stored_state)


def _project_wait_state(item: ListItem, state: ItemState | LegacyWaitState) -> ListItem:
    if isinstance(state, LegacyWaitState):
        marks = item.marks | {ItemMark(state.value)}
    elif state is ItemState.ANSWERED and not is_question_type(item):
        has_reply_log = any(isinstance(entry.what, (QuestionAnswered, ReturnedAnswer)) for entry in item.log)
        unread = bool(unread_answer_ids(item)) if has_reply_log else isinstance(item.unread_since, datetime)
        marks = item.marks | {ItemMark.NEW_ANSWER} if unread else item.marks
    else:
        return item
    return with_marks(replace(item, state=_previous_work_state(reversed(item.log))), marks)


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
    validate_item(item)
    return item


def read_item(store: record_store.NumberedRecords, identity: str, fields: dict[str, str], body: str, *,
               allowance: Callable[[], int] | None = None) -> ListItem:
    try:
        if "question_kind" in fields and "question_source_key" not in fields:
            return read_keyless_question(store, identity, fields, body, allowance=allowance).item
        exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
        origin = read_native_question(fields, exchanges)
        return _checked_item(identity, decode_item(store, fields, body, exchanges, origin, allowance=allowance))
    except (ValueError, KeyError, TypeError) as error:
        raise store.invalid(identity, error) from None


class IncompleteListScan(OSError):
    """A destination check could not read the whole List."""


@dataclass(frozen=True)
class ScannedListRow:
    keeper: staff.StaffId
    item: ListItem

    @property
    def destination(self) -> ListDestination:
        return ListDestination(self.keeper, self.item.number)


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
    step: WorkStep | NoStep
    part_of: int | NoPlan
    # True only if the item names a Plan and reached Delivered at least once.
    delivered_in_plan: bool
    plan_approved: bool
    design: Design | NoDesign
    not_before: Timestamp
    is_question: bool
    tags: tuple[Tag, ...]

    @property
    def id(self) -> str:
        return f"L{self.number}"

    @property
    def key(self) -> str:
        return f"{self.keeper}/{self.id}"


# The saved text of these keys is the key itself.
_PLAIN_KEY = re.compile(r"[A-Za-z0-9 ._:/#-]+")


# The header that this module writes: one JSON string on each line. The match costs far less than a decode.
_WRITTEN_HEADER = re.compile(
    r'---\n(?:[a-z_]+: "(?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*+"\n)++---\n\n')
_LINK_FIELDS = ("reviews", "filed_exchanges", "later_reports")


def links_are_whole(store: record_store.NumberedRecords, identity: str, saved: bytes) -> bool:
    """Check the header and the link fields of a row. Decode the full header only when it is not as written here."""
    try:
        text = saved.decode()
        written = _WRITTEN_HEADER.match(text)
        links: list[str] = []
        if written is not None and f'\nid: "{identity}"\n' in written[0]:
            header = written[0]
            for name in _LINK_FIELDS:
                _, found, rest = header.partition(f"\n{name}: ")
                value = rest.partition("\n")[0]
                if f"\n{name}: " in rest:
                    return False
                # Most rows have no link of this kind.
                if found and value != '"[]"':
                    links.append(cast(str, json.loads(value)))
        else:
            fields = store.parse_text(identity, text).fields
            links.extend(fields.get(name, "") for name in _LINK_FIELDS)
        for value in links:
            _ = cast(object, json.loads(value or "[]"))
    except (ValueError, ListError, RecursionError):
        return False
    return True


def scan_list_records(*, require_root: bool = False,
                      only_items: frozenset[str] | AllItems = AllItems.INCLUDED,
                      naming: tuple[str, ...] = (),
                      skip_unreadable: Callable[[staff.StaffId, str], bool] | None = None,
                      skip_recursive_rows: bool = True,
                      stopping: Callable[[], bool] = lambda: False) -> tuple[ScannedListRow, ...]:
    """Read List rows. Raise an error for unreadable rows unless the caller can skip them.

    With naming, read only the rows whose saved text holds one of these keys. The search is much faster than
    the decode of each row. A key that JSON or the record header can escape selects every row.
    A row with damaged links can have lost a key, so the scan reads it too and reports its damage.

    A missing root is an incomplete scan when the caller requires the root. A stop also gives an incomplete scan.
    """
    if only_items is not AllItems.INCLUDED and not only_items:
        return ()
    wanted = tuple(key.encode() for key in naming) if all(_PLAIN_KEY.fullmatch(key) for key in naming) else ()
    rows: list[ScannedListRow] = []
    path = record_store.list_root()
    seen: set[Path] = set()
    held = _held_items.get()
    zone = kept_zone() if held is not None else None
    location = str(path)
    try:
        if not require_root and not record_store.saved_path_exists(path):
            return ()
        for owner in sorted(path.iterdir()):
            location = str(owner)
            if not stat.S_ISDIR(owner.lstat().st_mode):
                continue
            keeper = staff.StaffId(owner.name)
            store = item_store(keeper)
            path = store.folder()
            location = str(path)
            if not record_store.saved_path_exists(path):
                continue
            physical = list_folder_identity(keeper)
            if physical in seen:
                continue
            seen.add(physical)
            for name in sorted(os.listdir(path)):
                stem, suffix = os.path.splitext(name)
                if (suffix != ".md" or not store.valid_id(stem)
                        or only_items is not AllItems.INCLUDED and stem not in only_items):
                    continue
                location = f"{keeper}/{stem}"
                if stopping():
                    raise IncompleteListScan("the scan stopped")
                if wanted:
                    row = path / name
                    # The read below reports a row that this read cannot open.
                    with suppress(OSError):
                        saved = row.read_bytes()
                        if not any(key in saved for key in wanted) and links_are_whole(store, stem, saved):
                            continue
                try:
                    item = _held_item(held, f"{path}/{name}", zone) if held is not None else None
                    rows.append(ScannedListRow(keeper, load(keeper, stem) if item is None else item))
                except (OSError, ListError, RecursionError) as error:
                    if isinstance(error, RecursionError) and not skip_recursive_rows:
                        raise
                    if skip_unreadable is None or not skip_unreadable(keeper, stem):
                        raise
                    detail = " ".join(str(error).splitlines())
                    print(f"List item {location}: {detail}", file=sys.stderr)
    except (OSError, ListError, RecursionError) as error:
        detail = " ".join(str(error).splitlines())
        raise IncompleteListScan(f"{location}: {detail}") from error
    return tuple(rows)


@dataclass(frozen=True)
class KeylessQuestionItem:
    item: ListItem

    @property
    def candidate_origins(self) -> frozenset[NativeQuestionItem]:
        return frozenset(origin for origin in native_question_origins(self.item.filed_exchanges)
                         if origin.kind is self.item.keyless_question_kind)


def read_keyless_question(store: record_store.NumberedRecords, identity: str, fields: dict[str, str],
                           body: str, *, allowance: Callable[[], int] | None = None) -> KeylessQuestionItem:
    exchanges = list_exchange.decode(fields.get("filed_exchanges", "[]"))
    kind = QuestionItemKind(fields["question_kind"])
    item = decode_item(store, fields, body, exchanges, NoQuestionItem.ORDINARY,
                        keyless_kind=kind, allowance=allowance)
    return KeylessQuestionItem(_checked_item(identity, item))


def schedule_revision(schedule: Schedule) -> str:
    return hashlib.sha256(repr(schedule).encode()).hexdigest()


def _start_delay(value: object) -> int:
    """Read a start delay in whole hours. A Custom wait has no upper limit."""
    if type(value) is not int or value < 0:
        raise ListError("the start delay must be a whole number of hours, 0 or more")
    return value


WORKING_CHANGE = FieldChange("Updated", {"state": ItemState.WORKING})


def is_tell_move(log: tuple[ItemChange, ...], index: int) -> bool:
    """Find a state, mark or design change that accompanies Tell or a start message."""
    event = log[index].what
    if index + 1 == len(log) or not (
            event == WORKING_CHANGE or isinstance(event, FieldChange) and ("marks" in event.fields or "design" in event.fields)
            and event.fields.keys() <= {"marks", "needs_me_sentence", "design"}):
        return False
    feedback = log[index + 1]
    return (is_page_source(feedback.source) and feedback.time == log[index].time
            and isinstance(feedback.what, PageFeedback)
            and (feedback.what.action == "tell" or feedback.what.start_message))


def staff_field_update(event: LogContent, source: str) -> bool:
    """Find a field update from an owner or producer."""
    # Producer entries store the fields and the source.
    return (isinstance(event, OwnerUpdateChange)
            or (isinstance(event, FieldChange) and event.action == "Updated"
                and source.split(maxsplit=1)[:1] != ["nate"] and not event.fields.keys() <= {"state"}))


def own_page_entry(entry: ItemChange) -> bool:
    """Find nate's own page entries and the messages of the owner move. They do not change the unread update."""
    if entry.source == IMAGE_ANSWER_SOURCE:
        return True
    if isinstance(entry.what, PageFeedback) and entry.what.origin is PageNoticeOrigin.OWNER_MOVE:
        return True
    if entry.source == TOP_PRIORITY_SOURCE and isinstance(entry.what, PageFeedback) and entry.what.studio_save_notice:
        return True
    return is_page_source(entry.source) and (isinstance(entry.what, MarkedRead) or entry.what == "Marked read"
                                             or _is_feedback(entry) or is_page_request_receipt(entry))


def is_change_history(entry: ItemChange) -> bool:
    """Tell if the entry belongs to a change on the item. It reads or ends nothing on the item itself."""
    return entry.source == "change move" or any(name == "change" for name, _ in entry.extra_keys)


def ask_or_park_change(log: tuple[ItemChange, ...], index: int) -> bool:
    change = log[index]
    event = change.what
    if isinstance(event, (AskOpened, AskWithdrawn, Unparked)) or isinstance(event, FieldChange) and event.action == "Parked":
        return True
    if index and isinstance(event, str) and event.startswith("Later: ") and is_page_source(change.source):
        park_entry = log[index - 1]
        return (park_entry.time == change.time and park_entry.source == change.source
                and isinstance(park_entry.what, FieldChange) and park_entry.what.action == "Parked")
    return False


def _kept_question_changes(log: tuple[ItemChange, ...], start: int, end: int) -> Iterator[ItemChange]:
    for index in range(end - 1, start - 1, -1):
        if ask_or_park_change(log, index):
            yield log[index]


def _late_answers(item: ListItem) -> frozenset[int]:
    """Find the log indexes of answers from before the close of a Closed item.

    The answer line comes after the close in the log, but the answer time is before it.
    At equal times the log order decides, so the answer is not late.
    A read of the item or of a linked change does not count, because nate did not see the answer then.
    An item that is open again shows such an answer as unread.
    """
    if item.state is not ItemState.CLOSED:
        return frozenset()
    late: set[int] = set()
    closed: Timestamp = NoTimestamp.UNSET
    for index, change in enumerate(item.log):
        content = change.what
        if isinstance(content, FieldChange) and content.action == "Closed" and not is_change_history(change):
            closed = change.time if not isinstance(closed, datetime) else max(closed, change.time)
        elif (isinstance(content, (QuestionAnswered, ReturnedAnswer)) and isinstance(closed, datetime)
              and change.time < closed):
            late.add(index)
    return frozenset(late)


def unread_changes(item: ListItem, *, include_park_receipts: bool = False) -> Generator[ItemChange]:
    """Give unread changes in reverse order. Exclude page feedback and its state, mark or design change.

    A read or a close ends the walk. A reopen is the last change that the walk gives.
    """
    if not isinstance(item.unread_since, datetime):
        return
    question = is_question_type(item)
    late = _late_answers(item)
    for index in range(len(item.log) - 1, -1, -1):
        change = item.log[index]
        content = change.what
        if index in late or isinstance(content, FormatEvent) or is_change_history(change):
            continue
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
        if park_receipt or not (isinstance(content, TagsChanged) or own_page_entry(change)
                                or (question and staff_field_update(content, change.source))
                                or is_tell_move(item.log, index)):
            yield change
        if isinstance(content, Reopened) or content == "Reopened":
            return


def _unread_question_replies(item: ListItem) -> Iterator[ItemChange]:
    late = _late_answers(item)
    log = (item.log[index] for index in range(len(item.log) - 1, -1, -1) if index not in late)
    return _question_reply_changes(log, item.legacy_read_replies, _nate_answer_times(item))


def _nate_answer_times(item: ListItem) -> tuple[datetime, ...]:
    """An answer from Nate reads the replies that came before it."""
    if item.conversation is None:
        return ()
    return tuple(message.time for message in item.conversation.messages
                 if message.sender is list_exchange.Nate.USER and message.action is list_exchange.ConversationAction.ANSWER
                 and isinstance(message.time, datetime))


def _question_reply_changes(log: Iterable[ItemChange], legacy_marks: frozenset[UnreadAnswerId],
                            answered: tuple[datetime, ...]) -> Iterator[ItemChange]:
    read_times = list(answered)
    for change in log:
        if change.source == IMAGE_ANSWER_SOURCE or is_change_history(change):
            continue
        content = change.what
        if (isinstance(content, MarkedRead) or content == "Marked read"
                or isinstance(content, QuestionRequestReceipt) and content.followup):
            read_times.append(read_through(change))
        elif isinstance(content, (QuestionAnswered, ReturnedAnswer)):
            identity = content.question_id if isinstance(content, QuestionAnswered) else content.identity
            if identity not in legacy_marks and question_path.answer_is_unread(change.time, read_times):
                yield change


def unread_reply_times(item: ListItem) -> dict[UnreadAnswerId, datetime]:
    """Find the time of each List reply that needs acknowledgment."""
    question = isinstance(item.question_kind, QuestionItemKind)
    changes = _unread_question_replies(item) if question else unread_changes(item, include_park_receipts=True)
    replies = _reply_times(changes)
    if item.conversation is not None and isinstance(origin := item.native_question, NativeQuestionItem):
        prefix = origin.source_key + "/"
        reads = (*_nate_answer_times(item),
                 *(read_through(entry) for entry in item.log if isinstance(entry.what, MarkedRead)))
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
            read_times.append(read_through(change))
    return answers


def unread_answer_ids(item: ListItem, *, linked_answers: Iterable[UnreadAnswerId] = ()) -> frozenset[UnreadAnswerId]:
    """Find replies that still need acknowledgment."""
    return frozenset(unread_reply_times(item)).union(linked_answers)


GO_NEXT_STEP = "-next-step"


def next_step_go_id(request: str) -> str | None:
    """Find the go id of a Go's next-step notice, or None for each other request."""
    go_id = request.removesuffix(GO_NEXT_STEP)
    return go_id if go_id != request else None


def is_page_request_receipt(entry: ItemChange) -> bool:
    return is_page_source(entry.source) and (isinstance(entry.what, PageReceipt)
        or isinstance(entry.what, str) and entry.what.startswith(_LEGACY_RECEIPT))


def _is_feedback(entry: ItemChange) -> bool:
    return is_page_source(entry.source) and (isinstance(entry.what, PageFeedback)
        or isinstance(entry.what, str) and _LEGACY_FEEDBACK.match(entry.what) is not None)


def is_page_source(source: str) -> bool:
    """Tell if a log line records an action of nate on the Studio, also under its old name."""
    return source in PAGE_SOURCES


def shown_source(source: str) -> str:
    """Name the person or the agent behind a saved source. An action on the Studio is from nate."""
    return "nate" if is_page_source(source) else source


def _validate_page_source(source: str, *, origin: PageNoticeOrigin = PageNoticeOrigin.STUDIO, action: str = "") -> None:
    if origin is PageNoticeOrigin.OWNER_MOVE:
        if source != OWNER_MOVE_SOURCE:
            raise ListError("an owner move message must use the Owner move source")
        return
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
    parked_until = request_parking(parking_value(parking_time))
    if "unpark_no_change" in fields and (not receipt or action != "unpark"):
        raise ListError("invalid Unpark receipt")
    if receipt:
        _validate_page_source(source)
        if action == ReportVerdict.NOT_FIXED and request.startswith('change-verdict:list-') and not (words or form_words):
            return PageRequest(request, ReportVerdict.NOT_FIXED, '')
        if action not in ("change-feedback", "read", "remove", "park", "unpark", "question", "works", "unlink-item",
                          "undo-unlink-item", "link-order", "link-item", "sequence-add", "sequence-unlink",
                          "start-delay", "edit-title", "edit-description", "unpause",
                          "answer-question", "turn-into", "choose-mockup", "work-on-now", "add-to-queue", "queue-move", "queue-top", "queue-bottom"):
            raise ListError("invalid List request receipt")
        if action not in ("read", "queue-move", "queue-top", "queue-bottom", ReportVerdict.WORKS) and not words.strip():
            raise ListError("invalid List request receipt")
        received = PageRequest(request, ReportVerdict.WORKS if action == "works" else action,
                               words, form_words, parked_until)
        if action == "question":
            followup = fields.get("followup", False)
            if not isinstance(followup, bool):
                raise ListError("invalid List question receipt")
            return QuestionRequestReceipt(received, read_question_id(fields.get("question_id")), followup)
        if "unpark_no_change" in fields:
            reason = fields["unpark_no_change"]
            if reason not in (UnparkNoChangeReason.EXPIRED, UnparkNoChangeReason.NO_ACTIVE_PARKING):
                raise ListError("invalid Unpark outcome")
            return UnparkNoChangeReceipt(received, UnparkNoChangeReason(reason))
        return received
    state, alerted_to, target = fields.get("state"), fields.get("alerted_to", ""), fields.get("read_update", "")
    if state not in ("pending", "sent", "alerted") or not isinstance(alerted_to, str) or not isinstance(target, str):
        raise ListError("invalid List feedback log")
    if (action not in ("tell", "remove", "park", "unpark", "read", "unpause", "go-no", "scheduled-assignee", "follower-start", "action-words", "moved-form",
                    "producer-assignment", "owner-assignment", "scheduled-assignment", "start-assignment", "not-applied", "not works")
            or action != ReportVerdict.NOT_FIXED and not words.strip()):
        raise ListError("invalid List feedback action")
    recipient = field_text(fields.get("recipient", ""), "feedback recipient")

    def recipients(name: str) -> tuple[staff.StaffId, ...]:
        value = fields.get(name, [])
        if isinstance(value, str) and name == "additional_recipient":
            return (staff_id(value, name),) if value else ()
        if not isinstance(value, list):
            raise ListError(f"invalid {name}")
        return tuple(staff_id(field_text(person, name), name) for person in cast(list[object], value))

    origin = PageNoticeOrigin(field_text(fields.get("origin", PageNoticeOrigin.LIST_PAGE), "feedback origin"))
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
    choices = fields.get("choice_ids", [])
    if not isinstance(choices, list):
        raise ListError("invalid feedback choices")
    names = fields.get("recipient_names", {})
    if not isinstance(names, dict):
        raise ListError("invalid feedback names")
    return PageFeedback(request, words, state, alerted_to,
                        UnreadUpdate(target) if target else NoUnreadUpdate.ABSENT,
                        ReportVerdict.NOT_FIXED if action == "not works" else action,
                        form_words, parked_until,
                        recipient=staff_id(recipient, "feedback recipient") if recipient else LegacyFeedbackRecipient.KEEPER,
                        additional_recipients=recipients("additional_recipient"), origin=origin,
                        typed_words=fields.get("typed_words") is True,
                        choice_ids=tuple(field_text(value, "feedback choice") for value in cast(list[object], choices)),
                        delivered_at=time_value(field_text(fields.get("delivered_at", ""), "delivery time")),
                        recipient_names=tuple((staff_id(person, "recipient"), field_text(name, "recipient name"))
                                              for person, name in cast(dict[str, object], names).items()),
                        confirmed_recipients=recipients("confirmed_recipients"),
                        failed_recipients=recipients("failed_recipients"),
                        carries_action_words=fields.get("carries_action_words") is True,
                        action_words_unconfirmed=fields.get("action_words_unconfirmed") is True, priority=priority)
