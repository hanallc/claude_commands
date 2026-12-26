#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Publish all change reviews, or retain an older selected-row link with --production NAME C27."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import shlex
import socket
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import IO, Literal, NotRequired, TypedDict, cast
from urllib.parse import parse_qs, urlsplit
from weakref import WeakSet, WeakValueDictionary, finalize

from scripts.list_stop.admission import admitted
from scripts.production import item_changes, list_destination, list_records, list_settings, new_records
from scripts.review_links import console_paths
from scripts.review_links.send_hold import AlertRoute
from scripts.console_text import check as console_text

from scripts.agents import remote
from scripts.lib import build_folders, process_start
from scripts.lib.boot_identity import boot_identity
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_result, session_send
from scripts.message.address import STAFF_PREFIX
from scripts.production import change_review as change_review
from scripts.production import investigation, list_exchange, proposal_issue, session_staff, unit_lookup, record_store
from scripts.production.issues import Issue
from scripts.production import new_item_answer, update_registration
from scripts.production import unrouted_alert, change_routing, delivery_state, duty_alert, next_item, showrunners, staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production.unrouted_alert import retry_saved_words as retry_saved_words
from scripts.production.delivery_state import (
    NoSavedListKeeper, NoQuestionSendOwner, NoQuestionSendReceipt, QuestionAttempt, QuestionAttemptMissing,
    QuestionSendOwner, QuestionSendReceipt, QuestionSendState, QuestionSource,
    AnsweredQuestion as AnsweredQuestion, DeliveryIntent as DeliveryIntent, DeliverySlots as DeliverySlots,
    FailedDelivery as FailedDelivery, NoDelivery as NoDelivery, NoFailedDelivery as NoFailedDelivery,
    NoQuestion as NoQuestion, OpenQuestion as OpenQuestion,
    ValidationRequested as ValidationRequested,
)
from scripts.lib import atomic_file, conf, urgency
from scripts.lib.user_zone import user_zone
from scripts.production.production_doc import Refusal as Refusal, read_production
from scripts.feature_log import feature_log
from scripts.review_links.question_path import AnswerTime, NO_ANSWER_TIME, answer_log_id
from scripts.review_links.console_paths import CONSOLE_FOLDER as CONSOLE_FOLDER
from scripts.review_links import (console_theme, delivery_stops, image_store, new_item_dialog, page_frame, pasted_image, picture_links,
                                  question_record, refusal_answer_index, review_events, reply_tokens, review_link, staff_names)
from scripts.review_links.question_record import AnswerRefused as AnswerRefused
from scripts.message.review_hold import REVIEW_ASK_LEAD as REVIEW_ASK_LEAD
from scripts.review_links.review_keys import REVIEW_DELIVERY_KEY_PREFIX as REVIEW_DELIVERY_KEY_PREFIX
from scripts.review_links.review_keys import review_delivery_key as review_delivery_key
from scripts.review_links.review_items import (
    CompletedFeedback as CompletedFeedback, OpenFeedback as OpenFeedback, ReviewItem, NO_SAVED_CHANGE_ANSWERER,
    change_history_fields, change_on_list, change_slots, decode_change_delivery, failed_question, validation_recipients, validation_request_words,
)

MANIFEST = ".review-link-changes.json"
PAGE_NAME = "changes.html"
REBUILDS_NAME = "rebuilds.html"
BROWSER_MANIFEST = ".review-link-browser.json"
SEND_ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)
SENDER = Path(__file__).stem
DELIVERY_PREFIX = ".review-link-delivery-"
ASK_REPLY_HEADING = "\nAnswer with this command:\n"
CURRENT_ASK_REPLY_HEADING = "\nAnswer the current question with this command:\n"
SUPERSEDED_ASK_NOTICE = "\n\nA newer question superseded this question.\n"
ASK_CLOSED_NOTICE = "\n\nThis question no longer accepts a reply."
DELIVERY_ALERT_HANDOFF = "The user's answer is saved. Pass it on by hand."
CLOSEOUT_PREFIX = refusal_answer_index.CLOSEOUT_PREFIX
IMAGE_QUESTION_ROW_PREFIX = "Images "
ASSIGNEE_ROW_SUFFIX = ":assignee"
# A question or words with Approved on a picture bring the changed picture when they imply a change.
PICTURE_CHANGE_LINE = ("If the user's words imply a change, change the mockup and send the new picture with your answer. "
                       "Send text alone only when nothing changes. "
                       "Send the new picture the same way as the first one.")


class BrowserManifest(TypedDict):
    token: str
    initial: str


type ReviewKind = Literal["changes", "questions"]
TITLES: dict[ReviewKind, str] = {"changes": "Changes to review", "questions": "Questions to answer"}


@dataclass(frozen=True)
class ReviewBrowser:
    token: str
    initial: str = ""
    kind: ReviewKind = "changes"


class PageManifest(TypedDict):
    review_list: str
    production: str
    rows: list[str]
    token: str


class StoredDeliveryIntent(TypedDict):
    attempt: str
    state: Literal["pending"]
    recipients: list[str]


class StoredValidationIntent(StoredDeliveryIntent):
    feedback: str


class StoredValidationRequested(TypedDict):
    attempt: str
    state: Literal["sent"]
    feedback: str
    recipients: list[str]


class StoredOpenQuestion(TypedDict):
    question_id: str
    text: str
    delivery: StoredDeliveryIntent | None
    kind: NotRequired[Literal["feedback"]]


class StoredAnsweredQuestion(TypedDict):
    question_id: str
    text: str
    answer: str
    kind: NotRequired[Literal["feedback"]]


class StoredDeliverySlots(TypedDict, total=False):
    handed_at: str
    answered_at: str
    answered_by: str
    completed_validation: str
    waiting_why: str
    validation: StoredValidationIntent | StoredValidationRequested
    verdict: StoredDeliveryIntent
    question: StoredOpenQuestion | StoredAnsweredQuestion
    earlier_questions: dict[str, str]
    user_answer: StoredUserAnswer
    review_message: StoredReviewMessage


WITH_SHOWRUNNER = "This change is already with the showrunner."
CHANGE_HANDOFFS = frozenset(("validate", "question", "feedback"))
VALIDATION_QUESTION = "validation-question"


def saved_delivery_metadata(path: Path) -> dict[str, str]:
    """Read the saved times, answerer and completed validation ID."""
    try:
        fields = delivery_state.read_fields(path)
    except (FileNotFoundError, ValueError):
        return {}
    return {key: value for key in ("handed_at", "answered_at", "answered_by", change_review.COMPLETED_VALIDATION)
            if isinstance(value := fields.get(key), str)}


def read_handed_at(path: Path) -> str | None:
    return saved_delivery_metadata(path).get("handed_at")


def require_user_turn(slots: DeliverySlots) -> None:
    if not slots.waits_for_user(False):
        raise ChangeHandoffRefused(WITH_SHOWRUNNER)


ImageQuestionDispatchState = Literal["started", "started_after_unconfirmed", "accepted"]


class ImageQuestionDispatch(TypedDict):
    attempt: str
    state: ImageQuestionDispatchState


@dataclass(frozen=True)
class NoImageQuestionDispatch:
    """The record has no send mark for this image question."""


class ScopedReplyCommand(TypedDict):
    key: str
    exchange: NotRequired[str]
    token_sha256: NotRequired[str]


def scoped_reply_exchange(command: ScopedReplyCommand) -> str:
    return command.get("exchange", command.get("token_sha256", ""))


class ReviewMarkReadProof(TypedDict):
    """Find the native record that must hold the delivery key."""

    path: str


class ReviewMessageSaveState(Enum):
    SAVED = "saved"
    NOT_SAVED = "not saved"
    UNKNOWN = "unknown"


class ReviewActionFeedback(TypedDict):
    """Keep the result of an action while its words await confirmation."""

    answer: str
    delivered: bool
    mark_read: NotRequired[ReviewMarkReadProof]
    linked_item: NotRequired[str]


class StoredReviewMessage(TypedDict):
    saved: bool
    source: str
    owner: str
    message: str
    # A record saved before efficiencies has no row; its row is the source's stem.
    row: NotRequired[str]
    image_question_dispatch: NotRequired[ImageQuestionDispatch]
    submission_request: NotRequired[str]
    submission_delivered: NotRequired[bool]
    action_feedback: NotRequired[ReviewActionFeedback]
    scoped_reply: NotRequired[ScopedReplyCommand]


class StoredDeliveryCloseout(TypedDict):
    review_list: str
    row: str
    messages: list[str]
    failed_delivery: NotRequired[StoredFailedDelivery]
    review_dispatch: NotRequired[StoredReviewDispatch]
    question_dispatch: NotRequired[StoredQuestionDispatch]
    pending_alerts: NotRequired[list[SavedReviewAlert | PendingStudioAlert]]
    studio_alert_attempt: NotRequired[str]
    studio_alert_recipients: NotRequired[list[staff.StaffId]]


class PendingAlertMessage(TypedDict):
    message: str
    key: NotRequired[str]
    retry_on_restart: NotRequired[bool]


class PendingDeliveryAlert(PendingAlertMessage):
    recipient: staff.StaffId


class PendingDutyAlert(PendingAlertMessage):
    duty: str
    excluded_recipient: NotRequired[staff.StaffId]


type SavedReviewAlert = PendingDeliveryAlert | PendingDutyAlert


def saved_alert_key(alert: SavedReviewAlert) -> tuple[str | None, str]:
    return alert.get("key"), alert["recipient"] if "recipient" in alert else alert["duty"]


class PendingStudioAlert(TypedDict):
    failed_recipient: staff.StaffId
    message: str
    key: str
    item_owner: NotRequired[staff.StaffId]
    journaled: NotRequired[Literal[True]]
    question: NotRequired[Literal[True]]


class StoredReviewDispatch(TypedDict):
    attempt: str
    state: Literal["started", "finished"]
    keyed: NotRequired[Literal[True]]
    # The sender kept the words for a busy recipient (I508). No copy of the key goes again until its staff receipt.
    held: NotRequired[Literal[True]]
    held_at: NotRequired[float]
    held_recipients: NotRequired[list[staff.StaffId]]
    receipt_alert: NotRequired[str]
    alert_route: NotRequired[AlertRoute]


class StoredQuestionDispatch(TypedDict):
    attempt: str
    state: Literal["started", "finished", "failed", "unknown"]
    question_id: NotRequired[str]
    error: NotRequired[str]


class StoredFailedDelivery(TypedDict):
    attempt: str
    review_list: str
    row: str
    last_error: str
    change_verdict: NotRequired[Literal[True]]


NO_FAILED_DELIVERY = NoFailedDelivery()


@dataclass(frozen=True)
class DeliveryConfirmed:
    """The transport accepted the message."""

    already_accepted: bool = False


@dataclass(frozen=True)
class DeliveryUnconfirmed:
    """This call has no confirmed transport result. held: the sender has the words of the key.

    A repeat of the key is safe: the sender keeps one copy. not_arrived: why its last copy ended."""

    needs_staff_receipt: bool = False
    held: bool = False
    kept: bool = False
    not_arrived: str = ""
    stopped: bool = False


type DeliveryOutcome = DeliveryConfirmed | FailedDelivery | DeliveryUnconfirmed


QuestionOutcome = Literal["answer", "followup", "skip", "question", "feedback"]


class StoredUserAnswer(TypedDict):
    saved: bool
    saved_at: NotRequired[float]
    source: str
    production: str
    owner: str
    question: str
    answer: str
    message: str
    # A record saved before follow-ups and skips has no kind; it is an answer.
    kind: NotRequired[QuestionOutcome]
    question_id: NotRequired[str]
    question_text: NotRequired[str]
    scoped_reply: NotRequired[ScopedReplyCommand]
    studio_answer: NotRequired[Literal[True]]
    studio_delivery: NotRequired[Literal[True]]
    studio_delivery_row: NotRequired[str]
    review_ask: NotRequired[str]
    # The send that made this save. An older save has none, so no later send can claim it.
    request: NotRequired[str]


@dataclass(frozen=True)
class QuestionDelivery:
    """One question and its message attempt share the same saved identity."""

    question_id: str
    text: str
    attempt: str


@dataclass(frozen=True)
class ReviewPage:
    review_list: Path
    production: Path
    rows: tuple[str, ...]
    token: str


@dataclass(frozen=True)
class AssignedReviewPage(ReviewPage):
    """The staff record supplies this row's current showrunner."""

    owner: change_routing.ChangeOwner


type ChangeWorkFiling = Callable[[ReviewPage, dict[str, str], change_routing.ChangeAssignment, str, str],
                                 list_destination.ListDestination | investigation.NoListDestination]


_change_work_filing: ContextVar[ChangeWorkFiling] = ContextVar(
    "change_work_filing", default=lambda _page, _row, _assignment, _outcome, _words:
    investigation.NoListDestination.ABSENT)


@contextmanager
def file_change_actions(filing: ChangeWorkFiling) -> Generator[None]:
    """Use the same List filing path for live change forms."""
    token = _change_work_filing.set(filing)
    try:
        yield
    finally:
        _change_work_filing.reset(token)


@dataclass(frozen=True)
class LinkedChange:
    keeper: staff.StaffId
    item: str
    owner: staff.StaffId
    producer: staff.StaffId
    questions: tuple[question_record.Question, ...] = ()
    unread_questions: tuple[str, ...] = ()
    answerers: tuple[tuple[str, staff.StaffId], ...] = ()
    # The questions with the lines of their later pictures. The signed revision of the card uses the repr, so it has no part of these.
    shown_questions: tuple[question_record.Question, ...] = field(default=(), repr=False, compare=False)

    @property
    def fault_recipients(self) -> tuple[staff.StaffId, ...]:
        return tuple(dict.fromkeys((self.owner, self.producer))) if self.owner else ()


_linked_change: ContextVar[LinkedChange | None] = ContextVar('linked_change', default=None)
studio_request = ContextVar("studio_change_request", default="")


def feedback_row(key: str, request: str) -> str:
    return f"change-feedback-{request}/{key}"


@contextmanager
def linked_change_actions(target: LinkedChange) -> Generator[None]:
    token = _linked_change.set(target)
    try:
        yield
    finally:
        _linked_change.reset(token)


@dataclass(frozen=True)
class UserQuestionPage(ReviewPage):
    """A filed user question and its saved answer share one delivery record."""

    saved: StoredUserAnswer

    def __post_init__(self) -> None:
        if self.saved.get('kind') == 'question':
            if 'question_id' not in self.saved:
                self.saved['question_id'] = secrets.token_hex(4)
            identity = self.saved['question_id']
            key = 'question/'+self.saved['owner']+'/'+Path(self.saved['source']).name
            if 'question_text' not in self.saved:
                self.saved['question_text'] = stored_ask_words(self)
            if 'scoped_reply' not in self.saved:
                self.saved['message'] = self.saved['message'].replace(reply_command(key), reply_command(key, identity))


@dataclass(frozen=True)
class ReviewMessagePage(ReviewPage):
    """A Review record and its saved message use the existing delivery slots."""

    saved: StoredReviewMessage

    def needs_confirmation(self) -> bool:
        return bool(self.saved.get("submission_request")) or "action_feedback" in self.saved

    def delivery_confirmed(self) -> bool:
        feedback = self.saved.get("action_feedback")
        return bool(self.saved.get("submission_delivered")) or (feedback is not None and feedback["delivered"])


class QuestionAnswerRefused(question_record.AnswerRefused):
    """The browser can show this refusal to the user."""


class QuestionClosed(QuestionAnswerRefused):
    """The question accepts no answer. A repeat of the send that closed it gets the receipt."""

    def __init__(self) -> None:
        super().__init__("this question is no longer open; refresh the page")


class ChangeHandoffRefused(QuestionAnswerRefused):
    """The change cannot accept this action in its current state."""


class FeatureLogFailed(RuntimeError):
    """The feature log failed before the verdict could save."""


@dataclass(frozen=True)
class AnswerNotice:
    row: str = ""
    reason: str = ""
    outcome: str = ""
    feedback: str = ""


NO_ANSWER_NOTICE = AnswerNotice()


@dataclass(frozen=True)
class MessageDelivery:
    page: ReviewPage
    row: str
    recipients: tuple[staff.StaffId, ...]
    message: str
    attempt: str
    alert_recipients: tuple[staff.StaffId, ...] = ()
    scratch_cleanup: change_review.PendingVerdictCleanup | change_review.NoVerdictCleanup = change_review.NoVerdictCleanup()
    show_delivery_result: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.page, UserQuestionPage) and self.page.saved.get('kind') == 'question':
            object.__setattr__(self, 'message', self.page.saved['message'])


@dataclass(frozen=True)
class NoMessageDelivery:
    """This answer needs no message."""
    scratch_cleanup: change_review.PendingVerdictCleanup | change_review.NoVerdictCleanup = change_review.NoVerdictCleanup()


@dataclass(frozen=True, kw_only=True)
class SavedVerdictDelivery(NoMessageDelivery):
    """A repeated verdict can show its saved delivery result."""

    row: str
    attempt: str


def studio_review_delivery(page: ReviewPage) -> bool:
    return isinstance(page, UserQuestionPage) and bool(page.saved.get("studio_delivery") or page.saved.get("studio_answer"))


def _is_studio_refusal_answer(page: UserQuestionPage, row: str) -> bool:
    return (page.saved.get("kind") == "answer" and page.saved.get("studio_delivery_row") == row
            and refusal_answer_index.question_path(page.review_list))


@dataclass(frozen=True)
class NoQuestionJob:
    """This submission does not own a delivery job."""


NO_QUESTION_JOB = NoQuestionJob()

_ANSWER_COMMAND_LINE = "\nAnswer with this command: "
_LIST_ANSWER_PREFIX = "~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py answer "
_LIST_ANSWER_SUFFIX = ' --question {question_id} --text "<answer>"'


@dataclass(frozen=True)
class SavedQuestionDelivery:
    source: QuestionSource
    recipient: staff.StaffId
    title: str
    answer_command: str
    alert_owner: staff.StaffId | None = None

    @property
    def heading(self) -> str:
        return f"{self.source.row.rsplit('/', 1)[0]}: Ask question"

    @property
    def message_body(self) -> str:
        return self._body(self.answer_command)

    def _body(self, command: str) -> str:
        return f"{self.source.words}{_ANSWER_COMMAND_LINE}{command}"

    @property
    def message(self) -> str:
        return f"{self.heading}\n{self.title}\n{self.message_body}"

    def page(self) -> ReviewPage:
        path = Path(self.source.path)
        return ReviewPage(path, path.parent, (self.source.row,), "")

    def matches(self, record: QuestionAttempt) -> bool:
        return (self.source.matches_attempt(record.source) and record.recipient_id == self.recipient
                and self.matches_message(record.message))

    def matches_message(self, message: str) -> bool:
        if not self.source.row.startswith("List item "):
            # Picture questions saved before the change line carry the summary without it.
            title = self.title.removesuffix("\n" + PICTURE_CHANGE_LINE)
            return message in (self.message, f"{self.heading}\n{title}\n{self.message_body}")
        parts = message.split("\n", 2)
        if len(parts) != 3:
            return False
        heading, title, body = parts
        # Attempts saved before the keeper flag carry the List answer command without --keeper.
        before_keeper = self._body(re.sub(r" --keeper \S+", "", self.answer_command, count=1))
        return (heading == self.heading and bool(title.strip()) and title.splitlines() == [title]
                and body in (self.message_body, before_keeper))


@dataclass(frozen=True)
class QuestionDeliveryTarget:
    path: Path
    item: str
    recipient: staff.StaffId
    row: str
    title: str
    answer_command: str
    alert_owner: staff.StaffId | None = None
    initial_recipient: question_record.QuestionRecipient = question_record.DefaultQuestionRecipient.PAGE
    keeper: staff.StaffId | NoSavedListKeeper = NoSavedListKeeper()

    def saved(self, question: question_record.Question) -> SavedQuestionDelivery:
        row = f"{self.row}/{question.question_id}"
        source = QuestionSource(str(self.path.resolve()), self.item, question.question_id, question.words, row, self.keeper)
        command = self.answer_command.format(item=shlex.quote(self.item), question_id=question.question_id)
        return SavedQuestionDelivery(source, self.recipient, self.title, command, self.alert_owner)


def list_question_target(path: Path, item: str, number: int, title: str,
                         recipient: staff.StaffId, *, keeper: staff.StaffId,
                         alert_owner: staff.StaffId | None = None) -> QuestionDeliveryTarget:
    # The command names the record's folder, so a recipient never answers a same-number record in its own folder.
    command = _LIST_ANSWER_PREFIX + f"{{item}} --keeper {shlex.quote(keeper)}" + _LIST_ANSWER_SUFFIX
    return QuestionDeliveryTarget(record_store.live_list_folder(path), item, recipient, f"List item {number}",
                                  title, command, alert_owner, keeper=keeper)


def image_question_target(path: Path, image: image_store.ImageRecord) -> QuestionDeliveryTarget:
    command = ('~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py answer '
               + '--id {item} --question {question_id} --text "<answer>"')
    owner = staff.StaffId(image["owner"])
    summary = "\n".join((image["title"], *image_store.look_for_message_lines(image), PICTURE_CHANGE_LINE))
    return QuestionDeliveryTarget(path, image["id"], owner, IMAGE_QUESTION_ROW_PREFIX + image["id"],
                                  summary, command, owner)


@dataclass(frozen=True)
class VerifiedQuestionAttempt:
    """Bind a delivery attempt to the saved question that authorizes it."""

    record: QuestionAttempt
    saved: SavedQuestionDelivery


@dataclass(frozen=True)
class QuestionJob:
    """Keep the claim lock open from the claim through result publication."""

    delivery: VerifiedQuestionAttempt
    lock: IO[str]
    start: threading.Lock = field(default_factory=threading.Lock)
    release: Callable[[], None] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "release", finalize(self, self.lock.close))

    @property
    def record(self) -> QuestionAttempt:
        return self.delivery.record


@dataclass(frozen=True)
class PageQuestionSend(MessageDelivery):
    job: QuestionJob | NoQuestionJob = NO_QUESTION_JOB


def _boot_id() -> str:
    if sys.platform == "darwin":
        return subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True, timeout=5).strip()
    return boot_identity()


def _question_lock_path(path: Path, name: str) -> Path:
    return path.parent / ".review-link-question-jobs" / name


type QuestionLockAcquisition = IO[str] | Literal[LockResult.BUSY]


def _take_question_attempt_lock(path: Path) -> QuestionLockAcquisition:
    path.parent.mkdir(exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException as error:
        handle.close()
        if isinstance(error, BlockingIOError):
            return LockResult.BUSY
        raise
    return handle


def _take_question_recovery_locks(locks: ExitStack, path: Path, record: QuestionAttempt) -> QuestionLockAcquisition:
    """Take every sender lock and return the attempt lock for the claim."""
    names = [path.name, record.attempt_id]
    if isinstance(record.owner, QuestionSendOwner):
        names.append(record.owner.job_id)
    handles: dict[str, IO[str]] = {}
    for name in dict.fromkeys(names):
        handle = _take_question_attempt_lock(_question_lock_path(path, name))
        if handle is LockResult.BUSY:
            return handle
        handles[name] = locks.enter_context(handle)
    return handles[record.attempt_id]


type QuestionLockState = Literal["held", "released", "unreadable"]
type QuestionJobObservation = QuestionLockState | Literal["unobserved"]

_local_question_jobs: WeakValueDictionary[Path, IO[str]] = WeakValueDictionary()
# Each delivery record whose recipient does not have the question yet. The server start fills it again.
_unsent_questions: set[Path] = set()


def _published_question_job(path: Path) -> Literal["held", "unobserved"]:
    """Observe a job in this process without taking its lock."""
    job = _local_question_jobs.get(path.resolve())
    return "held" if job is not None and not job.closed else "unobserved"


def _question_lock_state(path: Path) -> QuestionLockState:
    try:
        with path.open("r", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "held"
        return "released"
    except FileNotFoundError:
        return "released"
    except OSError:
        return "unreadable"


def _question_owner_matches(owner: QuestionSendOwner) -> bool:
    try:
        if owner.host != socket.gethostname() or owner.boot_id != _boot_id():
            return False
        start = process_start.process_start(owner.pid)
        return isinstance(start, process_start.Started) and start.start == owner.process_start
    except (OSError, subprocess.SubprocessError):
        return False


def read_question_attempt(path: Path) -> QuestionAttempt:
    return delivery_state.decode_question_attempt(delivery_state.read_fields(path))


@dataclass(frozen=True)
class NoQuestionAttempt:
    """The delivery file has no valid current attempt."""


@dataclass(frozen=True)
class QuestionSendPermitted:
    state: Literal[QuestionSendState.PREPARED, QuestionSendState.READY, QuestionSendState.FAILED]
    attempt: QuestionAttempt | NoQuestionAttempt


@dataclass(frozen=True)
class ResendBlocked:
    reason: str
    attempt: QuestionAttempt | NoQuestionAttempt
    state: Literal[QuestionSendState.UNKNOWN, QuestionSendState.CLAIMED, QuestionSendState.SENDING] = QuestionSendState.UNKNOWN


@dataclass(frozen=True)
class QuestionDeliveryUnknown:
    attempt: QuestionAttempt | NoQuestionAttempt = NoQuestionAttempt()
    state: Literal[QuestionSendState.UNKNOWN] = field(default=QuestionSendState.UNKNOWN, init=False)


@dataclass(frozen=True)
class QuestionDeliveryAccepted:
    state: Literal[QuestionSendState.SENT, QuestionSendState.QUEUED]
    attempt: QuestionAttempt | NoQuestionAttempt


@dataclass(frozen=True)
class QuestionDeliveryFailed:
    attempt: QuestionAttempt
    state: Literal[QuestionSendState.FAILED] = QuestionSendState.FAILED


type QuestionDeliveryView = (QuestionSendPermitted | ResendBlocked | QuestionDeliveryUnknown
                             | QuestionDeliveryAccepted | QuestionDeliveryFailed)


_QUESTION_SENDER_UNVERIFIED = "The server cannot verify the question sender."
_QUESTION_SENDER_ACTIVE = "The previous question sender is still active."


def _legacy(status: DeliveryStatus, page: ReviewPage, saved: SavedQuestionDelivery,
            fields: dict[str, object]) -> QuestionSendState:
    row = saved.source.row
    try:
        failure_fields = delivery_state.read_fields(status.closeout_path(page, row))
    except FileNotFoundError:
        failure_fields = {}
    except (OSError, ValueError):
        failure_fields = None
    return delivery_state.legacy_question_state(
        fields, failure_fields, partial(status.owns_live_claim, page, row), saved.source, saved.recipient,
        saved.matches_message)


def question_delivery_view(status: DeliveryStatus, saved: SavedQuestionDelivery) -> QuestionDeliveryView:
    """Check delivery eligibility under the delivery lock."""
    return _question_delivery_view(status, saved, _question_lock_state)


def published_question_delivery_view(status: DeliveryStatus, saved: SavedQuestionDelivery) -> QuestionDeliveryView:
    """Read the published attempt for display."""
    return _question_delivery_view(status, saved, _published_question_job)


def _question_delivery_view(status: DeliveryStatus, saved: SavedQuestionDelivery,
                            observe_job: Callable[[Path], QuestionJobObservation]) -> QuestionDeliveryView:
    page = saved.page()
    path = status.path(page, saved.source.row)
    lock = observe_job(_question_lock_path(path, path.name))
    record: QuestionAttempt | NoQuestionAttempt = NoQuestionAttempt()
    owner: QuestionSendOwner | NoQuestionSendOwner = NoQuestionSendOwner()
    try:
        fields = delivery_state.read_fields(path)
        try:
            record = delivery_state.decode_question_attempt(fields)
        except QuestionAttemptMissing:
            state = _legacy(status, page, saved, fields)
        else:
            same_question = saved.source.matches_attempt(record.source) and record.recipient_id == saved.recipient
            failed = same_question and record.state is QuestionSendState.FAILED
            matches = saved.matches(record)
            state = record.state if failed or matches else QuestionSendState.UNKNOWN
            if failed and not matches:
                return QuestionDeliveryFailed(record)
            owner = record.owner
            if lock in ("released", "unobserved"):
                lock = observe_job(_question_lock_path(path, record.attempt_id))
            if (lock in ("released", "unobserved") and isinstance(owner, QuestionSendOwner)
                    and owner.job_id != record.attempt_id):
                lock = observe_job(_question_lock_path(path, owner.job_id))
    except (FileNotFoundError, ValueError):
        state = QuestionSendState.UNKNOWN
    except OSError:
        return ResendBlocked("The server cannot read the question delivery record.", record)
    if state in (QuestionSendState.SENT, QuestionSendState.QUEUED):
        return QuestionDeliveryAccepted(state, record)
    if lock == "unreadable":
        return ResendBlocked(_QUESTION_SENDER_UNVERIFIED, record)
    if lock == "held":
        if (state is QuestionSendState.CLAIMED or state is QuestionSendState.SENDING) and isinstance(owner, QuestionSendOwner):
            if _question_owner_matches(owner):
                return ResendBlocked(_QUESTION_SENDER_ACTIVE, record, state)
            return ResendBlocked(_QUESTION_SENDER_UNVERIFIED, record)
        return ResendBlocked(_QUESTION_SENDER_ACTIVE, record)
    if state is QuestionSendState.CLAIMED and isinstance(record, NoQuestionAttempt):
        return ResendBlocked(_QUESTION_SENDER_ACTIVE, record, state)
    if state in (QuestionSendState.CLAIMED, QuestionSendState.READY):
        return QuestionSendPermitted(QuestionSendState.READY, record)
    if state is QuestionSendState.PREPARED or state is QuestionSendState.FAILED:
        return QuestionSendPermitted(state, record)
    return QuestionDeliveryUnknown(record)


def publish_question_attempt(path: Path, record: QuestionAttempt) -> None:
    data = {**asdict(record), "schema": 2, "message_id": record.message_id}
    _ = data.pop("resend_requests", None)
    if isinstance(record.source.keeper, NoSavedListKeeper):
        _ = cast(dict[str, object], data["source"]).pop("keeper")
    if isinstance(record.owner, NoQuestionSendOwner):
        data["owner"] = None
    if isinstance(record.receipt, NoQuestionSendReceipt):
        data["receipt"] = None
    try:
        atomic_file.write_text_atomic(path, json.dumps({"question_attempt": data}) + "\n", new_file_mode=0o600)
    except atomic_file.AtomicDurabilityUnconfirmed:
        if record.state is QuestionSendState.SENDING or read_question_attempt(path) != record:
            raise


class StaleQuestionAttempt(ValueError):
    """The attempt no longer has the record that authorized the next write."""


class ClosedQuestionSource(ValueError):
    """The question is closed, answered, or absent."""


def _require_current_question_attempt(path: Path, expected: QuestionAttempt) -> None:
    try:
        current = read_question_attempt(path)
    except FileNotFoundError as error:
        raise StaleQuestionAttempt("This question delivery job is stale.") from error
    if current != expected:
        raise StaleQuestionAttempt("This question delivery job is stale.")


def advance_question_attempt(path: Path, expected: QuestionAttempt, record: QuestionAttempt) -> None:
    """Replace the expected record only if it has not changed."""
    _require_current_question_attempt(path, expected)
    publish_question_attempt(path, replace(record, revision=expected.revision + 1, resend_requests=()))


def question_envelope(page: ReviewPage, record: QuestionAttempt,
              job: QuestionJob | NoQuestionJob = NO_QUESTION_JOB) -> PageQuestionSend:
    return PageQuestionSend(page, record.source.row, (record.recipient_id,), record.message,
                            record.attempt_id, (record.recipient_id,), job=job)


def claim_question(status: DeliveryStatus, delivery: VerifiedQuestionAttempt,
                   *, lock: IO[str] | None = None) -> PageQuestionSend:
    record = delivery.record
    page = delivery.saved.page()
    path = status.path(page, delivery.saved.source.row)
    lock_path = _question_lock_path(path, record.attempt_id)
    claimed = record
    try:
        start = process_start.process_start(os.getpid())
        boot_id = _boot_id()
        if not isinstance(start, process_start.Started) or not start.start.strip() or not boot_id.strip():
            raise OSError("Cannot read this question sender's process identity.")
        owner = QuestionSendOwner(socket.gethostname(), boot_id, os.getpid(), start.start, record.attempt_id)
        if lock is None:
            acquired = _take_question_attempt_lock(lock_path)
            if acquired is LockResult.BUSY:
                return question_envelope(page, record)
            lock = acquired
        _local_question_jobs[lock_path.resolve()] = lock
        claimed = replace(record, revision=record.revision + 1, state=QuestionSendState.CLAIMED, owner=owner)
        advance_question_attempt(path, record, claimed)
        status.question_jobs.add(lock)
        return question_envelope(page, claimed, QuestionJob(replace(delivery, record=claimed), lock))
    except BaseException as error:
        if lock is not None:
            lock.close()
        if not isinstance(error, Exception):
            raise
        _finish_unstarted_question(path, error, record, claimed)
        return question_envelope(page, record)


def ready_and_claim_question(status: DeliveryStatus, path: Path, record: QuestionAttempt,
                             saved: SavedQuestionDelivery) -> PageQuestionSend:
    _unsent_questions.add(path)
    try:
        delivery = ready_question(path, record, saved)
    except Exception as error:
        _finish_unstarted_question(path, error, record)
        return question_envelope(saved.page(), record)
    return claim_question(status, delivery)


def ready_question(path: Path, record: QuestionAttempt, saved: SavedQuestionDelivery) -> VerifiedQuestionAttempt:
    if not saved.matches(record):
        raise question_record.AnswerRefused("The saved question does not match this delivery.")
    # The alert key uses the attempt ID, so a question that fails again sends no second alert.
    ready = replace(record, revision=record.revision + 1, state=QuestionSendState.READY,
                    owner=NoQuestionSendOwner(), receipt=NoQuestionSendReceipt(), error="", resend_requests=(),
                    earlier_unconfirmed=record.earlier_unconfirmed or record.state in (
                        QuestionSendState.SENDING, QuestionSendState.UNKNOWN))
    advance_question_attempt(path, record, ready)
    return VerifiedQuestionAttempt(ready, saved)


def send_question(recipient: staff.StaffId, message: str, message_id: str) -> tuple[ConsoleWordsOutcome, str]:
    """Pass the saved message ID to the transport."""
    members = staff.snapshot()
    if members.by_id(recipient) is None:
        return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("refused", "No staff record.", "")), "No staff record."
    owner = page_frame.console_owner(members, recipient)
    if isinstance(owner, staff.LegacyOwner):
        return console_words_outcome(f"{STAFF_PREFIX}{owner.row.id}", SENDER, message, message_id, recipient)
    return owned_words_outcome(owner, SENDER, message, message_id)


def _send_result(delivery: VerifiedQuestionAttempt) -> QuestionAttempt:
    record, saved = delivery.record, delivery.saved
    result = replace(record, owner=NoQuestionSendOwner())
    try:
        # A stopped send stays unconfirmed. The question thread sends it again with the same message ID.
        with unrouted_alert.limited_list_sends():
            outcome, error = send_question(saved.recipient, record.message, saved.source.message_id(saved.recipient))
    except Exception as failure:
        return replace(result, state=QuestionSendState.FAILED, error=str(failure))
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        header = outcome.header
        if header.outcome in ("sent", "skipped"):
            return replace(result, state=QuestionSendState.SENT, receipt=QuestionSendReceipt("sent", header.detail))
        if header.outcome == "queued":
            return replace(result, state=QuestionSendState.QUEUED, receipt=QuestionSendReceipt("queued", header.detail))
        if header.outcome in ("failed", "refused", "replaced"):
            return replace(result, state=QuestionSendState.FAILED, error=error)
    return replace(result, state=QuestionSendState.UNKNOWN, error=error)


def _list_question_store(record: QuestionAttempt) -> record_store.NumberedRecords:
    source = record.source
    path = Path(source.path)
    keeper = source.keeper
    if isinstance(keeper, NoSavedListKeeper):
        keeper = _legacy_list_command_keeper(source, record.message.rpartition(_ANSWER_COMMAND_LINE)[2])
    owner = record.recipient_id if isinstance(keeper, NoSavedListKeeper) else keeper
    listing = record_store.NumberedRecords(owner, "list", "L", "list item", ValueError)
    try:
        if listing.path(source.item_id).resolve() == path:
            return listing
        if isinstance(keeper, NoSavedListKeeper):
            return _legacy_list_question_store(listing, source)
    except ValueError as error:
        raise StaleQuestionAttempt("The List question source is unavailable.") from error
    raise StaleQuestionAttempt("The List question source has moved.")


def _legacy_list_command_keeper(source: QuestionSource, command: str) -> staff.StaffId | NoSavedListKeeper:
    prefix = _LIST_ANSWER_PREFIX + shlex.quote(source.item_id)
    suffix = _LIST_ANSWER_SUFFIX.format(question_id=source.question_id)
    if not command.startswith(prefix) or not command.endswith(suffix):
        raise ValueError("The saved List answer command does not match this question.")
    option = command[len(prefix):-len(suffix)]
    if not option:
        return NoSavedListKeeper()
    words = shlex.split(option)
    if len(words) != 2 or option != " --keeper " + shlex.quote(words[1]):
        raise ValueError("The saved List answer command has an invalid keeper.")
    return staff.StaffId(words[1])


def _legacy_list_question_store(listing: record_store.NumberedRecords,
                                source: QuestionSource) -> record_store.NumberedRecords:
    path = Path(source.path)
    folder = path.parent
    if folder.name == listing.collection and folder.parent.parent == record_store.state_root().resolve():
        inferred = replace(listing, owner=staff.StaffId(folder.parent.name))
        if inferred.path(source.item_id).resolve() == path:
            return inferred
    keeper = record_store.list_keeper_row(conf.read_or_repository("console"), staff.snapshot())
    configured = replace(listing, owner=keeper.id)
    if configured.path(source.item_id).resolve() != path:
        raise ValueError("The List question source has moved.")
    return configured


def _saved_list_question(listing: record_store.NumberedRecords,
                         record: QuestionAttempt) -> tuple[dict[str, str], question_record.Question]:
    from scripts.production import the_list
    source = record.source
    path = listing.path(source.item_id)
    if path.resolve() != Path(source.path):
        raise ValueError("The List question source has moved.")
    try:
        _ = path.stat()
    except FileNotFoundError as error:
        raise ClosedQuestionSource("The List question source was removed.") from error
    try:
        fields = listing.read(source.item_id, path=path).fields
    except ValueError as error:
        raise OSError(f"Cannot read the List question source: {error}") from error
    if fields.get("id") != source.item_id:
        raise ValueError("The List question source has a different item ID.")
    conversation = list_exchange.decode_conversation(fields.get("conversation", ""))
    if fields["state"] == "Closed" and (conversation is None or source.question_id not in the_list.waiting_work_questions(
            conversation, list_records.time_value(fields.get("closed", "")))):
        raise ClosedQuestionSource("The List question source is Closed.")
    questions = list_exchange.project_questions(delivery_state.read_list_questions(fields.get("questions", "[]")), conversation)
    if conversation is not None:
        questions = list_exchange.uncancelled_questions(questions, conversation)
    return fields, _verify_open_question(record, questions)


def _open_list_question(listing: record_store.NumberedRecords,
                        record: QuestionAttempt) -> tuple[dict[str, str], question_record.Question]:
    fields, question = _saved_list_question(listing, record)
    if question.recipient_id(listing.owner) != record.recipient_id:
        raise StaleQuestionAttempt("The List question has a different recipient.")
    return fields, question


def _question_back_item(listing: record_store.NumberedRecords, fields: dict[str, str], question_id: str):
    from scripts.production import list_records, the_list

    if "agent_questions" in fields:
        item = list_records.load(listing.owner, fields["id"])
        if any(receipt.question_id == question_id for receipt in the_list.open_questions_back(item)):
            return item
    return None


@contextmanager
def _lock_open_question_source(status: DeliveryStatus, delivery: VerifiedQuestionAttempt
                               ) -> Generator[VerifiedQuestionAttempt, None, None]:
    """Check the saved question before the sender can start."""
    record = delivery.record
    source = record.source
    if source.row.startswith(IMAGE_QUESTION_ROW_PREFIX) and Path(source.path).name == image_store.RECORD:
        with status.locked():
            image = _read_image_question_source(status, record)
            _ = _verify_open_question(record, tuple(question_record.read(question) for question in image.get("questions", [])))
            yield delivery
        return
    if not source.row.startswith("List item "):
        yield delivery
        return
    listing = _list_question_store(record)
    with listing.locked():
        fields, question = _open_list_question(listing, record)
        moved: staff.StaffId | None = None
        if fields.get("owner") != record.recipient_id and not record.earlier_unconfirmed:
            item = _question_back_item(listing, fields, question.question_id)
            if item is not None:
                from scripts.production import the_list

                _require_current_question_attempt(status.path(delivery.saved.page(), source.row), record)
                moved = the_list.move_question_back(listing, item, question.question_id)
        members = staff.snapshot()
        reader = record.recipient_id if moved is None else moved
        if members.completeness is staff.StaffCompleteness.COMPLETE and members.by_id(reader) is None:
            # The reader left the staff, so the item's producer gets the question.
            from scripts.production import list_records, the_list

            _require_current_question_attempt(status.path(delivery.saved.page(), source.row), record)
            item = list_records.load(listing.owner, fields["id"])
            moved = the_list.move_left_question(listing, item, question.question_id, members) or moved
        if moved is not None:
            delivery = VerifiedQuestionAttempt(replace(record, recipient_id=moved),
                                               replace(delivery.saved, recipient=moved, alert_owner=moved))
        yield delivery


def _verify_open_question(record: QuestionAttempt, questions: tuple[question_record.Question, ...]) -> question_record.Question:
    question = next((question for question in questions if question.question_id == record.source.question_id), None)
    if question is None or question.answer is not None:
        raise ClosedQuestionSource("The question is no longer open.")
    if question.words != record.source.words:
        raise ValueError("The saved question has different words.")
    return question


def _question_error(row: str, error: Exception) -> None:
    print(f"review-links question {row}: " + " ".join(str(error).splitlines()), file=sys.stderr)


def _finish_unstarted_question(path: Path, error: Exception,
                               record: QuestionAttempt, *alternatives: QuestionAttempt) -> None:
    """Record a failure before the send. Release the claim of a closed question."""
    closed = isinstance(error, ClosedQuestionSource)
    try:
        current = read_question_attempt(path)
        if current not in (record, *alternatives) or closed and current.state is QuestionSendState.UNKNOWN:
            return
        unconfirmed = not closed and (current.earlier_unconfirmed or current.state is QuestionSendState.UNKNOWN)
        state = QuestionSendState.UNKNOWN if closed or unconfirmed else QuestionSendState.FAILED
        advance_question_attempt(path, current, replace(current, state=state, owner=NoQuestionSendOwner(),
                                                        earlier_unconfirmed=unconfirmed,
                                                        error="" if closed else str(error)))
    except (FileNotFoundError, StaleQuestionAttempt):
        return
    except (OSError, ValueError) as failure:
        _question_error(record.source.row, ValueError(f"{error} (result write failed: {failure})"))
        return
    if not closed:
        print(f"review-links question {record.source.row}: " + " ".join(str(error).splitlines()), file=sys.stderr)


class StudioAlertWriteError(OSError):
    """The team received the alert, but the journal write failed."""


def _alert_question_failure(status: DeliveryStatus, delivery: MessageDelivery, failures: list[DeliveryFailure],
                            *, studio: bool, owner: staff.StaffId | None = None) -> str:
    """Alert the team before the result write can fail."""
    reason = failures[-1].error
    try:
        # The alert has the limit of the question, so one slow alert does not hold the other questions.
        with unrouted_alert.limited_list_sends():
            if studio:
                _ = status.alert_studio_failure(delivery, failures, 1, item_owner=owner, question=True)
            else:
                page = delivery.page
                if isinstance(page, (ReviewMessagePage, UserQuestionPage)):
                    owner = staff.StaffId(page.saved["owner"])
                recipients = review_alert_showrunners(owner) if owner is not None else delivery.alert_recipients
                _ = alert_delivery_failures(failures, 1, source=page.review_list, row=delivery.row,
                                            message=delivery.message, recipients=recipients, attempt=delivery.attempt,
                                            question=True)
    except StudioAlertWriteError as error:
        reason += f" (alert write failed: {error})"
    except Exception as error:
        reason += f" (alert error: {error})"
    return reason


def deliver_page_question(delivery: PageQuestionSend, status: DeliveryStatus) -> DeliveryOutcome:
    """Publish the send marker before calling the transport."""
    job = delivery.job
    if isinstance(job, NoQuestionJob) or not job.start.acquire(blocking=False):
        return DeliveryUnconfirmed()
    path = status.path(delivery.page, delivery.row)
    try:
        sending = replace(job.record, revision=job.record.revision + 1, state=QuestionSendState.SENDING)
        source = sending.source
        try:
            with exclusive(question_record.lock_path(Path(source.path), source.question_id)):
                with status.locked(), _lock_open_question_source(status, job.delivery) as current:
                    if current != job.delivery:
                        sending = replace(sending, recipient_id=current.saved.recipient)
                        delivery = question_envelope(current.saved.page(), sending, job)
                    advance_question_attempt(path, job.record, sending)
                result = _send_result(replace(current, record=sending))
        except StaleQuestionAttempt:
            return DeliveryUnconfirmed()
        except Exception as error:
            with status.locked():
                _finish_unstarted_question(path, error, job.record, sending)
            return DeliveryUnconfirmed()
        failed = result.state is QuestionSendState.FAILED
        studio = delivery.row.startswith("List item ")
        reason = result.error
        if failed:
            reason = _alert_question_failure(status, delivery, [DeliveryFailure(result.recipient_id, reason)],
                                             studio=studio, owner=current.saved.alert_owner)
        try:
            with status.locked():
                advance_question_attempt(path, sending, result)
                if studio and result.state in (QuestionSendState.SENT, QuestionSendState.QUEUED):
                    status.record_result_locked(delivery, NO_FAILED_DELIVERY)
        except StaleQuestionAttempt:
            if not failed:
                return DeliveryUnconfirmed()
        except (OSError, ValueError) as error:
            if not failed:
                _question_error(delivery.row, error)
                raise
            reason += f" (result write failed: {error})"
        if failed:
            print(f"review-links question {delivery.row}: " + " ".join(reason.splitlines()), file=sys.stderr)
        if result.state in (QuestionSendState.SENT, QuestionSendState.QUEUED):
            _unsent_questions.discard(path)
        if result.state is QuestionSendState.SENT:
            return DeliveryConfirmed()
        if failed:
            return FailedDelivery(delivery.attempt, delivery.page.review_list, delivery.row, result.error)
        return DeliveryUnconfirmed()
    except StaleQuestionAttempt:
        return DeliveryUnconfirmed()
    finally:
        _ = job.release()
        status.question_jobs.discard(job.lock)


def _read_image_question_source(status: DeliveryStatus, record: QuestionAttempt) -> image_store.ImageRecord:
    source = record.source
    if not image_store.IDENTITY.fullmatch(source.item_id):
        raise ValueError("The Images question source has an invalid item ID.")
    folder = status.root / image_store.IMAGES_FOLDER / source.item_id
    if (folder / image_store.RECORD).resolve() != Path(source.path):
        raise ValueError("The Images question source has moved.")
    if image_store.is_removed(folder):
        raise ClosedQuestionSource("The image was removed.")
    try:
        image = image_store.read_record(folder)
    except FileNotFoundError as error:
        raise ClosedQuestionSource("The image was removed.") from error
    if image["owner"] != record.recipient_id or image["id"] != source.item_id:
        raise ValueError("The Images question source has a different recipient or item ID.")
    return image


def _follow_moved_question(path: Path, record: QuestionAttempt) -> QuestionAttempt:
    """Finish a move that stopped after the List save: the first reader left, and the List names the new reader."""
    if not record.source.row.startswith("List item "):
        return record
    members = staff.snapshot()
    if members.completeness is not staff.StaffCompleteness.COMPLETE or members.by_id(record.recipient_id) is not None:
        return record
    listing = _list_question_store(record)
    with listing.locked():
        reader = _saved_list_question(listing, record)[1].recipient_id(listing.owner)
    if reader == record.recipient_id:
        return record
    advance_question_attempt(path, record, replace(record, recipient_id=reader))
    return read_question_attempt(path)


def recover_page_question(status: DeliveryStatus, path: Path, record: QuestionAttempt) -> None:
    """Send a question until its recipient has it. The saved message ID prevents a second copy."""
    if record.state in (QuestionSendState.SENT, QuestionSendState.QUEUED):
        _unsent_questions.discard(path)
        return
    source = record.source
    source_path = Path(source.path)
    page = ReviewPage(source_path, source_path.parent, (source.row,), "")
    if status.path(page, source.row) != path:
        return
    _unsent_questions.add(path)
    try:
        with status.locked():
            with ExitStack() as locks:
                if _take_question_recovery_locks(locks, path, record) is LockResult.BUSY:
                    return
                record = _follow_moved_question(path, _repair_question_job_id(path, record))
            saved = _unsent_question_source(status, record, source_path)
            if saved is None:
                _unsent_questions.discard(path)
                return
            if not saved.matches(record):
                raise ValueError("The saved question does not match this delivery.")
            delivery = ready_and_claim_question(status, path, record, saved)
    except StaleQuestionAttempt:
        return
    except OSError as error:
        _question_error(source.row, error)
        return
    except Exception as error:
        # The question is closed, or its saved words changed. A later send cannot repair it.
        _unsent_questions.discard(path)
        with status.locked():
            _finish_unstarted_question(path, error, record)
        return
    _ = deliver_page_question(delivery, status)


def has_unsent_questions(status: DeliveryStatus) -> bool:
    return bool(status.unsent_review_questions) or any(
        path.is_relative_to(status.root) for path in tuple(_unsent_questions))


def resend_questions(status: DeliveryStatus, *, stopping: Callable[[], bool] = lambda: False) -> None:
    """Send each question that its recipient does not have yet."""
    for delivery in status.take_unsent_questions():
        if stopping():
            return
        try:
            deliver_unsent_review_question(delivery, status)
        except (OSError, ValueError) as error:
            _question_error(delivery.row, error)
            status.keep_unsent_question(delivery)
    for path in tuple(_unsent_questions):
        if not path.is_relative_to(status.root):
            continue
        if stopping():
            return
        try:
            recover_page_question(status, path, _decode_question_for_recovery(delivery_state.read_fields(path)))
        except FileNotFoundError:
            _unsent_questions.discard(path)
        except (OSError, ValueError) as error:
            print(f"review-links question {path.name}: {error}", file=sys.stderr)


def _decode_question_for_recovery(fields: dict[str, object]) -> QuestionAttempt:
    """Use the saved attempt ID when the job ID is damaged."""
    try:
        return delivery_state.decode_question_attempt(fields)
    except ValueError:
        data = fields.get("question_attempt")
        if not isinstance(data, dict):
            raise
        attempt = cast(dict[str, object], data)
        owner = attempt.get("owner")
        if not isinstance(owner, dict):
            raise
        return delivery_state.decode_question_attempt({"question_attempt": {
            **attempt, "owner": {**cast(dict[str, object], owner), "job_id": attempt.get("attempt_id")}}})


def _repair_question_job_id(path: Path, expected: QuestionAttempt) -> QuestionAttempt:
    """Repair the current record while recovery holds the attempt lock."""
    fields = delivery_state.read_fields(path)
    try:
        current = delivery_state.decode_question_attempt(fields)
    except ValueError:
        if _decode_question_for_recovery(fields) != expected:
            raise StaleQuestionAttempt("This question delivery job is stale.") from None
        unconfirmed = expected.earlier_unconfirmed or expected.state is QuestionSendState.SENDING
        repaired = replace(expected, revision=expected.revision + 1, owner=NoQuestionSendOwner(),
                           state=QuestionSendState.UNKNOWN if unconfirmed else QuestionSendState.READY,
                           earlier_unconfirmed=unconfirmed, resend_requests=())
        publish_question_attempt(path, repaired)
        return repaired
    if current != expected:
        raise StaleQuestionAttempt("This question delivery job is stale.")
    return current


def _unsent_question_source(status: DeliveryStatus, record: QuestionAttempt,
                            source_path: Path) -> SavedQuestionDelivery | None:
    source = record.source
    if (source.row == f"{IMAGE_QUESTION_ROW_PREFIX}{source.item_id}/{source.question_id}"
            and source_path.name == image_store.RECORD):
        with status.locked():
            image = _read_image_question_source(status, record)
            questions = tuple(question_record.read(question) for question in image.get("questions", []))
            question = _verify_open_question(record, questions)
            saved = image_question_target(source_path, image).saved(question)
            return saved
    elif source.row == f"List item {source.item_id.removeprefix('L')}/{source.question_id}":
        listing = _list_question_store(record)
        with status.locked(), listing.locked():
            fields, question = _open_list_question(listing, record)
            number = int(fields["number"])
            alert_owner = staff.StaffId(fields["owner"])
            if isinstance(source.keeper, NoSavedListKeeper):
                if source.row != f"List item {number}/{question.question_id}":
                    raise ValueError("The saved List question has a different row.")
                command = record.message.rpartition(_ANSWER_COMMAND_LINE)[2]
                saved = SavedQuestionDelivery(source, record.recipient_id, fields["title"], command, alert_owner)
            else:
                target = list_question_target(source_path, fields["id"], number, fields["title"],
                                              record.recipient_id, keeper=listing.owner, alert_owner=alert_owner)
                saved = target.saved(question)
            return saved
    return None


def stored_intent(intent: DeliveryIntent) -> StoredDeliveryIntent:
    return {"attempt": intent.attempt, "state": "pending", "recipients": list(intent.recipients)}


@dataclass(frozen=True)
class AttemptOwnership:
    """Own an attempt from its claim until its delivery ends."""

    row_file: Path
    state: Literal["claimed", "sending"]
    request_thread: threading.Thread = field(default_factory=threading.current_thread)


def change_row(row: str) -> bool:
    return bool(re.fullmatch(r"C\d+", row) or
                ((item_changes.native(row) or re.fullmatch(r"[AD]\d+", row)) and item_changes.moved()))


def save_change_slots(path: Path, row: str, fields: StoredDeliverySlots) -> None:
    """Save the change event and the exchange together on the item."""
    change_move = item_changes.mapping()

    def edit(item: list_records.ListItem, key: str) -> list_records.ListItem:
        data: dict[str, object] = dict(fields)
        details = cast(new_records.ChangeDetails, item.record_details[key]).copy()
        saved = change_move.details(path, {}, data)
        validation: new_records.ChangeValidation = saved.get("validation", {})
        current = validation.get("attempt")
        previous = details.get("validation")
        if previous and (attempt := previous.get("attempt")):
            if current and current != attempt:
                history = {entry.get("attempt"): entry for entry in details.get("earlier_validations", [])}
                history[attempt] = previous
                prior = history.pop(current, {})
                details["earlier_validations"] = list(history.values())
                validation = {**prior, **validation}
            else:
                validation = {**previous, **validation}
                if not current:
                    validation["completed_validation"] = attempt
        elif previous and not current:
            validation = {**previous, **validation}
        if "waiting_why" not in fields:
            _ = validation.pop("waiting_why", None)
        if validation:
            details["validation"] = validation
        elif previous:
            _ = details.pop("validation", None)
        if tags := saved.get("feedback_ids"):
            details["feedback_ids"] = list(dict.fromkeys([*details.get("feedback_ids", []), *tags]))
        item = replace(item, record_details={**item.record_details, key: details})
        cells = item_changes.cells(item, key)
        log = review_events.decode(cells.get("Review log", ""))
        prompts: dict[str, str] = {}
        if current and validation.get("state") == "pending":
            prompts[current] = validation_request_words(validation.get("feedback", ""))
        question = fields.get("question")
        active = "question:" + question["question_id"] if question else ""
        item = replace(item, filed_exchanges=tuple(
            replace(pair, answer=list_exchange.QuestionWithoutAnswer.CLOSED)
            if pair.source_key == key and pair.exchange_id != active and pair.answer is list_exchange.QuestionWithoutAnswer.OPEN
            else pair for pair in item.filed_exchanges))
        if question and question.get("delivery"):
            prompts[question["question_id"]] = question.get("kind", "question") + ": " + question["text"]
        for request, words in prompts.items():
            if not any(event.feedback_request_id == request for event in log):
                event = review_events.ReviewLog(datetime.now(user_zone()), "nate", words, request)
                item = replace(item, log=(*item.log, change_move.event(key, event)))
                log = (*log, event)
        if not question:
            return change_move.conversation(item, ())
        tag = question["question_id"]
        events = tuple(event for event in log if event.feedback_request_id in (tag, answer_log_id(tag)))
        pairs = change_move.exchanges(key, path, cells, data, events, item, staff.snapshot())
        if not question.get("delivery"):
            # Only a send opens a closed exchange again.
            closed = {pair.exchange_id for pair in item.filed_exchanges
                      if pair.source_key == key and pair.answer is list_exchange.QuestionWithoutAnswer.CLOSED}
            pairs = tuple(pair for pair in pairs
                          if pair.exchange_id not in closed or pair.answer is not list_exchange.QuestionWithoutAnswer.OPEN)
        return change_move.conversation(item, pairs)

    with item_changes.named((item_changes.row_key(path, row),)):
        item_changes.edit_change(path, row, edit)


class DeliveryStatus:
    """Own delivery intents and serialize conditional attempt updates."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.request_attempts: dict[str, AttemptOwnership] = {}
        self._attempt_lock: threading.RLock = threading.RLock()
        self.question_jobs: WeakSet[IO[str]] = WeakSet()
        self.startup_recovery_pending: threading.Event = threading.Event()
        self.deferred_studio_notices: dict[Path, MessageDelivery] = {}
        self.unsent_review_questions: dict[Path, MessageDelivery] = {}
        self.claimed_messages: set[Path] = set()
        self.receipts_scanned: bool = False
        self.first_messages: set[Path] = set()
        self.retry_first_scan: bool = False
        self.delivery_errors: set[tuple[Path, str]] = set()
        self.deferred_alerts: set[Path] = set()
        self.sending_alerts: set[Path] = set()
        self.deferred_delivery_lock: threading.Lock = threading.Lock()

    def report_delivery_error(self, path: Path, error: Exception, *, label: str = "") -> None:
        with self.deferred_delivery_lock:
            key = path, str(error)
            if key in self.delivery_errors:
                return
            self.delivery_errors.add(key)
        print(f"{label or 'review-links recovery ' + path.name}: {error}", file=sys.stderr)

    def keep_first_message(self, path: Path) -> None:
        with self.deferred_delivery_lock:
            self.first_messages.add(path)

    def has_first_messages(self) -> bool:
        with self.deferred_delivery_lock:
            return self.retry_first_scan or bool(self.first_messages or self.claimed_messages)

    def has_deferred_studio_notices(self) -> bool:
        with self.deferred_delivery_lock:
            return bool(self.deferred_studio_notices)

    def defer_studio_notice(self, path: Path, delivery: MessageDelivery) -> None:
        if not isinstance(delivery.page, UserQuestionPage) or delivery.page.saved.get("kind") == "question":
            return
        with self.deferred_delivery_lock:
            self.deferred_studio_notices[path] = delivery

    def take_deferred_studio_notices(self) -> dict[Path, MessageDelivery]:
        with self.deferred_delivery_lock:
            deliveries = self.deferred_studio_notices
            self.deferred_studio_notices = {}
        return deliveries

    def keep_unsent_question(self, delivery: MessageDelivery) -> None:
        """Keep a Review question for the next resend. Its saved intent keeps it across a restart."""
        # The resend can start at once, and it skips a question that a claim still owns.
        self.release_owned_claims((delivery.attempt,))
        with self.deferred_delivery_lock:
            self.unsent_review_questions[self.path(delivery.page, delivery.row)] = delivery

    def take_unsent_questions(self) -> tuple[MessageDelivery, ...]:
        with self.deferred_delivery_lock:
            deliveries, self.unsent_review_questions = self.unsent_review_questions, {}
        return tuple(deliveries.values())

    def has_deferred_alerts(self) -> bool:
        with self.deferred_delivery_lock:
            return bool(self.deferred_alerts)

    def recover_deferred_alerts(self, *, stopping: Callable[[], bool] = lambda: False) -> None:
        with self.deferred_delivery_lock:
            paths, self.deferred_alerts = self.deferred_alerts, set()
        for path in paths:
            if stopping():
                return
            self.send_pending_alerts(path, stopping=stopping)

    def read_view(self) -> DeliveryReadView:
        return DeliveryReadView(self, frozenset(self.root.glob(DELIVERY_PREFIX + "*")))

    @contextmanager
    def locked(self) -> Generator[None, None, None]:
        # Acquire the delivery lock before the question owner lock, then the Studio List lock.
        self.root.mkdir(parents=True, exist_ok=True)
        with change_review.review_delivery_lock(self.root), self._attempt_lock:
            yield

    def path(self, page: ReviewPage, row: str) -> Path:
        return change_routing.delivery_path(self.root, page.review_list, row)

    def discard_studio_delivery(self, page: ReviewPage, row: str) -> None:
        path = self.path(page, row)
        if isinstance(page, UserQuestionPage) and _is_studio_refusal_answer(page, row):
            with refusal_answer_index.track(path, page.review_list):
                path.unlink(missing_ok=True)
                try:
                    atomic_file.sync_folder(path.parent)
                except OSError as error:
                    print(f"review-links refusal answer delivery {row}: {error}", file=sys.stderr)
        else:
            path.unlink(missing_ok=True)

    def previous_submission_source(self, request: str, current: Path) -> Path:
        """Find a delivery saved before moves retained their original paths."""
        for path in self.read_view().paths:
            try:
                fields = delivery_state.read_fields(path)
            except (OSError, ValueError):
                continue
            saved = fields.get("review_message")
            if not isinstance(saved, dict):
                continue
            record = cast(dict[str, object], saved)
            source = record.get("source")
            if record.get("submission_request") == request and isinstance(source, str):
                original = Path(source)
                if change_routing.delivery_path(self.root, original, request) == path:
                    return original
        return current

    def owns_live_claim(self, page: ReviewPage, row: str, attempt: str) -> bool:
        owner = self.request_attempts.get(attempt)
        return owner is not None and owner.row_file == self.path(page, row) and owner.request_thread.is_alive()

    def release_owned_claims(self, attempts: tuple[str, ...]) -> None:
        """Release the current thread's claims even if the file lock fails."""
        if not attempts:
            return
        thread = threading.current_thread()
        with self._attempt_lock:
            for attempt in attempts:
                owner = self.request_attempts.get(attempt)
                if owner is not None and owner.request_thread is thread:
                    del self.request_attempts[attempt]

    def _image_question_message(self, page: ReviewPage, row: str) -> dict[str, object]:
        try:
            value = cast(object, json.loads(self.path(page, row).read_text(encoding="utf-8")))
        except (FileNotFoundError, ValueError):
            return {}
        if isinstance(value, dict):
            saved = cast(dict[str, object], value).get("review_message")
            if isinstance(saved, dict):
                return cast(dict[str, object], saved)
        return {}

    def image_question_dispatch(self, page: ReviewPage, row: str) -> ImageQuestionDispatch | NoImageQuestionDispatch:
        dispatch = self._image_question_message(page, row).get("image_question_dispatch")
        if isinstance(dispatch, dict):
            fields = cast(dict[str, object], dispatch)
            attempt, state = fields.get("attempt"), fields.get("state")
            if isinstance(attempt, str) and state in ("started", "started_after_unconfirmed", "accepted"):
                return {"attempt": attempt, "state": state}
        return NoImageQuestionDispatch()

    def closeout_path(self, page: ReviewPage, row: str) -> Path:
        return refusal_answer_index.closeout_path(self.path(page, row))

    def review_save_receipt(self, page: ReviewPage, row: str, intent: DeliveryIntent | None = None) -> Path:
        name = self.path(page, row).name.removeprefix(DELIVERY_PREFIX)
        if intent is not None and intent.kind == "question":
            name += "-" + hashlib.sha256(intent.attempt.encode()).hexdigest()
        return self.root / (".review-link-saved-" + name)

    def mark_review_saved(self, page: ReviewMessagePage | UserQuestionPage, row: str, slots: DeliverySlots,
                          intent: DeliveryIntent, *, saved_ask: SavedNativeAsk | None = None) -> None:
        """Keep proof of a saved action while the caller holds the delivery lock."""
        if isinstance(page, UserQuestionPage) and page.saved.get("kind") == "question" and "scoped_reply" not in page.saved:
            question = slots.question
            if isinstance(question, NoQuestion):
                question = OpenQuestion(page.saved.get("question_id", ""), page.saved.get("question_text", ""), NoDelivery())
            if isinstance(question, OpenQuestion) and (ask := saved_ask or saved_native_ask(page, question)) is not None:
                page.saved["review_ask"] = ask.reference(question.question_id)
                page.saved["question_text"] = ask.text
                slots = replace(slots, question=replace(question, text=ask.text))
        try:
            self.write_slots(page, row, slots)
        except Exception as error:
            print(f"review-links delivery save mark {row}: {error}", file=sys.stderr)
            self.write_save_receipt(page, row, intent)

    def write_save_receipt(self, page: ReviewPage, row: str, intent: DeliveryIntent) -> None:
        try:
            reference = page.saved.get("review_ask", "") if isinstance(page, UserQuestionPage) else ""
            receipt = intent.attempt + "\n" + (reference + "\n" if reference else "")
            atomic_file.write_text_atomic(self.review_save_receipt(page, row, intent), receipt,
                                          new_file_mode=0o600)
        except OSError as failure:
            print(f"review-links delivery save receipt {row}: {failure}", file=sys.stderr)

    def has_review_save_receipt(self, page: ReviewPage, row: str, intent: DeliveryIntent | NoDelivery) -> bool:
        """Check that the receipt confirms this delivery attempt."""
        confirmed, _ = self.read_review_save_receipt(page, row, intent)
        return confirmed

    def read_review_save_receipt(self, page: ReviewPage, row: str, intent: DeliveryIntent | NoDelivery) -> tuple[bool, str]:
        if not isinstance(intent, DeliveryIntent):
            return False, ""
        try:
            receipt = self.review_save_receipt(page, row, intent).read_text(encoding="utf-8")
        except FileNotFoundError:
            return False, ""
        attempt, _, reference = receipt.partition("\n")
        return (True, reference.strip()) if attempt.strip() == intent.attempt else (False, "")

    def review_save_state(self, page: ReviewMessagePage, row: str, intent: DeliveryIntent) -> ReviewMessageSaveState:
        """Check the receipt or the delivery key in the native Mark read log."""
        if page.saved["saved"] or self.has_review_save_receipt(page, row, intent):
            return ReviewMessageSaveState.SAVED
        feedback = page.saved.get("action_feedback")
        proof = feedback.get("mark_read") if feedback is not None else None
        prefix = feedback_row("", intent.attempt)
        if row.startswith(prefix) and item_changes.moved():
            key = row.removeprefix(prefix)
            with item_changes.named((key,)):
                holder = item_changes.holder(key)
            if holder is not item_changes.NoChangeHolder.ABSENT:
                events = review_events.decode(item_changes.cells(holder.item, key).get("Review log", ""))
                if any(event.feedback_request_id == intent.attempt for event in events):
                    return ReviewMessageSaveState.SAVED
            return ReviewMessageSaveState.NOT_SAVED
        if proof is None:
            return ReviewMessageSaveState.UNKNOWN
        try:
            record = investigation.read_review_record(Path(proof["path"]))
        except FileNotFoundError:
            return ReviewMessageSaveState.NOT_SAVED
        key = review_delivery_key(page.review_list, row, intent.attempt)
        if record.state is investigation.InvestigationState.READ and any(
                event.feedback_request_id == key for event in record.log):
            return ReviewMessageSaveState.SAVED
        return ReviewMessageSaveState.NOT_SAVED

    def failed_delivery(self, page: ReviewPage, row: str) -> FailedDelivery | NoFailedDelivery:
        """Read a failure unless an earlier send may have reached the owner."""
        failed = delivery_state.decode_delivery_failure(self.closeout_fields(page, row))
        if isinstance(failed, NoFailedDelivery):
            return failed
        dispatch = self.image_question_dispatch(page, row)
        if not isinstance(dispatch, NoImageQuestionDispatch) and (
                dispatch["state"] != "started" or dispatch["attempt"] != failed.attempt):
            return NoFailedDelivery()
        return failed

    def closeout_fields(self, page: ReviewPage, row: str) -> StoredDeliveryCloseout:
        try:
            return cast(StoredDeliveryCloseout, json.loads(self.closeout_path(page, row).read_text(encoding="utf-8")))
        except FileNotFoundError:
            return {"review_list": str(page.review_list.resolve()), "row": row, "messages": []}

    @staticmethod
    def write_closeout(path: Path, fields: StoredDeliveryCloseout) -> None:
        question = Path(fields["review_list"])
        row = fields["row"]
        track = (refusal_answer_index.track(refusal_answer_index.delivery_path(path), question)
                 if refusal_answer_index.question_path(question) and "/Studio/" in row else nullcontext())
        with track:
            atomic_file.write_bytes_atomic(path, (json.dumps(fields) + "\n").encode("utf-8"), mode=0o600)

    def start_review_dispatch_locked(self, delivery: MessageDelivery, slots: DeliverySlots,
                                     intent: DeliveryIntent, *, question: bool = False) -> bool:
        """Save the attempt before sending. Finish an attempt that already has a result."""
        page, row = delivery.page, delivery.row
        fields = self.closeout_fields(page, row)
        if question:
            dispatch = fields.get("question_dispatch")
            has_receipt = intent.kind == "question" and self.has_review_save_receipt(page, row, intent)
            if has_receipt or (dispatch is not None and dispatch["attempt"] == intent.attempt
                               and dispatch["state"] in ("finished", "unknown")):
                self.finish_intent_locked(delivery, slots, intent)
                return False
            # A started or failed send goes again with the same key, so the recipient gets one copy.
            started: StoredDeliveryCloseout = {**fields, "question_dispatch": {
                "attempt": intent.attempt, "state": "started"}}
            self.save_dispatch_start(page, row, fields, started)
            return True
        dispatch = fields.get("review_dispatch")
        if dispatch is not None and dispatch["attempt"] == intent.attempt:
            if answered_submission_notice(page):
                # An answered item never sends its new-item notice again (List 2985).
                self.record_result_locked(delivery, NoFailedDelivery())
                self.finish_intent_locked(delivery, slots, intent)
                return False
            if dispatch.get("held"):
                # The sender keeps a copy of this key (I508). It sends no other copy; the staff receipt finishes it.
                recipients = dispatch.get("held_recipients", list(delivery.recipients))
                if recipients and all(staff.delivery_recorded(recipient, review_delivery_key(
                        page.review_list, row, intent.attempt)) for recipient in recipients):
                    self.record_result_locked(delivery, NoFailedDelivery())
                    self.finish_intent_locked(delivery, slots, intent)
                return False
            if dispatch["state"] == "started" and dispatch.get("keyed"):
                return True
            if dispatch["state"] != "finished":
                print(f"review-links delivery {row}: send result unknown for attempt {intent.attempt}; message kept",
                      file=sys.stderr)
                return False
            failed = fields.get("failed_delivery")
            if not (isinstance(page, ReviewMessagePage) and page.needs_confirmation()
                    and failed is not None and failed["attempt"] == intent.attempt and not relay_failed(failed["last_error"])):
                self.finish_intent_locked(delivery, slots, intent)
                return False
        review_started: StoredDeliveryCloseout = {**fields, "review_dispatch": {
            "attempt": intent.attempt, "state": "started", "keyed": True}}
        self.save_dispatch_start(page, row, fields, review_started)
        return True

    def mark_review_held(self, delivery: MessageDelivery) -> None:
        """Save that the sender keeps the words of this attempt, so no later call sends another copy (I508)."""
        with self.locked():
            fields = self.closeout_fields(delivery.page, delivery.row)
            dispatch = fields.get("review_dispatch")
            if dispatch is None or dispatch["attempt"] != delivery.attempt or dispatch.get("held"):
                return
            path = self.closeout_path(delivery.page, delivery.row)
            dispatch["held"] = True
            dispatch["held_at"] = time.time()
            dispatch["held_recipients"] = list(delivery.recipients)
            self.write_closeout(path, fields)
            watch = cast(Callable[[Path], None], import_module("scripts.review_links.receipt_alert").watch_dispatch)
            watch(path)

    def save_dispatch_start(self, page: ReviewPage, row: str, previous: StoredDeliveryCloseout,
                            started: StoredDeliveryCloseout) -> None:
        path = self.closeout_path(page, row)
        try:
            self.write_closeout(path, started)
        except atomic_file.AtomicDurabilityUnconfirmed:
            # Restore the previous state. The sender has not run.
            self.write_closeout(path, previous)
            raise

    def record_result_locked(self, delivery: MessageDelivery, result: FailedDelivery | NoFailedDelivery,
                             alerts: tuple[SavedReviewAlert, ...] = (), *, question_relayed: bool = False,
                             question_id: str = "") -> None:
        """Keep alert history and the delivery result while the caller holds the delivery lock."""
        path = self.closeout_path(delivery.page, delivery.row)
        fields = self.closeout_fields(delivery.page, delivery.row)
        dispatch = fields.get("review_dispatch")
        if dispatch is not None and dispatch["attempt"] == delivery.attempt:
            dispatch["state"] = "finished"
        question = fields.get("question_dispatch")
        if question_id or (question is not None and question["attempt"] == delivery.attempt):
            state = "failed" if isinstance(result, FailedDelivery) and not question_relayed else "finished"
            updated: StoredQuestionDispatch = {"attempt": delivery.attempt, "state": state}
            if question_id:
                updated["question_id"] = question_id
            if isinstance(result, FailedDelivery):
                updated["error"] = result.last_error
            fields["question_dispatch"] = updated
        if alerts:
            pending = fields.setdefault("pending_alerts", [])
            keys = {saved_alert_key(alert) for alert in pending if "failed_recipient" not in alert}
            pending.extend(alert for alert in alerts if saved_alert_key(alert) not in keys)
        if isinstance(result, FailedDelivery):
            failure: StoredFailedDelivery = {"attempt": result.attempt, "review_list": str(result.review_list.resolve()),
                                             "row": result.row, "last_error": result.last_error}
            if result.change_verdict:
                failure["change_verdict"] = True
            fields["failed_delivery"] = failure
        else:
            _ = fields.pop("failed_delivery", None)
            if not fields["messages"] and dispatch is None and question is None and not fields.get("pending_alerts"):
                page, row = delivery.page, delivery.row
                track = (refusal_answer_index.track(self.path(page, row), page.review_list)
                         if isinstance(page, UserQuestionPage) and _is_studio_refusal_answer(page, row) else nullcontext())
                with track:
                    path.unlink(missing_ok=True)
                return
        self.write_closeout(path, fields)

    def record_studio_failure_locked(self, delivery: MessageDelivery, failures: list[DeliveryFailure],
                                     tries: int, *, message: str, item_owner: staff.StaffId | None = None,
                                     question: bool = False, title: str = "Change review delivery needs attention") -> None:
        """Record one alert per attempt and keep the message ready to retry."""
        page, row = delivery.page, delivery.row
        fields = self.closeout_fields(page, row)
        if fields.get("studio_alert_attempt") == delivery.attempt:
            return
        fields["studio_alert_attempt"] = delivery.attempt
        fields["studio_alert_recipients"] = []
        fields["failed_delivery"] = {"attempt": delivery.attempt, "review_list": str(page.review_list.resolve()),
                                     "row": row, "last_error": failures[-1].error}
        alerts = fields.setdefault("pending_alerts", [])
        keys = {alert["key"] for alert in alerts if "failed_recipient" in alert}
        alerts.extend(alert for alert in studio_failure_alerts(delivery, failures, tries, message, item_owner, title, question=question)
                      if alert["key"] not in keys)
        self.write_closeout(self.closeout_path(page, row), fields)

    def alert_studio_failure(self, delivery: MessageDelivery, failures: list[DeliveryFailure], tries: int, *,
                             item_owner: staff.StaffId | None = None, question: bool = False,
                             title: str = "Change review delivery needs attention") -> tuple[staff.StaffId, ...]:
        message = delivery.message
        if question:
            # The owner can close the question during the send.
            try:
                message = studio_question_message(delivery, self)
            except (OSError, ValueError):
                # Keep the alert. The sender checks the command again before delivery.
                pass
        try:
            with self.locked():
                self.record_studio_failure_locked(delivery, failures, tries, message=message,
                                                  item_owner=item_owner, title=title, question=question)
        except (OSError, ValueError) as error:
            # A question has no later delivery pass. Use the same alert key if the journal fails.
            if question:
                reached = 0
                for alert in studio_failure_alerts(delivery, failures, tries, message, item_owner, title, question=True):
                    for route in studio_alert_targets(alert):
                        try:
                            outcome = send_to_staff(route.staff_id, SENDER, route.message(alert["message"]),
                                                    key=alert["key"], purpose="alert")
                        except SEND_ERRORS:
                            continue
                        if not isinstance(outcome, DeliveryUnconfirmed):
                            reached += 1
                            break
                if reached and reached == len(failures):
                    raise StudioAlertWriteError(str(error)) from error
            raise
        self.send_pending_alerts(self.closeout_path(delivery.page, delivery.row))
        fields = self.closeout_fields(delivery.page, delivery.row)
        if fields.get("pending_alerts"):
            return ()
        return tuple(fields.get("studio_alert_recipients", []))

    def send_pending_alerts(self, path: Path, *, stopping: Callable[[], bool] = lambda: False) -> None:
        """Keep each alert until the sender confirms its result."""
        if session_send.refuses_on_record_copy():
            return
        with self.deferred_delivery_lock:
            if path in self.sending_alerts:
                self.deferred_alerts.add(path)
                return
            self.sending_alerts.add(path)
            self.deferred_alerts.discard(path)
        retry = False
        try:
            saved = cast(StoredDeliveryCloseout, stored_record(path))
            for alert in saved.get("pending_alerts", []):
                if stopping():
                    return
                message = alert["message"]
                if "failed_recipient" in alert:
                    try:
                        recipients = studio_alert_targets(alert)
                    except (OSError, ValueError) as error:
                        print(f"review-links delivery alert {path.name}: {error}", file=sys.stderr)
                        recipients = ()
                    if not recipients:
                        self.journal_unrouted_studio_alert(path, alert)
                        retry = True
                        continue
                    try:
                        message = current_studio_alert_message(message, Path(saved["review_list"]))
                    except OSError as error:
                        print(f"review-links delivery alert {path.name}: {error}", file=sys.stderr)
                        retry = True
                        continue
                    studio = True
                elif "duty" in alert:
                    try:
                        route = duty_alert.recipient(duty_alert.parse("duty", alert["duty"]))
                    except (OSError, ValueError) as error:
                        print(f"review-links delivery alert {path.name}: {error}", file=sys.stderr)
                        retry = True
                        continue
                    recipients = (route,) if alert_route_allowed(route, alert.get("excluded_recipient")) else ()
                    studio = False
                else:
                    recipients = (alert["recipient"],)
                    studio = False
                reached: list[staff.StaffId] = []
                retry_alert = True
                for target in recipients:
                    route = alert_recipient(target)
                    recipient = route.staff_id
                    try:
                        outcome = send_to_staff(recipient, SENDER, route.message(message), key=alert.get("key", ""),
                                                purpose="alert")
                    except SEND_ERRORS as error:
                        print(f"review-links delivery alert {path.name}: {error}", file=sys.stderr)
                        if studio:
                            continue
                        if isinstance(error, FinalSendFailure):
                            if alert.get("retry_on_restart"):
                                retry_alert = False
                            else:
                                reached.append(recipient)
                        break
                    if isinstance(outcome, DeliveryUnconfirmed):
                        if studio:
                            continue
                        break
                    reached.append(recipient)
                    break
                if not reached:
                    retry = retry or retry_alert
                    continue
                with self.locked():
                    fields = cast(StoredDeliveryCloseout, stored_record(path))
                    alerts = fields.get("pending_alerts", [])
                    if alert in alerts:
                        alerts.remove(alert)
                        if studio:
                            fields.setdefault("studio_alert_recipients", []).extend(reached)
                        self.write_closeout(path, fields)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            retry = retry or isinstance(error, OSError)
            print(f"review-links delivery alert {path.name}: {error}", file=sys.stderr)
        finally:
            with self.deferred_delivery_lock:
                self.sending_alerts.remove(path)
                if retry:
                    self.deferred_alerts.add(path)

    def journal_unrouted_studio_alert(self, path: Path, alert: PendingStudioAlert) -> None:
        """Record an unrouted case in the Review service journal."""
        if alert.get("journaled"):
            return
        with self.locked():
            fields = cast(StoredDeliveryCloseout, stored_record(path))
            alerts = fields.get("pending_alerts", [])
            if alert in alerts:
                print(f"review-links Studio delivery alert with no team route {alert['key']}: "
                      + json.dumps(alert["message"], ensure_ascii=False), file=sys.stderr, flush=True)
                alerts[alerts.index(alert)] = {**alert, "journaled": True}
                self.write_closeout(path, fields)

    def notify_closeout_failure(self, page: ReviewPage, row: str, message: str,
                                recipients: tuple[staff.StaffId, ...]) -> None:
        """Send each row's failure once, including across server restarts."""
        if not recipients:
            return
        path = self.closeout_path(page, row)
        with self.locked():
            sent = self.closeout_fields(page, row)
            if message in sent["messages"]:
                return
            key = review_delivery_key(page.review_list, row, message, purpose="closeout")
            for identity in recipients:
                if isinstance(send_to_staff(identity, SENDER, message, key=key, purpose="alert"), DeliveryUnconfirmed):
                    raise UnconfirmedSend("The feature closeout alert is pending.")
            sent["messages"].append(message)
            self.write_closeout(path, sent)

    def slots(self, page: ReviewPage, row: str) -> DeliverySlots:
        with item_changes.named((item_changes.row_key(page.review_list, row),)):
            return change_slots(page.review_list, row, self.path(page, row))

    def validators(self, page: ReviewPage, row: str) -> tuple[staff.StaffId, ...]:
        try:
            fields = delivery_state.read_fields(self.path(page, row))
        except (FileNotFoundError, ValueError):
            return ()
        return validation_recipients(fields)

    def metadata_page(self, page: ReviewPage) -> ReviewPage:
        """Preserve the saved message when an answer changes its delivery slots."""
        try:
            fields = cast(StoredDeliverySlots, json.loads(self.path(page, page.rows[0]).read_text()))
        except FileNotFoundError:
            return page
        if 'user_answer' in fields:
            saved = fields['user_answer']
            return UserQuestionPage(page.review_list, Path(saved['production']), page.rows, page.token, saved)
        if 'review_message' in fields:
            return ReviewMessagePage(page.review_list, page.production, page.rows, page.token, fields['review_message'])
        return page

    def write_slots(self, page: ReviewPage, row: str, slots: DeliverySlots, *,
                    new_handoff: bool = False, answered_at: AnswerTime = NO_ANSWER_TIME,
                    answered_by: staff.StaffId = NO_SAVED_CHANGE_ANSWERER) -> None:
        """Write both slots while the caller holds the delivery lock."""
        fields: StoredDeliverySlots = {}
        if slots.waiting_why:
            fields["waiting_why"] = slots.waiting_why
        if isinstance(page, UserQuestionPage):
            fields["user_answer"] = page.saved
            if page.saved.get('kind') == 'question' and isinstance(slots.question, NoQuestion):
                slots = replace(slots, question=OpenQuestion(page.saved.get('question_id', ''),
                                                           page.saved.get('question_text', ''), NoDelivery()))
        if isinstance(page, ReviewMessagePage):
            fields["review_message"] = page.saved
        if isinstance(slots.validation, DeliveryIntent):
            fields["validation"] = {**stored_intent(slots.validation), "feedback": slots.validation.feedback}
        elif isinstance(slots.validation, ValidationRequested):
            fields["validation"] = {"attempt": slots.validation.attempt, "state": "sent",
                                    "feedback": slots.validation.feedback,
                                    "recipients": list(self.validators(page, row))}
        if isinstance(slots.verdict, DeliveryIntent):
            fields["verdict"] = stored_intent(slots.verdict)
        question = slots.question
        earlier = slots.earlier_questions
        if row == page.review_list.stem and row.startswith("question-") and isinstance(question, OpenQuestion):
            previous = self.slots(page, row)
            # A rollback restores the history from before the new question.
            if question.question_id not in previous.earlier_questions:
                earlier = previous.earlier_questions
                if isinstance(previous.question, OpenQuestion) and previous.question.question_id != question.question_id:
                    earlier = {**earlier, previous.question.question_id: previous.question.text}
        if earlier:
            fields["earlier_questions"] = earlier
        if isinstance(question, OpenQuestion):
            fields["question"] = {"question_id": question.question_id, "text": question.text, "delivery": (
                stored_intent(question.delivery)
                if isinstance(question.delivery, DeliveryIntent) else None)}
        elif isinstance(question, AnsweredQuestion):
            fields["question"] = {"question_id": question.question_id, "text": question.text, "answer": question.answer}
        saved_question = fields.get("question")
        if saved_question is not None and isinstance(question, (OpenFeedback, CompletedFeedback)):
            saved_question["kind"] = "feedback"
        path = self.path(page, row)
        refusal_answer = isinstance(page, UserQuestionPage) and _is_studio_refusal_answer(page, row)
        if fields and change_row(row):
            saved_metadata = {} if new_handoff else saved_delivery_metadata(path)
            if new_handoff:
                fields["handed_at"] = datetime.fromtimestamp(time.time(), user_zone()).isoformat()
            elif (saved := saved_metadata.get("handed_at")) is not None:
                fields["handed_at"] = saved
            if saved_attempt := saved_metadata.get(change_review.COMPLETED_VALIDATION):
                fields["completed_validation"] = saved_attempt
            if isinstance(question, AnsweredQuestion):
                if isinstance(answered_at, datetime):
                    fields["answered_at"] = answered_at.isoformat()
                    if answered_by:
                        fields["answered_by"] = answered_by
                elif (saved := saved_metadata.get("answered_at")) is not None:
                    fields["answered_at"] = saved
                    if saved_by := saved_metadata.get("answered_by"):
                        fields["answered_by"] = saved_by
        moved = page.review_list.name.startswith(change_review.PREFIX) and change_row(row) and item_changes.moved()
        starting = new_handoff or isinstance(question, OpenQuestion) and isinstance(question.delivery, DeliveryIntent)
        if moved and not starting:
            save_change_slots(page.review_list, row, fields)
        published = False
        try:
            if refusal_answer and not isinstance(slots.verdict, DeliveryIntent):
                # The unique answer file exists only while its verdict needs delivery.
                self.discard_studio_delivery(page, row)
            elif fields:
                resume = (change_review.clear_change_later(page.review_list, row)
                          if new_handoff and "handed_at" in fields else nullcontext())
                track = refusal_answer_index.track(path, page.review_list) if refusal_answer else nullcontext()
                with resume, track:
                    try:
                        atomic_file.write_bytes_atomic(path, (json.dumps(fields) + "\n").encode("utf-8"), mode=0o600)
                    except atomic_file.AtomicDurabilityUnconfirmed:
                        published = True
                        raise
            else:
                path.unlink(missing_ok=True)
            published = True
            if moved and starting:
                save_change_slots(page.review_list, row, fields)
        finally:
            if published:
                if isinstance(page, ReviewMessagePage) and page.saved.get("submission_request"):
                    with self.deferred_delivery_lock:
                        if isinstance(slots.verdict, DeliveryIntent):
                            self.claimed_messages.add(path)
                        else:
                            self.claimed_messages.discard(path)
                intents = {intent.attempt for intent in slots.intents()}
                stale = [attempt for attempt, ownership in self.request_attempts.items()
                         if ownership.row_file == path and attempt not in intents]
                for attempt in stale:
                    del self.request_attempts[attempt]

    def begin(self, page: ReviewPage, row: str, kind: Literal["verdict", "validation"], feedback: str = "", *,
              recipients: tuple[staff.StaffId, ...] = (), waiting_why: str = "", user_verdict: bool = False,
              linked_verdict: bool = False) -> str:
        with self.locked():
            slots = self.slots(page, row)
            if user_verdict and not linked_verdict:
                require_user_turn(slots)
            return self.begin_locked(page, row, slots, kind, feedback, recipients=recipients, waiting_why=waiting_why,
                                     linked_verdict=linked_verdict)

    def begin_locked(self, page: ReviewPage, row: str, slots: DeliverySlots, kind: Literal["verdict", "validation"],
                     feedback: str = "", *, recipients: tuple[staff.StaffId, ...] = (), waiting_why: str = "",
                     linked_verdict: bool = False) -> str:
        reason = delivery_state.require_waiting_why(waiting_why or feedback) if kind == "validation" else ""
        attempt = ('list-' if linked_verdict else '') + (studio_request.get() or secrets.token_hex())
        intent = DeliveryIntent(attempt, kind, feedback if kind == "validation" else "", recipients)
        slots = slots.updated(kind, intent)
        self.write_slots(page, row, replace(slots, waiting_why=reason) if reason else slots, new_handoff=kind == "validation")
        self.request_attempts[attempt] = AttemptOwnership(self.path(page, row), "claimed")
        return attempt

    def record(self, delivery: MessageDelivery, result: FailedDelivery | NoFailedDelivery = NO_FAILED_DELIVERY,
               *, alerts: tuple[SavedReviewAlert, ...] = (), question_relayed: bool = False) -> None:
        with self.locked():
            _ = self.request_attempts.pop(delivery.attempt, None)
            page, row = delivery.page, delivery.row
            slots = self.slots(page, row)
            if isinstance(page, ReviewMessagePage) and row.startswith(IMAGE_QUESTION_ROW_PREFIX):
                dispatch = self.image_question_dispatch(page, row)
                if (not isinstance(dispatch, NoImageQuestionDispatch) and dispatch["state"] != "accepted"
                        and dispatch["attempt"] == delivery.attempt):
                    if isinstance(result, NoFailedDelivery):
                        accepted = replace(page, saved={**page.saved, "image_question_dispatch": {
                            "attempt": delivery.attempt, "state": "accepted"}})
                        self.write_slots(accepted, row, slots)
                    self.record_result_locked(delivery, result)
                    return
            for current in slots.intents():
                if current.attempt == delivery.attempt:
                    tracked_question = is_change_question(delivery, slots, current)
                    if isinstance(result, FailedDelivery) and delivery.show_delivery_result and current.kind == "verdict":
                        result = replace(result, change_verdict=True)
                    self.record_result_locked(delivery, result, alerts, question_relayed=question_relayed)
                    if isinstance(result, FailedDelivery) and not relay_failed(result.last_error) and (
                            (tracked_question and not question_relayed) or (
                            isinstance(page, ReviewMessagePage) and page.needs_confirmation())):
                        return
                    self.finish_intent_locked(delivery, slots, current)
                    return

    def finish_intent_locked(self, delivery: MessageDelivery, slots: DeliverySlots, intent: DeliveryIntent) -> None:
        page, row = delivery.page, delivery.row
        if isinstance(page, UserQuestionPage) and page.saved.get("studio_delivery_row") == row:
            self.discard_studio_delivery(page, row)
            self.remove_save_receipt(page, row, intent)
            return
        if intent.kind == "validation":
            updated = replace(slots, validation=ValidationRequested(intent.attempt, intent.feedback))
        else:
            updated = slots.updated(intent.kind, NoDelivery())
        if intent.kind == "verdict" and isinstance(page, ReviewMessagePage):
            if "action_feedback" in page.saved:
                feedback: ReviewActionFeedback = {**page.saved["action_feedback"], "delivered": True}
                page = replace(page, saved={**page.saved, "action_feedback": feedback})
            elif page.saved.get("submission_request"):
                page = replace(page, saved={**page.saved, "submission_delivered": True})
        self.write_slots(page, row, updated)
        if is_change_question(delivery, slots, intent) or (
                intent.kind == "verdict" and isinstance(page, (ReviewMessagePage, UserQuestionPage))):
            self.remove_save_receipt(page, row, intent)

    def remove_save_receipt(self, page: ReviewPage, row: str, intent: DeliveryIntent) -> None:
        try:
            self.review_save_receipt(page, row, intent).unlink(missing_ok=True)
        except OSError as error:
            print(f"review-links delivery save receipt {row}: {error}", file=sys.stderr)

    def clear(self, page: ReviewPage, row: str, kind: Literal["verdict", "validation", "question"]) -> None:
        with self.locked():
            self.clear_locked(page, row, self.slots(page, row), kind)

    def clear_locked(self, page: ReviewPage, row: str, slots: DeliverySlots, kind: Literal["verdict", "validation", "question"]) -> None:
        updated = slots.updated(kind, NoDelivery())
        self.write_slots(page, row, updated)

    def ask(self, page: ReviewPage, row: str, text: str, *, recipients: tuple[staff.StaffId, ...] = (),
            kind: Literal["question", "feedback"] = "question") -> QuestionDelivery | NoDelivery:
        """Save a new question without changing an existing open question."""
        with self.locked():
            slots = self.slots(page, row)
            question = slots.question
            if isinstance(question, OpenQuestion):
                if question.text != text or isinstance(question, OpenFeedback) != (kind == "feedback"):
                    raise question_record.AnswerRefused("this row already has an open question")
                return NoDelivery()
            return self.ask_locked(page, row, slots, text, recipients, kind, question_id=secrets.token_hex(4))

    def ask_locked(self, page: ReviewPage, row: str, slots: DeliverySlots, text: str,
                   recipients: tuple[staff.StaffId, ...], kind: Literal["question", "feedback"], *,
                   question_id: str, during_validation: bool = False) -> QuestionDelivery:
        reason = delivery_state.require_waiting_why(text)
        intent = DeliveryIntent(secrets.token_hex(), "question", recipients=recipients)
        request = OpenFeedback if kind == "feedback" else OpenQuestion
        updated = replace(slots, question=request(question_id, text, intent))
        if not during_validation:
            updated = replace(updated, validation=NoDelivery(), waiting_why=reason)
        self.write_slots(page, row, updated, new_handoff=not during_validation)
        self.request_attempts[intent.attempt] = AttemptOwnership(self.path(page, row), "claimed")
        return QuestionDelivery(question_id, text, intent.attempt)

    def answer_question(self, page: ReviewPage, row: str, question_id: str, text: str) -> bool:
        """Save an answer once and preserve the delivery record's other slots."""
        return isinstance(self.save_question_answer(page, row, question_id, text), datetime)

    def save_question_answer(self, page: ReviewPage, row: str, question_id: str, text: str, *,
                             author: staff.StaffId = NO_SAVED_CHANGE_ANSWERER) -> AnswerTime:
        """Return the saved reply time when a new answer is written."""
        if not text.strip():
            raise question_record.AnswerRefused("enter an answer")
        key = console_text.key_for_identity("reply", f"{page.review_list}/{row}/{question_id}")
        # List 2495: a repeat of words that saved in a rewritten form matches that saved form.
        text = console_text.saved_form(text.strip(), key)
        selected = self.question_for_reply(self.slots(page, row), question_id, text)
        if isinstance(selected, AnsweredQuestion):
            return NO_ANSWER_TIME
        # List 2495: an answer to a question of nate saves at the first call, in its simple form when it fails.
        saved_words = console_text.settle(text, "reply", key=key).words
        with exclusive(question_record.lock_path(page.review_list, selected.question_id)), self.locked():
            slots = self.slots(page, row)
            question = self.question_for_reply(slots, question_id, text)
            if isinstance(question, AnsweredQuestion):
                return NO_ANSWER_TIME
            record = answer_row(page, row)
            if not change_accepts_question_answer(record, question):
                raise question_record.AnswerRefused("this row already has a saved answer")
            production = row_production(page, record)
            completed = AnsweredQuestion
            if isinstance(question, OpenFeedback):
                completed = CompletedFeedback
                events = review_events.decode(record.get("Review log", ""))
                if not any(event.matches_feedback(question.question_id, question.text) for event in events):
                    change_review.record_review_log(page.review_list, row, "feedback: " + question.text, production,
                                                    feedback_request_id=question.question_id)
            answered_at = datetime.now(user_zone())
            self.write_slots(page, row, replace(slots, question=completed(question_id, question.text, saved_words)),
                             answered_at=answered_at, answered_by=author)
        console_text.clear_refusal(key)
        return answered_at

    @staticmethod
    def question_for_reply(slots: DeliverySlots, question_id: str, text: str) -> OpenQuestion | AnsweredQuestion:
        """Check the exchange ID and answer against the saved delivery slots."""
        try:
            return delivery_state.question_exchange_for_reply(slots.question, question_id, text)
        except delivery_state.StaleQuestionExchange as error:
            raise question_record.AnswerRefused(str(error)) from error

    def supersede_wait(self, page: ReviewPage, row: dict[str, str], outcome: str) -> str:
        """Remove the old Change wait before the new Review action saves."""
        with self.locked():
            slots = self.slots(page, row['#'])
            event = wait_supersession(row, outcome, slots)
            if event:
                change_review.record_review_log(page.review_list, row['#'], event, page.production)
                log_wait_supersession(page, row, event)
                self.write_slots(page, row['#'], replace(slots, validation=NoDelivery(), question=NoQuestion()))
            return event


def wait_supersession(row: dict[str, str], outcome: str, slots: DeliverySlots) -> str:
    """Describe the wait that this action replaces."""
    if not slots.validation_requested and not isinstance(slots.question, OpenQuestion):
        return ''
    previous = 'question' if isinstance(slots.question, OpenQuestion) else 'showrunner check'
    return f'{review_heading(row)}: {outcome} superseded the {previous} before the answer arrived.'


def log_wait_supersession(page: ReviewPage, row: dict[str, str], event: str, *, retry: bool = False,
                          destination: change_review.WaitSupersessionDestination | change_review.NoSavedWaitLogDestination
                          = change_review.NO_SAVED_WAIT_LOG_DESTINATION) -> None:
    if isinstance(destination, change_review.WaitSupersessionDestination):
        owner = staff.snapshot().by_id(destination.owner)
        if owner is None:
            raise Refusal(f'{destination.owner}: no showrunner staff row')
        production = destination.document.for_owner(owner)
    else:
        production = read_production(route_owner(page, row).tab, staff.snapshot())
    log = production.log
    if retry and log.exists():
        if any(line.endswith(': '+event) for line in log.read_text(encoding='utf-8').splitlines()):
            return
    update_registration.append_log(production, event, None, False)


@dataclass(frozen=True)
class DeliveryReadView:
    """One request scans record names once and reads only existing records."""

    status: DeliveryStatus
    paths: frozenset[Path]

    def slots(self, page: ReviewPage, row: str, *, sources: list[Path] | None = None) -> DeliverySlots:
        path = self.status.path(page, row)
        if path not in self.paths:
            return decode_change_delivery(change_history_fields(page.review_list, row, None))
        return change_slots(page.review_list, row, path, sources=sources)


CHANGE_IMAGE_STYLE = """.change-image{display:block;width:280px;max-width:100%}
.change-image img{display:block;box-sizing:border-box;width:280px;max-width:100%;max-height:420px;object-fit:cover;object-position:top left;border:1px solid #8886;border-radius:6px}
main:not(:has(>.page-status,>.page-top>.page-status)):has(:is(section[data-type="changes"],section[data-change-card])>.change-image){max-width:1056px}
:is(section[data-type="changes"],section[data-change-card]){max-width:680px}:is(section[data-type="changes"],section[data-change-card]):has(>.change-image){max-width:992px;display:grid;grid-template-columns:minmax(0,680px) 280px;gap:32px;align-items:start}
.change-text{min-width:0}
[data-showrunner-filter]{max-width:680px}
@media(max-width:999px){:is(section[data-type="changes"],section[data-change-card]):has(>.change-image){display:block;max-width:680px}:is(section[data-type="changes"],section[data-change-card])>.change-image{margin-top:24px}}
"""


def change_thumbnail(path: str, alt: str) -> str:
    url = html.escape(path, quote=True)
    return (f'<a data-image-zoom class="change-image" href="{url}" target="_blank" rel="noopener">'
            + f'<img src="{url}" alt="{html.escape(alt, quote=True)}"></a>')


def change_content(row: dict[str, str], content: str) -> str:
    """Place the change text beside its thumbnail when its image exists."""
    path = change_review.image_path(row.get(change_review.IMAGE, ""))
    if not path:
        return content
    thumbnail = change_thumbnail(path, "Screenshot: " + row.get("Change", "Change preview"))
    return '<div class="change-text">' + content + '</div>' + thumbnail


def document(content: str, title: str = TITLES["changes"], *, wide: bool = False) -> bytes:
    # Install the Copy listener before the parser can show a Copy button.
    main = '<main class="page-wide">' if wide else '<main>'
    page = ('''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>''' + html.escape(title) + '''</title><style>
:root{color-scheme:light dark;font:17px/1.55 system-ui,sans-serif}
body{margin:0}''' + console_theme.TOKENS + page_frame.STYLE + page_frame.ZOOM_STYLE + '''main{max-width:744px}
''' + CHANGE_IMAGE_STYLE + '''h1{font-size:26px;line-height:1.25;margin:0 0 16px}section h1,h2{font-size:20px;line-height:1.3}
h2{margin:16px 0}p{white-space:pre-wrap;margin:16px 0}main{overflow-wrap:anywhere}
section h2{font-size:17px}section details{margin:16px 0}
.answer-actions{display:flex;flex-wrap:wrap;gap:8px}.answer-actions button{margin:0}
@media (max-width:480px){.answer-actions{gap:6px}.answer-actions button{font-size:15px;padding:6px 8px}}
.change-details{display:grid;grid-template-columns:max-content 1fr;column-gap:1ch;margin:16px 0 0;font:14px/1.45 ui-monospace,monospace;opacity:.8}
.change-details dd{margin:0}
ul,ol{margin:16px 0;padding-left:28px;overflow-wrap:anywhere}
pre{white-space:pre-wrap;overflow-wrap:anywhere;border:1px solid #8886;border-radius:6px;padding:12px;font:14px/1.45 ui-monospace,monospace}
section+section{border-top:1px solid #8886;margin-top:36px;padding-top:28px}
form{margin-top:16px}label,textarea{display:block}textarea{box-sizing:border-box;width:100%;font:inherit;margin:8px 0 16px;resize:vertical}
button{font:inherit;min-height:44px;max-width:100%;margin:0 8px 8px 0;padding:6px 12px;background:light-dark(#f2f2f2,#303030);color:CanvasText;border:1px solid light-dark(#707070,#a0a0a0)}button[aria-pressed=true]{outline:2px solid currentColor}
summary{min-height:44px;align-content:center;cursor:pointer}button:focus-visible,summary:focus-visible,textarea:focus-visible,select:focus-visible{outline:2px solid currentColor;outline-offset:2px}
</style><style>''' + page_frame.COPY_STYLE + '</style><script>' + page_frame.COPY_SCRIPT
        + '</script></head><body>' + main + content
        + "</main><script>" + page_frame.ZOOM_SCRIPT + "</script><script>"
        + page_frame.CONSOLE_READY_SCRIPT + "</script></body></html>").encode("utf-8")
    return page_frame.complete_detail(page)


# The static style and script that `document` puts around each page, for `page_version.script_version`.
DOCUMENT_ASSETS = document("", "").decode()


def answer_notice(page: ReviewPage, body: str, reason: str) -> AnswerNotice:
    fields = parse_qs(body, keep_blank_values=True)
    row = fields.get("row", [""])[0]
    outcome = fields.get("outcome", [""])[0]
    if row not in page.rows:
        row = ""
    if outcome not in ("works", "not works", "validate", "feedback", "question"):
        outcome = ""
    return AnswerNotice(row, reason, outcome, fields.get("feedback", [""])[0])


def answer_form(page: ReviewPage, notice: AnswerNotice, feedback_rows: int, *, ask_only: bool = False) -> str:
    """Render an answer without reading rows or queue state."""
    row = notice.row if notice.row in page.rows else page.rows[0]
    row_id = html.escape(row)
    buttons: list[str] = []
    for verdict in page_frame.VerdictAction:
        if ask_only:
            continue
        buttons.append(page_frame.verdict_button(page_frame.VerdictItemType.CHANGE, verdict,
                                                selected=notice.outcome == verdict))
    for value, label in (("validate", "Ask showrunner to check"), ("question", "Ask a question"),
                         ("feedback", "Send feedback")):
        if ask_only and value != "question":
            continue
        if isinstance(page, AssignedReviewPage) and isinstance(page.owner, change_routing.UnroutedChange):
            continue
        selected = 'aria-pressed="true" ' if notice.outcome == value else ""
        buttons.append(f'<button {selected}name="outcome" value="{value}">{label}</button>')
    return f'''<form method="post">
<input type="hidden" name="row" value="{row_id}">
<input type="hidden" name="token" value="{html.escape(page.token)}">
<label for="feedback-{row_id}">Comment, question or feedback</label>
<textarea id="feedback-{row_id}" name="feedback" rows="{feedback_rows}">
{html.escape(notice.feedback)}</textarea>
<div class="answer-actions">{"".join(buttons)}</div></form>'''


_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")
_ADDED = re.compile(r"^(\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}))?$")


@dataclass(frozen=True)
class ChangeDetails:
    """The facts shown under a change's buttons; an empty value is unknown."""
    item: str
    date: str
    time: str
    commit: str
    kind: str

    @classmethod
    def read(cls, row: dict[str, str]) -> ChangeDetails:
        """Split the Merged cell `<date>[ <HH:MM>][ · <commit>]` into its parts."""
        parts = [part.strip() for part in row.get("Merged", "").split(" · ")]
        added = _ADDED.match(parts[0])
        commit = parts[-1] if len(parts) > 1 and _COMMIT.match(parts[-1]) else ""
        return cls(item_number(row), added[1] if added else "", (added[2] or "") if added else "", commit, row.get(change_review.KIND, ""))

    def lines(self) -> list[tuple[str, str]]:
        return [(label, value) for label, value in (("item", self.item), ("date", self.date), ("time", self.time),
                                                    ("commit", self.commit), ("kind", self.kind)) if value]


def change_details(row: dict[str, str], *, validating: bool = False) -> str:
    """Show the change's facts as aligned lines, always open."""
    details = ChangeDetails.read(row).lines()
    if verdict := row.get("Verdict"):
        details.append(("verdict", verdict))
    elif validating:
        details.append(("state", "With the showrunner for validation"))
    return ('<dl class="change-details">'
            + "".join(f"<dt>{label}:</dt><dd>{html.escape(value)}</dd>" for label, value in details)
            + "</dl>")


def source_name(members: staff.StaffSnapshot, owner: staff.StaffId) -> str:
    """Include the parent showrunner in a unit's source line."""
    member = members.by_id(owner)
    if member is None:
        return str(owner)
    parent = members.parent_of(member) if base_kind(member.kind) == "unit" else None
    return f"{parent.name} · {member.name}" if parent is not None else member.name


def fallback_answer(page: ReviewPage, notice: AnswerNotice) -> bytes:
    feedback_rows = conf.read("review_links").whole("feedback_rows")
    return document(page_frame.action_failure("change-save-failure", notice.reason)
                    + answer_form(page, notice, feedback_rows))


LINK = re.compile(r"(https?://(?:[^\s<>\"'`]|`(?![^`\n]+`))*"
                  + r"(?:[^\s<>\"'`*.,;:!?)\]]|`(?![^`\n]+`)))")
CODE_SPAN = re.compile(r"`([^`\n]+)`")
# Read code spans before URLs and bold delimiters.
INLINE_MARKUP = re.compile(CODE_SPAN.pattern + "|(?P<url>" + LINK.pattern + r")|\*\*")
HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")


def linked(text: str) -> str:
    """Escape text and make each http or https address a link that opens in the same tab, outside the console frame."""
    pieces = LINK.split(text)
    return "".join(f'<a href="{html.escape(piece, quote=True)}" target="_top">{html.escape(piece)}</a>'
                   if index % 2 else html.escape(piece) for index, piece in enumerate(pieces))


def inline_html(text: str) -> str:
    """Escape text and render bold text, code spans, and address links."""
    content: list[str] = []
    start = 0
    bold_start = -1
    bold_content_start = 0
    for part in INLINE_MARKUP.finditer(text):
        plain = text[start:part.start()]
        if "\n" in plain:
            bold_start = -1
        content.append(html.escape(plain))
        if part[1] is not None:
            content.append(f"<code>{html.escape(part[1])}</code>")
        elif part["url"] is not None:
            content.append(linked(part["url"]))
        else:
            before = text[part.start() - 1] if part.start() else ""
            after = text[part.end()] if part.end() < len(text) else ""
            literal = ((before.isalnum() or before in ("_", "/"))
                       and (after.isalnum() or after in ("_", "/")))
            opens = (bool(after) and not after.isspace() and after != "/"
                     and (not before or before.isspace() or before in ("\"", "'")
                          or unicodedata.category(before) in ("Ps", "Pi")))
            closes = (bool(before) and not before.isspace() and before != "/"
                      and (not after or after.isspace() or unicodedata.category(after).startswith("P")))
            if not literal and bold_start >= 0 and part.start() > bold_content_start and closes:
                content[bold_start] = "<strong>"
                content.append("</strong>")
                bold_start = -1
            else:
                if not literal and bold_start < 0 and opens:
                    bold_start = len(content)
                    bold_content_start = part.end()
                content.append("**")
        start = part.end()
    content.append(html.escape(text[start:]))
    return "".join(content)


def review_text_html(text: str, *, inline: bool = False) -> str:
    """Render text blocks and lists. Enable Markdown when inline formatting is on."""
    if inline:
        return page_frame.render_code_blocks(text, lambda part: review_prose_html(part, inline=True))
    return review_prose_html(text)


def review_prose_html(text: str, *, inline: bool = False) -> str:
    """Render text blocks and lists between code blocks."""
    escape = inline_html if inline else html.escape
    lines = text.splitlines()
    if not any(re.match(r"\s*(?:- |[0-9]+\. )", line) or inline and HEADING.match(line.lstrip()) for line in lines):
        return f"<p>{escape(text)}</p>"
    content: list[str] = []
    current = ""
    for line in lines:
        line = line.lstrip()
        heading = HEADING.match(line) if inline else None
        if heading is not None:
            if current:
                content.append(f"</{current}>")
                current = ""
            level = len(heading[1])
            content.append(f"<h{level}>{escape(heading[2])}</h{level}>")
            continue
        numbered = re.match(r"([0-9]+)\. (.*)", line)
        tag = "ul" if line.startswith("- ") else "ol" if numbered else "p" if line else ""
        if tag != current:
            if current:
                content.append(f"</{current}>")
            if tag:
                start = (numbered[1].lstrip("0") or "0") if numbered else "1"
                attribute = f' start="{start}"' if tag == "ol" and start != "1" else ""
                content.append(f"<{tag}{attribute}>")
        elif tag == "p":
            content.append("\n")
        if tag in ("ul", "ol"):
            item = numbered[2] if numbered else line[2:]
            content.append(f"<li>{escape(item)}</li>")
        elif tag:
            content.append(escape(line))
        current = tag
    if current:
        content.append(f"</{current}>")
    return "".join(content)


BLANK_EDGES = re.compile(r"\A(?:[ \t]*\r?\n)+|(?:\r?\n[ \t]*)+\Z")


def review_html(text: str) -> str:
    """Render review text as paragraphs, lists, and code blocks with copy controls."""
    return page_frame.render_code_blocks(text, lambda part: review_prose_html(BLANK_EDGES.sub("", part)))


def question_failure_html(failed: bool) -> str:
    """Show one line for a confirmed delivery failure."""
    return '<p role="status" data-question-delivery-failed>Question not delivered.</p>' if failed else ""


def review_question_failed(status: DeliveryStatus, page: ReviewPage, row: str,
                           question: NoQuestion | OpenQuestion | AnsweredQuestion) -> bool:
    if not isinstance(question, OpenQuestion) or isinstance(question, OpenFeedback):
        return False
    return failed_question(status.closeout_fields(page, row), row, question, lambda: status.slots(page, row).verdict)


def command_filer_html(filer: new_item_dialog.StaffFiler | new_item_dialog.SessionFiler,
                       names: staff_names.StaffNames) -> str:
    if isinstance(filer, new_item_dialog.StaffFiler):
        return names.html(filer.staff_id, names.members.page_name(filer.staff_id, filer.staff_id))
    return html.escape(filer.label)


def command_filing_source_html(filing: new_item_dialog.CommandFiling, names: staff_names.StaffNames) -> str:
    label = command_filer_html(filing.filer, names) + new_item_dialog.COMMAND_SOURCE
    return label + (html.escape(new_item_dialog.NATE_WORDS_SOURCE) if filing.words is new_item_dialog.FilingWords.NATE else "")


def filing_words_heading(heading: str, filing: new_item_dialog.CommandFiling | new_item_dialog.NoCommandFiling,
                         names: staff_names.StaffNames) -> str:
    if isinstance(filing, new_item_dialog.CommandFiling) and filing.words is new_item_dialog.FilingWords.FILER:
        return "Words from " + command_filer_html(filing.filer, names)
    return heading


def question_html(question: NoQuestion | OpenQuestion | AnsweredQuestion, *, failed: bool = False,
                  names: staff_names.StaffNames | None = None,
                  showrunner: Literal["showrunner", "test_showrunner"] = "showrunner") -> str:
    if isinstance(question, NoQuestion):
        return ""
    feedback = isinstance(question, (OpenFeedback, CompletedFeedback))
    content = ('<h2>Feedback</h2>' if feedback else '<h2>Question</h2>') + pasted_image.render_words(question.text, review_html)
    if isinstance(question, AnsweredQuestion):
        if feedback:
            names = names if names is not None else staff_names.StaffNames(staff.StaffSnapshot(()))
            label = 'Showrunner:' if showrunner == "showrunner" else 'test_showrunner:'
            answer = review_html(label + ' ' + question.answer)
            prefix = '<p>' + label
            if answer.startswith(prefix):
                answer = '<p>' + names.role_label(showrunner, label) + answer[len(prefix):]
            content += answer
        else:
            content += '<h2>Answer</h2>' + pasted_image.render_words(question.answer, review_html)
    elif not failed:
        action = "act on" if feedback else "answer"
        content += f'<p>The {showrunner} will {action} this</p>'
    return content + question_failure_html(failed)


def page_at(root: Path, request_path: str) -> ReviewPage:
    """Resolve only a published page's private allowlist, never a requested file path."""
    match = re.fullmatch(r"/([a-z0-9]{6})/changes\.html", urlsplit(request_path).path)
    if match is None:
        raise FileNotFoundError("not a change page")
    folder = root / match[1]
    manifest = folder / MANIFEST
    if folder.is_symlink() or manifest.is_symlink():
        raise FileNotFoundError("not a regular page manifest")
    decoded = cast(object, json.loads(manifest.read_text(encoding="utf-8")))
    if not isinstance(decoded, dict):
        raise ValueError("invalid page manifest")
    values = cast(dict[str, object], decoded)
    review_list, production, rows, token = (values.get(key) for key in
                                          ("review_list", "production", "rows", "token"))
    if not (isinstance(review_list, str) and isinstance(production, str)
            and isinstance(token, str) and token and isinstance(rows, list)):
        raise ValueError("invalid page manifest")
    row_values = cast(list[object], rows)
    if not row_values or not all(isinstance(row, str) and change_row(row) for row in row_values):
        raise ValueError("invalid page rows")
    return ReviewPage(Path(review_list), Path(production), tuple(cast(list[str], rows)), token)


def shown_rows(page: ReviewPage) -> list[dict[str, str]]:
    rows = {row["#"]: row for row in change_review.review_rows(page.review_list)}
    selected: list[dict[str, str]] = []
    for row_id in page.rows:
        row = rows.get(row_id, {})
        if row.get(change_review.KIND) not in change_review.REVIEW_KINDS:
            raise ValueError(f"{row_id}: classify with change_review.py set-kind before publishing")
        if not row.get("Change") or not row.get(change_review.CHECK):
            raise ValueError(f"{row_id}: needs what changed and how to check / proof")
        selected.append(row)
    return selected


def answer_rows(page: ReviewPage) -> list[dict[str, str]]:
    """Allow older unclassified rows when the browser supplied a signed row token."""
    # The Review page reports a malformed row, so an answer to a valid row skips it here.
    snapshot = change_review.review_snapshot(page.review_list, skipped_row=lambda _row, _error: None,
                                             selected_rows=frozenset(page.rows))
    found = {row["#"]: row for row in (*snapshot.pending, *snapshot.reviewed)}
    if any(row not in found for row in page.rows):
        raise question_record.AnswerRefused("this change is no longer on the review list")
    return [found[row] for row in page.rows]


def answer_row(page: ReviewPage, row_id: str) -> dict[str, str]:
    return next(row for row in answer_rows(page) if row["#"] == row_id)


def list_routing(snapshots: dict[Path, change_review.ReviewListSnapshot]) -> change_routing.StaffRouting:
    documents = change_routing.production_documents(dict(showrunners.timer_docs()),
        ((listing.stem.removeprefix(change_review.PREFIX), snapshot.text) for listing, snapshot in snapshots.items()))
    return change_routing.StaffRouting(staff.snapshot(), documents)


def render(page: ReviewPage, delivery: DeliveryStatus, notice: AnswerNotice = NO_ANSWER_NOTICE, *,
           delivery_attempt: str = "", delivery_row: str = "") -> bytes:
    feedback_rows = conf.read("review_links").whole("feedback_rows")
    names = staff_names.read()
    if isinstance(page, AssignedReviewPage):
        recipients = page.owner.showrunner_recipients
    else:
        machine = remote.local_machine()
        runners = (*names.members.find(kind="showrunner"), *names.members.find(kind="test_showrunner"))
        owner = next((row for row in runners if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))
                      and row.doc.machine == machine and row.doc.path == page.production), None)
        recipients = (owner.id,) if owner is not None else ()
    showrunner = names.showrunner_kind(recipients)
    sections: list[str] = []
    saved = False
    for row in shown_rows(page):
        row_id = html.escape(row["#"])
        verdict = row.get("Verdict", "")
        saved = saved or bool(verdict)
        slots = delivery.slots(page, row["#"])
        question = slots.question
        failed = review_question_failed(delivery, page, row["#"], question)
        warning = ""
        if notice.reason and notice.row == row["#"]:
            warning = notice.reason
        alert = page_frame.action_failure("change-save-failure", warning) if warning else ""
        if delivery_attempt and delivery_row == row["#"]:
            failure = delivery.failed_delivery(page, delivery_row)
            if isinstance(failure, FailedDelivery) and failure.attempt == delivery_attempt:
                alert += page_frame.action_failure("change-delivery-failure", failure.last_error)
            elif any(intent.attempt == delivery_attempt for intent in slots.intents()):
                alert += '<p role="status">Delivery is pending.</p>'
        form_notice = notice if notice.row == row["#"] else AnswerNotice(row["#"])
        retry = failed and not verdict and not slots.validation_requested
        answer = (answer_form(page, form_notice, feedback_rows, ask_only=retry)
                  if (retry or slots.waits_for_user(bool(verdict))) and not change_on_list(row) else "")
        proof_title = "Try it · What you should see" if row[change_review.KIND] == "See in action" else "Proof"
        content = f'''{alert}
<h1>{html.escape(row["Change"])}</h1>
<h2>{proof_title}</h2>{review_html(row[change_review.CHECK])}
{question_html(question, failed=failed, names=names, showrunner=showrunner)}{answer}
{change_details(row, validating=slots.validation_requested)}'''
        sections.append(f'<section id="{row_id}" data-change-card>' + change_content(row, content) + '</section>')
    if notice.reason and not notice.row:
        sections.insert(0, page_frame.action_failure("change-save-failure", notice.reason))
    queue = next_item.change_queue(page.production)
    moved = urgency.ended(queue.name)
    if saved or any(queue_key(page, row) in moved for row in page.rows):
        if queue.entries:
            sections.append(f'''<form method="post">
<input type="hidden" name="token" value="{html.escape(page.token)}">
<button name="outcome" value="next">Skip for now</button></form>''')
        else:
            sections.append('<p>No changes to review.</p>')
    return document("".join(sections))


def queue_key(page: ReviewPage, row: str) -> str:
    """Keep the current list's row IDs and qualify rows from an earlier list."""
    if page.review_list.resolve() == change_review.scope_list(page.production).resolve():
        return row
    name = page.review_list.stem.removeprefix(change_review.PREFIX)
    return item_changes.qualified(name, row)


def publish_next(page: ReviewPage, body: str) -> str:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    if (set(fields) != {"token", "outcome"} or fields.get("outcome") != ["next"]
            or len(fields["token"]) != 1
            or not secrets.compare_digest(fields["token"][0].encode("utf-8"), page.token.encode("utf-8"))):
        raise question_record.AnswerRefused("use the Next control on this page")
    queue = next_item.change_queue(page.production)
    moved = urgency.ended(queue.name)
    if not any(row.get("Verdict") or queue_key(page, row["#"]) in moved for row in shown_rows(page)):
        raise question_record.AnswerRefused("answer a change first")
    ordered = urgency.queue_order(queue.entries, queue.name)
    if not ordered:
        raise question_record.AnswerRefused("no changes remain")
    if item_changes.native(ordered[0].key):
        if path := item_changes.path_for(change_review.lists_directory(), ordered[0].key):
            return publish(page.production, path, [ordered[0].key])
    name, separator, row = ordered[0].key.rpartition("/")
    review_list = change_review.list_file(name) if separator else change_review.scope_list(page.production)
    return publish(page.production, review_list, [row])


def publish(production: Path, review_list: Path, rows: list[str]) -> str:
    listing = change_review.review_list_source(review_list)
    page = ReviewPage(listing, production.resolve(), tuple(dict.fromkeys(rows)), secrets.token_urlsafe())
    if not page.rows or any(not change_row(row) for row in page.rows):
        raise ValueError("name one or more row IDs such as C27")
    _ = shown_rows(page)
    _ = showrunner(page)
    manifest: PageManifest = {"review_list": str(page.review_list), "production": str(page.production),
                              "rows": list(page.rows), "token": page.token}
    # A fresh page has its own immutable row allowlist. Only metadata is stored
    # beside the HTML: every GET reads the answers from the review record.
    root = review_link.review_root()
    with build_folders.tool_folder("review-changes") as temporary:
        source = Path(temporary) / PAGE_NAME
        _ = source.write_text("<!doctype html><title>Changes to review</title>", encoding="utf-8")
        url = review_link.snapshot_at(root, [source], new=True)[0]
    folder = root / urlsplit(url).path.split("/")[1]
    atomic_file.write_bytes_atomic(folder / MANIFEST, json.dumps(manifest).encode("utf-8"), mode=0o600)
    return url


def showrunner(page: ReviewPage) -> str:
    """The record names the recipient, including when its production is offline."""
    if isinstance(page, AssignedReviewPage):
        return page.owner.tab
    text = change_review.read(page.review_list)
    frontmatter = text.split("---", 2)
    if len(frontmatter) == 3:
        for line in frontmatter[1].splitlines():
            if line.startswith("showrunner:") and (name := line.partition(":")[2].strip()):
                return name
    raise ValueError("review list has no showrunner in its frontmatter")


def row_production(page: ReviewPage, row: dict[str, str]) -> Path:
    """Resolve the row's Production cell for the existing feature-log closeout rule."""
    record = staff.snapshot()
    if row.get("Verdict") and (owner := row.get(change_review.PRODUCTION)):
        try:
            found = showrunners.owner_for(owner, record)
        except ValueError:
            # The cell can contain a unit ID or an old showrunner name.
            pass
        else:
            if isinstance(found.doc, (staff.LiveDoc, staff.WrappedDoc)):
                return found.doc.path
            raise question_record.AnswerRefused(f"unknown production {owner} for {row['#']}")
    assignment = change_routing.StaffRouting(record, {}).owner_and_production(page.review_list, row)
    if isinstance(assignment.production, Path):
        return assignment.production
    raise question_record.AnswerRefused(assignment.production.reason)


def route_owner(page: ReviewPage, row: dict[str, str]) -> change_routing.ChangeOwner:
    """Resolve a legacy selected-row page through the shared staff router."""
    if isinstance(page, AssignedReviewPage):
        return page.owner
    routing = list_routing({page.review_list: change_review.review_snapshot(page.review_list)})
    return routing.owner_and_production(page.review_list, row).owner


def test_delivery_recipient(members: staff.StaffSnapshot, recipients: tuple[staff.StaffId, ...]) -> bool:
    return any((row := members.by_id(identity)) is not None and is_test_kind(row.kind) for identity in recipients)


def send_to_staff(identity: staff.StaffId, sender: str, message: str, *, key: str = "", review_ask: str = "",
                  action_key: str = "",
                  purpose: Literal["console words", "alert"] = "console words") -> DeliveryOutcome:
    """Resolve the current conversation immediately before each send."""
    members = staff.snapshot()
    row = members.by_id(identity)
    if row is None:
        raise RuntimeError(f"no staff record for {identity}")
    if is_test_kind(row.kind):
        members = staff.authority_snapshot()
    owner = page_frame.console_owner(members, identity)
    evidence = unrouted_alert.timer_round.get()
    if (evidence and purpose == "console words" and not unrouted_alert.retry_requested()
            and isinstance(owner, staff.LegacyOwner)):
        wait = evidence.waiting(key, owner.row, message)
        if wait and unrouted_alert.status_unchanged(identity, wait.reason):
            return DeliveryUnconfirmed(held=True, kept=bool(wait.digest), not_arrived=wait.reason)
    if isinstance(owner, staff.LegacyOwner):
        address = f"{STAFF_PREFIX}{owner.row.id}"
        if not key:
            _ = send_message(address, sender, message)
            return DeliveryConfirmed()
        if purpose == "alert":
            result = send_message(address, sender, message, key=key, recipient_key=identity, purpose=purpose)
        elif review_ask:
            result = send_message(address, sender, message, key=key, recipient_key=identity, review_ask=review_ask)
        else:
            result = send_message(address, sender, message, key=key, recipient_key=identity)
        if isinstance(result, DeliveryUnconfirmed):
            return result
        if result == "kept":
            return DeliveryUnconfirmed(held=True, kept=True)
        return DeliveryUnconfirmed(held=True) if result == "pending" else DeliveryConfirmed(result == "skipped")
    options = ("--review-ask", review_ask) if review_ask else ()
    outcome, error = owned_words_outcome(owner, sender, message, key or action_key or "console:" + secrets.token_hex(16),
                                         *options, purpose=purpose)
    if isinstance(outcome, unrouted_alert.TimerSendStopped):
        return DeliveryUnconfirmed(needs_staff_receipt=True, stopped=True)
    if isinstance(outcome, UnprovedDelivery):
        return DeliveryUnconfirmed(needs_staff_receipt=True, held=True, kept=outcome.kept, not_arrived=outcome.not_arrived)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        match outcome.header.outcome:
            case "kept" | "queued":
                return DeliveryUnconfirmed(needs_staff_receipt=True, held=True, kept=True, not_arrived=outcome.header.not_arrived)
            case "sent" | "skipped":
                return DeliveryConfirmed(outcome.header.outcome == "skipped")
            case "failed" | "refused" | "replaced" | "closed" | "absent":
                raise FinalSendFailure(error)
            case _:
                pass
        return DeliveryUnconfirmed(needs_staff_receipt=True, held=True, not_arrived=outcome.header.not_arrived)
    return DeliveryUnconfirmed(needs_staff_receipt=True, held=True)


def review_send_options(key: str, recipient_key: str, *, urgent: bool = False) -> tuple[str, ...]:
    """Use the saved attempt and staff ID for every copy of this send."""
    return ("--review-delivery", "--key", key, "--recipient-key", recipient_key,
            "--repeat-minutes", "52560000", *(("--retry-words",) if unrouted_alert.retry_requested() else ()),
            *(("--urgent",) if urgent else ()))


@dataclass(frozen=True)
class UnprovedDelivery:
    """The sender answered, but its answer does not prove that the session has the words."""

    reason: str
    held: bool = False
    kept: bool = False
    not_arrived: str = ""


ConsoleWordsOutcome = send_result.ConfirmedSendOutcome | send_result.UnconfirmedSendOutcome | UnprovedDelivery


def relay_failed(error: str) -> bool:
    from scripts.message.send import RELAY_FAILED

    return error == RELAY_FAILED


def console_words_outcome(recipient: str, sender: str, message: str, key: str, recipient_key: str,
                          *options: str, staff_delivery: bool = False, urgent: bool = True,
                          accept_handoff: bool = False) -> tuple[ConsoleWordsOutcome, str]:
    """Send the user's words urgently and check session delivery."""
    outcome, error = unrouted_alert.message_outcome(
        recipient, sender, message, *options, *review_send_options(key, recipient_key, urgent=urgent),
        *(("--delivery-id", key) if staff_delivery else ()))
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        header = outcome.header
        if (wait := send_result.handoff_wait(header)) is not None:
            # Keep the queue receipt for callers that track the queued state.
            if accept_handoff or header.outcome == "queued":
                return outcome, error
            if not staff_delivery or wait is not send_result.HandoffWait.QUEUED or header.outcome == "skipped":
                kept = not staff_delivery or header.outcome == "kept"
                return UnprovedDelivery("The message is still held.", held=True, kept=kept, not_arrived=header.not_arrived), error
        if send_result.accepted_without_proof(header):
            return UnprovedDelivery("The message has no proof of arrival.", held=True, kept=True, not_arrived=header.not_arrived), error
        detail = header.detail.partition(": ")[2] if header.detail.startswith("on ") else header.detail
        if header.outcome == "failed" and relay_failed(detail):
            raise FinalSendFailure(detail)
        if header.outcome == "skipped":
            from scripts.message.send import is_key_window_skip, is_once_accepted_skip

            if not header.not_arrived and (
                    header.wait is None and (detail.startswith("postmaster confirmed delivery of entry ")
                                             or is_key_window_skip(detail, key))
                    or staff_delivery and is_once_accepted_skip(detail)):
                return outcome, error
            return UnprovedDelivery("A prior send has no session delivery confirmation.", not_arrived=header.not_arrived), error
    return outcome, error


def owned_words_outcome(owner: staff.StaffOwner | staff.OwnerFenced | staff.OwnerStopped | staff.OwnerUnproved,
                        sender: str, message: str, key: str, *options: str,
                        purpose: Literal["console words", "alert"] = "console words") -> tuple[ConsoleWordsOutcome, str]:
    """Use the durable receipt and the current staff route for a test role."""
    if isinstance(owner, (staff.OwnerFenced, staff.OwnerStopped)) and staff.delivery_recorded(owner.owner.staff_id, key):
        return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("skipped", "Staff delivery confirmed.", "")), ""
    if not isinstance(owner, staff.StaffOwner):
        return send_result.ConfirmedSendOutcome(send_result.OutcomeHeader("refused", owner.reason, "")), owner.reason
    target = owner.staff_id if "--recipient-kind" in options else f"{STAFF_PREFIX}{owner.staff_id}"
    outcome, _ = console_words_outcome(target, sender, message, key, owner.staff_id,
                                       *options, staff_delivery=True, urgent=purpose == "console words")
    return outcome, "The message could not reach the current staff owner."


class UnconfirmedSend(RuntimeError):
    """The sender could not confirm whether the recipient accepted the message."""


class FinalSendFailure(RuntimeError):
    """The sender returned a terminal failure."""


def send_message(recipient: str, sender: str, message: str, *, key: str = "",
                 recipient_key: str = "", review_ask: str = "", purpose: Literal["console words", "alert"] = "console words",
                 staff_delivery: bool = False, on_handoff: Callable[[send_result.HandoffWait], None] | None = None,
                 unread_handoff_pending: bool = False
                 ) -> Literal["skipped", "pending", "kept"] | DeliveryUnconfirmed | None:
    if not key:
        unrouted_alert.send_message(recipient, sender, message)
        return None
    outcome: ConsoleWordsOutcome
    if purpose == "console words":
        options = ("--review-ask", review_ask) if review_ask else ()
        outcome, error = console_words_outcome(recipient, sender, message, key, recipient_key, *options,
                                               staff_delivery=staff_delivery, accept_handoff=on_handoff is not None)
    else:
        outcome, error = unrouted_alert.message_outcome(recipient, sender, message, *review_send_options(key, recipient_key))
    if isinstance(outcome, unrouted_alert.TimerSendStopped):
        return DeliveryUnconfirmed(stopped=True)
    if on_handoff is None:
        if isinstance(outcome, UnprovedDelivery) and outcome.not_arrived:
            return DeliveryUnconfirmed(held=True, kept=outcome.kept, not_arrived=outcome.not_arrived)
        if (isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.not_arrived
                and outcome.header.outcome in ("queued", "pending", "held", "retry")):
            return DeliveryUnconfirmed(held=True, kept=outcome.header.outcome == "queued",
                                       not_arrived=outcome.header.not_arrived)
    if isinstance(outcome, UnprovedDelivery) and outcome.kept:
        # A caller that records each handoff treats only "pending" as a delivery without proof.
        return "kept" if on_handoff is None else "pending"
    # No result header can follow a delivery, and another sender of the key can still deliver it.
    if (isinstance(outcome, (UnprovedDelivery, send_result.UnconfirmedSendOutcome))
            or outcome.header.outcome == "retry"):
        return "pending"
    if unread_handoff_pending and outcome.header.detail == send_result.HANDOFF_UNREAD:
        return "pending"
    if on_handoff is not None and outcome.header.outcome == "held":
        on_handoff(send_result.HandoffWait.HELD)
        return "pending"
    if on_handoff is not None and (wait := send_result.handoff_wait(outcome.header)) is not None:
        on_handoff(wait)
        return "skipped" if outcome.header.outcome == "skipped" else None
    result = outcome.header.outcome
    if result in ("skipped", "pending"):
        return result
    if result == "queued" and purpose == "console words":
        return "kept"
    if result in ("sent", "kept", "queued"):
        return None
    raise FinalSendFailure(error)


def feature_review_id(page: ReviewPage, doc: Path, row_id: str) -> str:
    """Find the feature-log proposal for a Change row."""
    lines = doc.read_text(encoding="utf-8").splitlines()
    try:
        paths = change_review.enrolled_review_checkouts(doc, lines)
        repo = (paths.main if isinstance(paths, change_review.EnrolledReviewCheckouts)
                else session_staff.showrunner_folder(doc))
    except Refusal as error:
        raise RuntimeError(str(error)) from error
    project = feature_log.project_of(str(repo))
    if project not in {name for name, spec in feature_log.PROJECTS.items() if spec.closes_by_change_review}:
        return ""
    list_name = page.review_list.stem.removeprefix(change_review.PREFIX)
    return row_id if list_name == "hana" else item_changes.qualified(list_name, row_id)


def close_feature_log(review: str, verdict: str, *, check_only: bool = False) -> list[str]:
    """Check or apply the closeout for the feature proposal."""
    try:
        if change_review.lands(verdict):
            return feature_log.land_review(review, if_proposed=True, check_only=check_only)
        return feature_log.drop_review(review, verdict, if_proposed=True, check_only=check_only)
    except feature_log.ProposalCloseoutBlocked:
        raise
    except feature_log.FeatureLogError as error:
        raise RuntimeError(error.diagnostic) from error


def closeout_before_save(page: ReviewPage, doc: Path, row_id: str, verdict: str, status: DeliveryStatus) -> str:
    """Refuse the verdict if the feature proposal cannot accept it."""
    try:
        review = feature_review_id(page, doc, row_id)
        if review and close_feature_log(review, verdict, check_only=True) != [f"skipped: no proposal for {review}"]:
            return review
        return ''
    except (*SEND_ERRORS, feature_log.ProposalCloseoutBlocked) as error:
        reason = error.diagnostic if isinstance(error, feature_log.ProposalCloseoutBlocked) else str(error)
        message = (f"{review_heading(answer_row(page, row_id))} stays open: feature log failed.\n{reason}\n"
                   f"List: {page.review_list}")
        try:
            row = answer_row(page, row_id)
            owner = route_owner(page, row)
            status.notify_closeout_failure(page, row_id, message, owner.showrunner_recipients)
        except SEND_ERRORS as delivery_error:
            raise FeatureLogFailed(f"{message}\nNotification failed: {delivery_error}") from delivery_error
        raise FeatureLogFailed(message) from error


def feedback_request_id(token: str, row: dict[str, str], words: str, slots: DeliverySlots) -> str:
    """Keep the ID when a Send retries before the delivery slot changes."""
    if isinstance(slots.question, AnsweredQuestion):
        previous = slots.question.question_id
    else:
        log = review_events.decode(row.get("Review log", ""))
        previous = next((event.time.isoformat() for event in reversed(log) if not event.feedback_request_id), "")
    request = json.dumps((token, row["#"], words.splitlines(), previous))
    return hashlib.sha256(request.encode()).hexdigest()[:32]


def repeated_verdict_delivery(status: DeliveryStatus, page: ReviewPage, row: str,
                              show_result: bool) -> NoMessageDelivery:
    if show_result:
        with status.locked():
            pending = status.slots(page, row).verdict
            if isinstance(pending, DeliveryIntent):
                return SavedVerdictDelivery(row=row, attempt=pending.attempt)
            failure = status.failed_delivery(page, row)
            if isinstance(failure, FailedDelivery) and failure.change_verdict:
                return SavedVerdictDelivery(row=row, attempt=failure.attempt)
    return NoMessageDelivery()


def submit(page: ReviewPage, body: str, status: DeliveryStatus, *,
           prepared: change_review.ChangeQueue | next_item.ReadChangeLists = next_item.READ_CHANGE_LISTS,
           feedback_closes: bool = False, defer_verdict_cleanup: bool = False) -> MessageDelivery | NoMessageDelivery:
    del feedback_closes
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    if set(fields) != {"row", "token", "outcome", "feedback"} or any(len(values) != 1 for values in fields.values()):
        raise question_record.AnswerRefused("expected only row, token, outcome and feedback")
    row_id, token, outcome, feedback = (fields[key][0] for key in ("row", "token", "outcome", "feedback"))
    feedback = "\n".join(feedback.splitlines())
    if row_id not in page.rows or not secrets.compare_digest(token.encode("utf-8"), page.token.encode("utf-8")):
        raise question_record.AnswerRefused("row or page token does not match this page")
    during_validation = outcome == VALIDATION_QUESTION and defer_verdict_cleanup
    if during_validation:
        outcome = "question"
    if outcome not in ("works", "not works", "validate", "feedback", "question"):
        raise question_record.AnswerRefused("choose an answer")
    one_line = " ".join(line.strip() for line in feedback.split("\n") if line.strip())
    verdict = one_line or outcome
    if outcome in ("works", "not works") and one_line:
        verdict = f"{outcome}: {one_line}"
    rows = answer_rows(page) if isinstance(page, AssignedReviewPage) else shown_rows(page)
    row = next(row for row in rows if row["#"] == row_id)
    if isinstance(page, AssignedReviewPage):
        assignment = change_routing.ChangeAssignment(page.owner, page.production)
        members = staff.StaffSnapshot(())
    else:
        routing = list_routing({page.review_list: change_review.review_snapshot(page.review_list)})
        assignment = routing.owner_and_production(page.review_list, row)
        members = routing.record
    owner = assignment.owner
    if isinstance(assignment.production, change_routing.UnavailableProduction):
        raise question_record.AnswerRefused("the production document is not available")
    message_page = replace(page, production=assignment.production)
    recipients = owner.showrunner_recipients
    filing = _change_work_filing.get()
    linked = _linked_change.get()

    def file_work(current: dict[str, str]) -> list_destination.ListDestination | investigation.NoListDestination:
        if outcome != "validate" and (linked is not None or outcome not in ("feedback", "not works")):
            return investigation.NoListDestination.ABSENT
        return filing(page, current, assignment, outcome, feedback)

    def mark_moved(destination: list_destination.ListDestination | investigation.NoListDestination) -> None:
        if isinstance(destination, list_destination.ListDestination):
            change_review.record_review_log(page.review_list, row_id, f"moved to List item {destination.number}",
                                            message_page.production)

    # A saved Works verdict ends an older check even if its slot remains.
    if linked is not None and (change_review.current_verdict(row).kind is change_review.ChangeVerdictKind.WORKS
                               if item_changes.moved() else change_review.lands(row.get('Verdict', ''))):
        with status.locked():
            slots = status.slots(page, row_id)
            if slots.validation_requested:
                status.write_slots(page, row_id, replace(slots, validation=NoDelivery()))

    if outcome in CHANGE_HANDOFFS:
        with change_review.checked_review_write(page.review_list, status.root, lambda: None):
            current = answer_row(page, row_id)
            if linked is None and change_on_list(current):
                raise ChangeHandoffRefused("Open the report on the List.")
            reviewed_without_works = linked is not None and change_review.linked_reviewed_without_works(current)
            if current.get("Verdict") and not reviewed_without_works:
                raise ChangeHandoffRefused("this row already has a saved answer")
            slots = status.slots(page, row_id)
            retry = outcome == "question" and review_question_failed(status, page, row_id, slots.question)
            if during_validation:
                recipients = status.validators(page, row_id)
                if isinstance(slots.question, OpenQuestion) and not retry:
                    if slots.validation_requested and not isinstance(slots.question, OpenFeedback) and slots.question.text == feedback:
                        return NoMessageDelivery()
                    raise question_record.AnswerRefused("this row already has an open question")
                if not slots.validation_requested:
                    raise ChangeHandoffRefused("This change is no longer with the validator.")
            elif not retry or slots.validation_requested:
                require_user_turn(slots)
            if outcome in ("feedback", "question") and not feedback.strip():
                raise question_record.AnswerRefused("enter a question" if outcome == "question" else "enter feedback")
            if isinstance(slots.verdict, DeliveryIntent):
                raise question_record.AnswerRefused("A verdict for this change is being saved.")
            if not during_validation and isinstance(owner, change_routing.UnroutedChange):
                raise question_record.AnswerRefused("this row has no showrunner to receive the request")
            sender = question_sender(recipients) if during_validation else None
            if during_validation and sender is None:
                raise question_record.AnswerRefused("the saved validator is unavailable")
            _ = row_production(page, row)
            from scripts.production import the_list

            if linked is not None and outcome in ("question", "validate"):
                with change_review.image_reference_lock(), the_list.item_question_lock(linked.keeper, linked.item):
                    if reviewed_without_works:
                        change_review.reopen_linked_fault(page.review_list, current, message_page.production)
                    # TEMPORARY: removed in List 2973 phase 4
                    retain_linked_exchange(status, page, current, slots, message_page.production)
                current = answer_row(page, row_id)
            if outcome == "question":
                ask_work = partial(cast(Callable[..., MessageDelivery | NoMessageDelivery],
                                        import_module("scripts.review_links.list_question_delivery").ask_work),
                                   attempt=studio_request.get())
                key = item_changes.row_key(page.review_list, row_id)
                if not recipients:
                    raise question_record.AnswerRefused("The change has no question recipient.")
                if linked is not None:
                    return ask_work(linked.keeper, linked.item, key, recipients[0], feedback, status)
                if item_changes.moved():
                    index = item_changes.index()
                    holder = index.items[index.holders[key]]
                    return ask_work(holder.keeper, holder.item.id, key, recipients[0], feedback, status)
                if current.get(change_review.ITEM):
                    destination = the_list.review_fallback_destination(key)
                    if (not isinstance(destination, list_destination.ListDestination)
                            or current[change_review.ITEM] != f"L{destination.number}"):
                        raise question_record.AnswerRefused("Open the change on its List item.")
                    return ask_work(destination.keeper, f"L{destination.number}", key,
                                    recipients[0], feedback, status)
            destination = file_work(current)
            if outcome == "validate":
                _ = next_item.move_to_end(next_item.CHANGE, page.production, key=queue_key(page, row_id), prepared=prepared)
                if not item_changes.moved():
                    change_review.record_review_log(page.review_list, row_id,
                        validation_request_words(feedback), message_page.production)
                attempt = status.begin_locked(page, row_id, slots, "validation", feedback, recipients=recipients,
                    waiting_why=feedback.strip() or "The user asked the showrunner to validate this change.")
                message = validation_message(message_page, row, attempt, feedback)
            else:
                request_feedback = outcome == "feedback"
                question_id = studio_request.get() or (
                    feedback_request_id(token, current, fields["feedback"][0], slots)
                    if request_feedback else ('list-' if linked is not None else '') + secrets.token_hex(4))
                if request_feedback and not item_changes.moved():
                    change_review.record_review_log(page.review_list, row_id, "feedback: " + feedback,
                                                    message_page.production, feedback_request_id=question_id)
                intent = status.ask_locked(page, row_id, slots, feedback, recipients,
                                            "feedback" if request_feedback else "question",
                                            question_id=question_id, during_validation=during_validation)
                if not request_feedback and not item_changes.moved():
                    try:
                        change_review.record_review_log(page.review_list, row_id, "question: " + intent.text,
                                                        message_page.production, feedback_request_id=intent.question_id)
                    except BaseException:
                        del status.request_attempts[intent.attempt]
                        raise
                attempt = intent.attempt
                message = _request_message(message_page, row, intent.question_id, intent.text, request_feedback,
                                           sender=sender)
            try:
                mark_moved(destination)
            except (OSError, ValueError, RuntimeError):
                _ = status.request_attempts.pop(attempt, None)
                raise
        return MessageDelivery(message_page, row_id, recipients, message, attempt, recipients,
                               show_delivery_result=test_delivery_recipient(members, recipients))

    recipients = (linked.fault_recipients if linked is not None and outcome == 'not works'
                  else verdict_recipients(owner, verdict))
    show_delivery_result = test_delivery_recipient(members, recipients)
    if linked is None and row.get("Verdict"):
        if row["Verdict"] != verdict:
            raise question_record.AnswerRefused("this row already has a different saved answer")
        return repeated_verdict_delivery(status, message_page, row_id, show_delivery_result)
    doc = assignment.production if defer_verdict_cleanup else row_production(page, row)
    attempt = ''
    with status.locked():
        slots = status.slots(page, row_id)
        superseded = ''
        if linked is None:
            if (defer_verdict_cleanup and not slots.validation_requested
                    and isinstance(slots.question, OpenQuestion) and not isinstance(slots.question, OpenFeedback)):
                superseded = wait_supersession(row, outcome, slots)
            else:
                require_user_turn(slots)
        if isinstance(slots.verdict, DeliveryIntent):
            raise AnswerRefused("A verdict for this change is being saved.")
        if superseded and recipients:
            attempt = status.begin_locked(page, row_id, slots, "verdict", recipients=recipients)

    def cancel_preparation() -> None:
        with status.locked():
            if attempt and status.slots(page, row_id).verdict != slots.verdict:
                status.write_slots(page, row_id, slots)
            _ = status.request_attempts.pop(attempt, None)

    if recipients and not defer_verdict_cleanup:
        attempt = status.begin(page, row_id, "verdict", recipients=recipients, user_verdict=True)
    try:
        if recipients and defer_verdict_cleanup and not superseded:
            attempt = status.begin(page, row_id, "verdict", recipients=recipients, user_verdict=True,
                                   linked_verdict=linked is not None)
        review = ('' if linked is not None and outcome == 'not works'
                  else closeout_before_save(page, doc, row_id, verdict, status))
        production_name = unit_lookup.doc_owner(page.production, staff.snapshot()).name
        production = change_review.production_doc(production_name)
        with change_review.checked_review_write(page.review_list, status.root, lambda: None):
            current = answer_row(page, row_id)
            if item_changes.moved():
                saved = change_review.current_verdict(current)
                recorded = saved.words
                same = saved.kind.value == outcome and recorded == verdict
            else:
                recorded = change_review.linked_verdict_words(current) if linked is not None else current.get('Verdict')
                same = recorded == verdict
            if same and (linked is None or outcome != 'not works'):
                cancel_preparation()
                return repeated_verdict_delivery(status, message_page, row_id, show_delivery_result)
            if recorded and (linked is None or recorded.startswith(change_review.WITHDRAWN)):
                raise AnswerRefused("this row already has a different saved answer")
            if linked is None and change_on_list(current):
                raise ChangeHandoffRefused("Open the report on the List.")
            list_target = None
            if linked is not None:
                validation = slots.validation
                list_target = change_review.LinkedVerdictTarget(
                    linked.keeper, linked.item, attempt or studio_request.get() or secrets.token_hex(),
                    validation.attempt if not isinstance(validation, NoDelivery) else '',
                    fault_words=feedback if outcome == 'not works' else '')
            cleanup = replace(change_review.PendingVerdictCleanup.for_row(status.root, page.review_list, row_id),
                              verdict=verdict, feature_review=review,
                              list_target=list_target, superseded_wait=superseded)
            destination = file_work(current)
            try:
                cleanup.save()
                if superseded:
                    result = change_review.save_verdict(page.review_list, row_id, verdict, production,
                                                        cleanup=cleanup, superseded=superseded)
                else:
                    result = change_review.save_verdict(page.review_list, row_id, verdict, production, cleanup=cleanup)
            except (change_review.ChangeReviewError, OSError):
                cleanup.intent.unlink(missing_ok=True)
                raise
            if isinstance(result, change_review.VerdictRefused) or isinstance(result.cleanup, change_review.NoVerdictCleanup):
                cleanup.intent.unlink(missing_ok=True)
            if not isinstance(result, change_review.VerdictRefused):
                apply_saved_linked_verdict(cleanup, status)
                try:
                    mark_moved(destination)
                except (OSError, ValueError, RuntimeError) as error:
                    print(f"review-links {row_id}: the List report is saved. Source log: {error}", file=sys.stderr)
    except change_review.VerdictDurabilityUnconfirmed:
        with status.locked():
            _ = status.request_attempts.pop(attempt, None)
        raise
    except (FeatureLogFailed, Refusal):
        cancel_preparation()
        raise
    except (change_review.ChangeReviewError, OSError) as error:
        cancel_preparation()
        if isinstance(error.__cause__, picture_links.PictureWordsUnavailable):
            raise question_record.AnswerRefused(str(error.__cause__)) from error
        if defer_verdict_cleanup:
            raise question_record.AnswerRefused("The answer could not be saved.") from error
        raise question_record.AnswerRefused(str(error).strip()) from error
    for warning in result.warnings:
        print(f"review-links {warning}", file=sys.stderr)
    if isinstance(result, change_review.VerdictRefused):
        for line in result.lines:
            if line.startswith("scratch not removed:"):
                print(f"review-links {line}", file=sys.stderr)
        cancel_preparation()
        raise question_record.AnswerRefused(result.reason)
    details = (f"Merged: {row.get('Merged', '')}", f"User feedback: {feedback if feedback.strip() else verdict}",
               "\n".join(result.lines).strip())
    try:
        message = review_message(message_page, row, verdict, *details)
    except Exception as error:
        print(f"review-links {row_id}: the verdict is saved. Message build failed: {error}", file=sys.stderr)
        message = verdict_message(message_page, row, production_name, verdict, *details)
    return (MessageDelivery(message_page, row_id, recipients, message, attempt, owner.showrunner_recipients,
                            result.cleanup, show_delivery_result=show_delivery_result)
            if recipients else NoMessageDelivery(result.cleanup))


RETAINED_QUESTION_PREFIX = 'question:'
UNDATED_ANSWER_PREFIX = 'undated-answer:'


def linked_reply_id(event: review_events.ReviewLog) -> str:
    return event.feedback_request_id.removeprefix(UNDATED_ANSWER_PREFIX).removeprefix('answer:')


def linked_reply_time(event: review_events.ReviewLog) -> AnswerTime:
    return NO_ANSWER_TIME if event.feedback_request_id.startswith(UNDATED_ANSWER_PREFIX) else event.time


def logged_linked_reply(events: tuple[review_events.ReviewLog, ...],
                        question: AnsweredQuestion) -> review_events.ReviewLog | None:
    """Find the saved reply without changing its words, time, or ID."""
    keyed = next((event for event in reversed(events) if event.words.startswith('Answer: ')
                  and linked_reply_id(event) == question.question_id), None)
    if keyed is not None:
        return keyed
    for event in reversed(events):
        if (event.words.startswith('Answer: ') and not event.feedback_request_id
                and event.words.removeprefix('Answer: ').strip() == question.answer.strip()):
            return event
        if event.words.casefold().startswith('question: ') and (
                event.feedback_request_id.removeprefix(RETAINED_QUESTION_PREFIX) == question.question_id
                or not event.feedback_request_id and event.words.partition(': ')[2].strip() == question.text.strip()):
            break
    return None


def retain_linked_exchange(status: DeliveryStatus, page: ReviewPage, row: dict[str, str], slots: DeliverySlots,
                           production: Path) -> None:
    """Keep the prior exchange before replacing its delivery slot."""
    question = slots.question
    if not isinstance(question, AnsweredQuestion) or isinstance(question, CompletedFeedback):
        return
    row_id = row["#"]
    events = review_events.decode(row.get("Review log", ""))
    metadata = saved_delivery_metadata(status.path(page, row_id))
    answer = logged_linked_reply(events, question)
    asked = metadata.get("handed_at") or metadata.get("answered_at")
    prompt_id = RETAINED_QUESTION_PREFIX + question.question_id
    if not any(event.feedback_request_id in (question.question_id, prompt_id)
               and event.words.casefold().startswith("question: ") for event in events):
        prompt = next((event for event in reversed(events) if not event.feedback_request_id
                       and event.words.casefold().startswith("question: ")
                       and event.words.partition(': ')[2].strip() == question.text.strip()), None)
        change_review.record_review_log(page.review_list, row_id, "question: " + question.text, production,
                                        feedback_request_id=prompt_id, legacy=prompt, before=answer,
                                        event_time=datetime.fromisoformat(asked) if asked
                                        else answer.time if answer is not None else "write-time")
    if answer is None:
        # Move the only saved reply out of the delivery slot. Keep its saved time.
        stamp = metadata.get("answered_at")
        answer_id = answer_log_id(question.question_id) if stamp else UNDATED_ANSWER_PREFIX + question.question_id
        change_review.record_review_log(page.review_list, row_id, "Answer: " + question.answer, production,
                                        metadata.get("answered_by", ""), feedback_request_id=answer_id,
                                        event_time=datetime.fromisoformat(stamp) if stamp else datetime(1970, 1, 1, tzinfo=UTC))


def clear_saved_verdict_wait(status: DeliveryStatus,
                             cleanup: change_review.PendingVerdictCleanup | change_review.NoVerdictCleanup) -> None:
    if not isinstance(cleanup, change_review.PendingVerdictCleanup) or not cleanup.superseded_wait:
        return
    page = ReviewPage(cleanup.path, cleanup.path, (cleanup.row,), "")
    with status.locked():
        slots = status.slots(page, cleanup.row)
        updated = replace(slots, validation=NoDelivery(), question=NoQuestion())
        if updated != slots:
            status.write_slots(page, cleanup.row, updated)


def apply_saved_linked_verdict(cleanup: change_review.PendingVerdictCleanup, status: DeliveryStatus) -> None:
    target = cleanup.list_target
    if target is None:
        return
    try:
        if target.validation_attempt:
            page = ReviewPage(cleanup.path, cleanup.path, (cleanup.row,), "")
            with status.locked():
                slots = status.slots(page, cleanup.row)
                validation = slots.validation
                if item_changes.moved():
                    raw = change_routing.delivery_slots(status.path(page, cleanup.row)).validation
                    if isinstance(validation, NoDelivery):
                        validation = raw
                    elif not isinstance(raw, NoDelivery) and raw.attempt != target.validation_attempt:
                        validation = NoDelivery()
                if not isinstance(validation, NoDelivery) and validation.attempt == target.validation_attempt:
                    updated = replace(slots, validation=NoDelivery())
                    if updated.waits_for_user(False):
                        updated = replace(updated, waiting_why="")
                    with change_review.clear_change_later(cleanup.path, cleanup.row):
                        status.write_slots(page, cleanup.row, updated)
        if not change_review.lands(cleanup.verdict):
            target.apply_fault(cleanup.path, cleanup.row)
    except (OSError, ValueError) as error:
        raise change_review.VerdictDurabilityUnconfirmed(cleanup, str(error)) from error


def finish_saved_verdict(cleanup: change_review.PendingVerdictCleanup, status: DeliveryStatus) -> list[str]:
    """Close the feature and remove scratch after the verdict is durable."""
    page = ReviewPage(cleanup.path, cleanup.path, (cleanup.row,), "")

    def closeout(current: change_review.PendingVerdictCleanup) -> None:
        if current.superseded_wait:
            log_wait_supersession(page, answer_row(page, current.row), current.superseded_wait, retry=True,
                                  destination=current.wait_log)
            clear_saved_verdict_wait(status, current)
        if not current.feature_review:
            return
        try:
            _ = close_feature_log(current.feature_review, current.verdict)
        except feature_log.ProposalCloseoutBlocked as error:
            message = (f"{review_heading(answer_row(page, current.row))} is saved: feature log failed.\n"
                       f"{error.diagnostic}\nList: {current.path}")
            owner = route_owner(page, answer_row(page, current.row))
            if not owner.showrunner_recipients:
                raise RuntimeError("No showrunner can receive the feature closeout alert.") from error
            status.notify_closeout_failure(page, current.row, message, owner.showrunner_recipients)
            replace(current, feature_review='').save()

    return cleanup.finish(closeout)


def finish_verdict_cleanup(delivery: MessageDelivery | NoMessageDelivery,
                           status: DeliveryStatus) -> MessageDelivery | NoMessageDelivery:
    """Finish the saved verdict and include its scratch results in the message."""
    cleanup = delivery.scratch_cleanup
    if not isinstance(cleanup, change_review.PendingVerdictCleanup):
        return delivery
    lines = finish_saved_verdict(cleanup, status)
    for line in lines:
        if isinstance(delivery, NoMessageDelivery) or line.startswith("scratch not removed:"):
            print(f"review-links {line}", file=sys.stderr)
    if isinstance(delivery, MessageDelivery):
        return replace(delivery, message='\n'.join((delivery.message, *lines)), scratch_cleanup=change_review.NO_VERDICT_CLEANUP)
    return NoMessageDelivery()


def review_message(page: ReviewPage, row: dict[str, str], headline: str, *details: str) -> str:
    return verdict_message(page, row, message_production(page), headline, *details)


def message_production(page: ReviewPage) -> str:
    return unit_lookup.doc_owner(page.production, staff.snapshot()).name


def item_number(row: dict[str, str]) -> str:
    """Name the List item that holds a change as '#2290'; a change with no item has no number (List 2304)."""
    item = row.get(change_review.ITEM, "").strip()
    return f"#{item[1:]}" if re.fullmatch(r"L[1-9][0-9]*", item) else ""


def review_heading(row: dict[str, str]) -> str:
    return f"Change review {number}" if (number := item_number(row)) else "Change review"


def verdict_message(page: ReviewPage, row: dict[str, str], production: str, headline: str, *details: str) -> str:
    return "\n".join((f"{review_heading(row)}: {headline}", f"List: {page.review_list}",
                      f"Production: {production}", f"Change: {row['Change']}", *details))


def validation_message(page: ReviewPage, row: dict[str, str], identity: str, feedback: str, *,
                       sender: str | None = None) -> str:
    """Include the current validation ID in the native answer command."""
    owner = message_production(page) if sender is None else sender
    command = ('~/.claude/scripts/lib/py ~/.claude/scripts/production/change_review.py verdict'
               + ' --production '+shlex.quote(owner)+' --list '+shlex.quote(str(page.review_list))
               + ' --row '+shlex.quote(row['#'])+' --validation '+shlex.quote(identity)
               + " --verdict '<works or problem>'")
    return verdict_message(page, row, owner, 'the user asks you to validate this', f'Validation id: {identity}',
                           f'User feedback: {feedback}', 'Answer with this command:\n'+command)


def question_sender(recipients: tuple[staff.StaffId, ...]) -> str | None:
    if not recipients:
        return None
    validator = staff.snapshot().by_id(recipients[0])
    if validator is None:
        return None
    return validator.name


def _request_message(page: ReviewPage, row: dict[str, str], identity: str, text: str, feedback: bool, *,
                     sender: str | None = None) -> str:
    label = "Feedback" if feedback else "Question"
    owner = message_production(page) if sender is None else sender
    return verdict_message(page, row, owner, "the user sends feedback to act on" if feedback else "the user asks a question",
                           f"{label} id: {identity}", f"{label}: {text}",
                           'Answer with this command:\n'+reply_command(
                               item_changes.row_key(page.review_list, row['#']), identity))


def verdict_recipients(owner: change_routing.ChangeOwner, verdict: str) -> tuple[staff.StaffId, ...]:
    """Use the same staff recipients for new and legacy verdict attempts."""
    if verdict != "works" and isinstance(owner, change_routing.StaffRoutedChange):
        return tuple(dict.fromkeys((owner.unit_id, *owner.showrunner_recipients)))
    return owner.showrunner_recipients


@dataclass(frozen=True)
class MissingRecipient:
    """No staff recipient exists for this message."""


@dataclass(frozen=True)
class DeliveryFailure:
    """Keep one failed recipient and its last send error."""

    recipient: staff.StaffId | MissingRecipient
    error: str


@dataclass(frozen=True)
class UnconfirmedDelivery(DeliveryFailure):
    """The sender has no final result for this recipient. held: the sender keeps the words for later."""

    needs_staff_receipt: bool = False
    held: bool = False
    not_arrived: str = ""
    stopped: bool = False


def send_once(sender: str, recipients: tuple[staff.StaffId, ...], message: str | OutboundReviewMessage, *,
              key: str, skipped: set[staff.StaffId] | None = None,
              pending_recipients: set[staff.StaffId] | None = None,
              kept_recipients: set[staff.StaffId] | None = None, accept_kept_staff: bool = False,
              held_recipients: set[staff.StaffId] | None = None,
              errors: tuple[type[Exception], ...] = SEND_ERRORS,
              confirm: bool = False) -> list[DeliveryFailure]:
    """Return unconfirmed deliveries when the caller needs a receipt."""
    outbound = OutboundReviewMessage(message) if isinstance(message, str) else message
    ended: list[DeliveryFailure] = []
    failures: list[DeliveryFailure] = []
    for target in dict.fromkeys(recipients):
        try:
            result = outbound.send(target, sender, key)
            if isinstance(result, DeliveryUnconfirmed):
                if result.held and result.needs_staff_receipt and held_recipients is not None:
                    held_recipients.add(target)
                if result.not_arrived or result.stopped:
                    failures.append(UnconfirmedDelivery(target, "The sender has not confirmed delivery.",
                                                        needs_staff_receipt=result.needs_staff_receipt, held=result.held,
                                                        stopped=result.stopped, not_arrived=result.not_arrived))
                elif result.kept and kept_recipients is not None and (accept_kept_staff or not result.needs_staff_receipt):
                    kept_recipients.add(target)
                elif (confirm or result.needs_staff_receipt) and result.held:
                    ended.append(UnconfirmedDelivery(target, "The sender keeps the message for later delivery.",
                                                     needs_staff_receipt=result.needs_staff_receipt, held=True))
                elif confirm or result.needs_staff_receipt:
                    failures.append(UnconfirmedDelivery(target, "The sender has not confirmed delivery.",
                                                        needs_staff_receipt=result.needs_staff_receipt))
                elif pending_recipients is not None:
                    pending_recipients.add(target)
            if isinstance(result, DeliveryConfirmed):
                delivery_stops.record_delivered(key, target)
                if result.already_accepted and skipped is not None:
                    skipped.add(target)
        except Exception as error:
            if not isinstance(error, errors):
                raise
            ended_relay = relay_failed(str(error))
            (ended if ended_relay else failures).append(DeliveryFailure(target, str(error)))
            delivery_stops.record_failure(key, target)
    failures.extend(ended)
    return failures


def staff_showrunner(owner: staff.StaffId, members: staff.StaffSnapshot) -> tuple[staff.StaffRow, ...]:
    """Find the first showrunner on the owner's staff path."""
    member = members.by_id(owner)
    visited: set[staff.StaffId] = set()
    while member is not None and member.id not in visited:
        if member.kind == "showrunner":
            return (member,)
        visited.add(member.id)
        member = members.parent_of(member)
    return ()


type AlertTarget = staff.StaffId | staff.Duty


def alert_recipient(target: AlertTarget | duty_alert.Recipient) -> duty_alert.Recipient:
    if isinstance(target, staff.Duty):
        return duty_alert.recipient(target)
    return target if isinstance(target, duty_alert.Recipient) else duty_alert.Recipient(target)


def alert_route_allowed(route: duty_alert.Recipient, failed: staff.StaffId | MissingRecipient | None) -> bool:
    return route.missing_duty is not None or route.staff_id != failed


def review_alert_showrunners(owner: staff.StaffId) -> tuple[AlertTarget, ...]:
    """Find the Review item's showrunner or the configured duty."""
    members = staff.snapshot()
    if runners := staff_showrunner(owner, members):
        return tuple(runner.id for runner in runners)
    key = "unrouted_alert_recipient"
    return (duty_alert.parse(key, conf.read("review_links").text(key)),)


def studio_failure_alerts(delivery: MessageDelivery, failures: list[DeliveryFailure], tries: int, message: str,
                          item_owner: staff.StaffId | None, title: str, *, question: bool = False) -> Generator[PendingStudioAlert]:
    page = delivery.page
    alert_row = delivery.row.partition("/Studio/")[0]
    for failure in failures:
        if isinstance(failure, UnconfirmedDelivery) and failure.held and failure.needs_staff_receipt:
            continue
        if isinstance(failure.recipient, MissingRecipient):
            continue
        key = review_delivery_key(page.review_list, alert_row, delivery.attempt, purpose=f"alert:{failure.recipient}")
        alert = PendingStudioAlert(failed_recipient=failure.recipient, key=key,
            message=delivery_failure_alert(failure, tries, page.review_list, alert_row, message, title))
        if item_owner is not None:
            alert["item_owner"] = item_owner
        if question:
            alert["question"] = True
        yield alert



def studio_alert_targets(alert: PendingStudioAlert) -> tuple[duty_alert.Recipient, ...]:
    """Find the item's team or the configured fallback."""
    recipient = alert["failed_recipient"]
    members = staff.snapshot()
    primary = staff_showrunner(recipient, members)
    owner = alert.get("item_owner")
    if owner is not None and not primary:
        primary = staff_showrunner(owner, members)
    member = members.by_id(recipient)
    parent = members.parent_of(member) if member is not None else None
    if alert.get("question") and member is not None and member.kind == "showrunner":
        return (duty_alert.Recipient(recipient),)
    upstream = staff_showrunner(parent.id, members) if parent is not None else ()
    routes = {runner.id: duty_alert.Recipient(runner.id) for runner in (*primary, *upstream) if runner.id != recipient}
    try:
        fallback = duty_alert.configured(conf.read("review_links"), "unrouted_alert_recipient", members)
        if alert_route_allowed(fallback, recipient):
            routes[fallback.staff_id] = fallback
    except (OSError, conf.Unusable) as error:
        print(f"review-links delivery alert: {error}", file=sys.stderr)
    return tuple(routes.values())


def is_change_question(delivery: MessageDelivery, slots: DeliverySlots, intent: DeliveryIntent) -> bool:
    return (intent.kind == "question" and not isinstance(slots.question, OpenFeedback)
            and change_row(delivery.row))


def review_open_question(page: ReviewPage, slots: DeliverySlots, intent: DeliveryIntent) -> OpenQuestion | NoQuestion:
    question = slots.question
    if not isinstance(question, OpenQuestion) or isinstance(question, OpenFeedback):
        return NoQuestion()
    if question.delivery == intent:
        return question
    if intent.kind == "verdict":
        if isinstance(page, ReviewMessagePage) and not page.saved.get("submission_request"):
            return question
        if isinstance(page, UserQuestionPage) and page.saved.get("kind") == "question":
            return question
    return NoQuestion()


def change_accepts_question_answer(row: dict[str, str], question: OpenQuestion) -> bool:
    if isinstance(question, OpenFeedback):
        return True
    verdict = row.get("Verdict")
    return not verdict or (bool(row.get(change_review.ITEM)) and change_review.lands(verdict))


def check_review_question_source(page: ReviewPage, row: str, question: OpenQuestion) -> None:
    """Check the record that owns the open Review exchange."""
    path = page.review_list
    try:
        _ = path.stat()
        if isinstance(page, UserQuestionPage):
            records = update_registration.selected_question_records([path], (), None, owner=page.saved["owner"])
            current = next(iter(records), None)
            if current is not None and current.status == 'open':
                followup = current.item.get('followup')
                if followup is not None:
                    if 'review_submission' not in current.item:
                        if followup['text'].split() == question.text.split():
                            return
                    elif followup['text'] == question.text:
                        submission = update_registration.review_submission(current)
                        if new_item_dialog.matches_reply_reference(submission, question.question_id):
                            return
        elif isinstance(page, ReviewMessagePage):
            if path.parent.name in ('investigations', 'archive') and re.fullmatch(r"I\d+", row):
                item = investigation.read_review_record(path)
                if item.id == row and item.state == investigation.InvestigationState.OPEN:
                    if (not isinstance(item.submission, new_item_dialog.ReviewSubmission)
                            or new_item_dialog.matches_reply_reference(item.submission, question.question_id)):
                        return
            elif path.name.endswith('.review.json'):
                reviews = delivery_state.read_fields(path)
                if row in reviews:
                    from scripts.review_links.efficiency_reviews import decode
                    if decode(reviews[row]).mark == review_events.ReviewMark.WAITING:
                        return
            else:
                issue = proposal_issue.read_proposal(path)
                if proposal_issue.pending_review_reply(issue):
                    submission = proposal_issue.review_submission(issue)
                    if (not isinstance(submission, new_item_dialog.ReviewSubmission)
                            or new_item_dialog.matches_reply_reference(submission, question.question_id)):
                        return
        else:
            with item_changes.named((item_changes.row_key(path, row),)):
                snapshot = change_review.review_snapshot(path, selected_rows=frozenset({row}))
            if any(record["#"] == row and change_accepts_question_answer(record, question)
                   for record in (*snapshot.pending, *snapshot.reviewed)):
                return
    except FileNotFoundError:
        pass
    raise ClosedQuestionSource("The Review question is no longer open.")


@dataclass(frozen=True)
class OutboundReviewMessage:
    text: str = field(repr=False)
    review_ask: str = ""

    def send(self, recipient: staff.StaffId, sender: str, key: str) -> DeliveryOutcome:
        if self.review_ask:
            return send_to_staff(recipient, sender, self.text, key=key, review_ask=self.review_ask)
        return send_to_staff(recipient, sender, self.text, key=key)


@dataclass(frozen=True)
class SavedNativeAsk:
    position: int
    text: str

    def reference(self, question_id: str) -> str:
        return f"{question_id}:{self.position}"


def saved_native_ask(page: UserQuestionPage, question: OpenQuestion) -> SavedNativeAsk | None:
    """Find the saved Ask while the caller holds the delivery lock."""
    try:
        # TEMPORARY: removed in List 2973 phase 4
        record = update_registration.read_question_record(page.review_list, page.saved["owner"])
        events = review_events.decode(record.item.get("review_log", ""))
    except (OSError, ValueError, update_registration.InputError) as error:
        print(f"review-links question log {page.review_list}: {error}", file=sys.stderr)
        return None
    asks = native_asks(events)
    if not asks:
        return None
    position = max(asks)
    words = asks[position]
    prompt = question.text
    if words.split() == prompt.split():
        return SavedNativeAsk(position, words)
    # The route name can change between formatting the message and saving the Ask.
    if prompt.startswith("For: ") and words.split() == prompt.partition("\n")[2].split():
        return SavedNativeAsk(position, words)
    return None


def restore_review_ask_save(delivery: MessageDelivery, status: DeliveryStatus, intent: DeliveryIntent,
                            question: OpenQuestion) -> tuple[MessageDelivery, OpenQuestion]:
    """Restore the Ask slot from a confirmed save receipt."""
    page, row = delivery.page, delivery.row
    if not isinstance(page, UserQuestionPage) or "scoped_reply" in page.saved:
        return delivery, question
    with status.locked():
        slots = status.slots(page, row)
        metadata = status.metadata_page(page)
        if (intent not in slots.intents() or review_open_question(page, slots, intent) != question
                or not isinstance(metadata, UserQuestionPage) or metadata.saved["saved"]
                or metadata.saved["message"] != delivery.message):
            return delivery, question
        confirmed, reference = status.read_review_save_receipt(page, row, intent)
        if not confirmed or not reference:
            return delivery, question
        ask = saved_native_ask(metadata, question)
        if ask is None or ask.reference(question.question_id) != reference:
            return delivery, question
        page = replace(metadata, saved={**metadata.saved, "saved": True, "review_ask": reference, "question_text": ask.text})
        question = replace(question, text=ask.text)
        status.write_slots(page, row, replace(slots, question=question))
        return replace(delivery, page=page), question


def scoped_reply_message(key: str, prefix: str = "") -> OutboundReviewMessage:
    """Build the answer command of a New item, and the guide of a new report on the List.

    With no List item, the command names the full key.
    That command names the wait after a follow-up, so an earlier command cannot answer the follow-up.
    A New item on the List with no open wait gets no command.
    """
    from scripts.review_links import review_submissions

    if (reply := review_submissions.list_reply(key)) is not None:
        return OutboundReviewMessage(prefix + reply.text if reply.text else prefix.rstrip())
    wait = review_submissions.sent_item(key).wait
    first = new_item_dialog.read_submission_key(key).item_id
    return OutboundReviewMessage(prefix + reply_command(key, question_record.wait_id(first, wait) if wait > 1 else ""))


class ReportAwaitingList(OSError):
    """Keep the first notice until its current report and List row are available."""


def require_report_list_item(record: investigation.Investigation
                             ) -> list_destination.ListDestination | investigation.NoListDestination:
    """Require the List row for a native report."""
    destination = record.list_destination
    if not record.belongs_on_list:
        return destination
    if not isinstance(destination, list_destination.ListDestination):
        raise ReportAwaitingList("The report still needs a List item.")
    try:
        matches = investigation.list_destination_has_submission(destination, record.submission_scope)
    except (OSError, ValueError) as error:
        raise ReportAwaitingList("The List item is unavailable.") from error
    if not matches:
        raise ReportAwaitingList("The List item does not match the report.")
    return destination


def list_report_delivery_prefix(record: investigation.Investigation, prefix: str) -> str:
    """Open the report evidence on the List."""
    destination = require_report_list_item(record)
    if not isinstance(destination, list_destination.ListDestination):
        return prefix
    text, studio, evidence = prefix.rpartition("\n\nEvidence in Studio\n")
    if not studio:
        text, separator, evidence = prefix.rpartition("\n\nEvidence in Review\n")
        if not separator:
            return prefix
    try:
        route = urlsplit(evidence)
        if studio:
            query = parse_qs(route.query)
            card = urlsplit(query.get("at.studio", [""])[0])
            if (route.path != f"/{CONSOLE_FOLDER}/" or query.get("page") != ["studio"]
                    or card.netloc or card.path != new_item_dialog.STUDIO_CARD_PATH):
                return prefix
            item_key = parse_qs(card.query).get("body", [])
        else:
            if route.path != f"/{CONSOLE_FOLDER}/review.html":
                return prefix
            item_key = parse_qs(route.fragment).get("item", [])
    except ValueError:
        return prefix
    if (not route.netloc or len(item_key) != 1
            or re.fullmatch(r"investigation/[^/]+/" + re.escape(record.id), item_key[0]) is None):
        return prefix
    place = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment(destination.keeper, destination.number)
    target = urlsplit(console_paths.console_place_url("studio", place) if studio else place)
    url = route._replace(path=target.path, query=target.query, fragment=target.fragment)
    return text + "\n\nEvidence on the List\n" + url.geturl()

def answered_submission_notice(page: ReviewPage) -> bool:
    """The new-item notice names an item that no longer waits for a reply."""
    from scripts.review_links import review_submissions

    if not isinstance(page, ReviewMessagePage):
        return False
    request = page.saved.get("submission_request", "").removesuffix(ASSIGNEE_ROW_SUFFIX)
    for kind in new_item_dialog.SubmissionKind:
        try:
            recipient = new_item_dialog.request_recipient(kind, request)
        except record_store.SubmissionError:
            continue
        try:
            with review_submissions.submission_for_delivery(
                    review_submissions.SubmissionAddress(kind, recipient, request)) as located:
                return isinstance(located, review_submissions.LocatedSubmission) and not located.saved().awaiting_reply
        except (OSError, ValueError) as error:
            print(f"review-links delivery {page.rows[0]}: item state unknown: {error}", file=sys.stderr)
            return False
    return False


def outbound_review_message(delivery: MessageDelivery) -> OutboundReviewMessage:
    """Check the delivery against the current native note, then build its answer command."""
    from scripts.review_links import review_submissions

    page = delivery.page
    scoped = page.saved.get("scoped_reply") if isinstance(page, (ReviewMessagePage, UserQuestionPage)) else None
    if scoped is None:
        return OutboundReviewMessage(delivery.message)
    prefix, separator, command = delivery.message.rpartition("\n")
    if command != reply_command(scoped["key"]):
        raise ValueError("The saved Review reply command does not match its key.")
    key = scoped["key"]
    if (isinstance(page, ReviewMessagePage) and page.saved.get("submission_request")
            and key.startswith(("submission/bug/", "submission/investigation/"))):
        try:
            with review_submissions.scoped_submission(new_item_dialog.read_submission_key(key)) as current:
                details = current.details
                if isinstance(current.record, investigation.Investigation):
                    prefix = list_report_delivery_prefix(current.record, prefix)
        except review_submissions.SavedSubmissionMissing as error:
            raise ReportAwaitingList("The current report is unavailable.") from error
    else:
        details = review_submissions.current_reply_details(key)
    if not new_item_dialog.matches_reply_reference(details, scoped_reply_exchange(scoped)):
        raise reply_tokens.UnavailableReplyWait("This message is for an earlier reply, so it was not sent.")
    return scoped_reply_message(key, prefix + separator)


def _fail_review_question(status: DeliveryStatus, delivery: MessageDelivery, intent: DeliveryIntent,
                          question: OpenQuestion, failures: list[DeliveryFailure], *, send_again: bool) -> FailedDelivery:
    """Save the failure and send one alert for each attempt."""
    page, row = delivery.page, delivery.row
    previous = status.failed_delivery(page, row)
    if isinstance(previous, FailedDelivery) and previous.attempt == intent.attempt:
        reason = failures[-1].error
    else:
        reason = _alert_question_failure(status, delivery, failures, studio=studio_review_delivery(page))
    refusal = FailedDelivery(intent.attempt, page.review_list, row, failures[-1].error)
    try:
        with status.locked():
            slots = status.slots(page, row)
            if intent in slots.intents() and review_open_question(page, slots, intent) == question:
                try:
                    status.record_result_locked(delivery, refusal, (), question_id=question.question_id)
                except (OSError, ValueError) as failure:
                    reason += f" (result write failed: {failure})"
                    # Keep the refusal on the card even if the full result write fails.
                    fields = status.closeout_fields(page, row)
                    fields["question_dispatch"] = {"attempt": intent.attempt, "state": "failed",
                                                   "question_id": question.question_id, "error": refusal.last_error}
                    fields["failed_delivery"] = {"attempt": intent.attempt, "row": row, "last_error": refusal.last_error,
                                                 "review_list": str(page.review_list.resolve())}
                    status.write_closeout(status.closeout_path(page, row), fields)
                if not send_again:
                    status.finish_intent_locked(delivery, slots, intent)
    except (OSError, ValueError) as failure:
        reason += f" (result write failed: {failure})"
    _question_error(row, ValueError(reason))
    return refusal


def _watch_message(status: DeliveryStatus, delivery: MessageDelivery, recipients: tuple[staff.StaffId, ...]) -> bool:
    """Return True when the watch is saved. Without it, no later alert occurs."""
    watch = cast(Callable[[DeliveryStatus, MessageDelivery, tuple[staff.StaffId, ...]], None],
                 import_module("scripts.review_links.receipt_alert").watch_message)
    try:
        watch(status, delivery, recipients)
    except (OSError, ValueError, TypeError, KeyError) as error:
        status.report_delivery_error(status.path(delivery.page, delivery.row), error)
        return False
    return True


def deliver_review_question(delivery: MessageDelivery, status: DeliveryStatus, intent: DeliveryIntent,
                            question: OpenQuestion) -> DeliveryOutcome:
    """Send the saved question to each recipient. Keep it for a resend until each recipient has it."""
    page, row = delivery.page, delivery.row
    studio = studio_review_delivery(page)
    started = False
    finished = False
    outbound = OutboundReviewMessage(delivery.message)
    key = review_delivery_key(page.review_list, row, intent.attempt)

    def authorize() -> None:
        nonlocal started, finished, outbound
        with status.locked():
            slots = status.slots(page, row)
            if intent not in slots.intents() or review_open_question(page, slots, intent) != question:
                raise StaleQuestionAttempt("The Review question has changed.")
            if not studio:
                check_review_question_source(page, row, question)
            metadata = status.metadata_page(page)
            if isinstance(metadata, (ReviewMessagePage, UserQuestionPage)):
                if metadata.saved["message"] != delivery.message:
                    raise ValueError("The saved Review message does not match this delivery.")
                if not metadata.saved["saved"] and not status.has_review_save_receipt(page, row, intent):
                    raise ValueError("The Review question save is unconfirmed.")
            if studio and isinstance(page, UserQuestionPage):
                outbound = OutboundReviewMessage(studio_question_message(delivery, status),
                                                 review_ask=page.saved.get("review_ask", ""))
            else:
                outbound = outbound_review_message(delivery)
            if (not studio and isinstance(page, UserQuestionPage) and page.saved.get("kind") == "question"
                    and "scoped_reply" not in page.saved):
                reference = page.saved.get("review_ask", "")
                if not reference and (ask := saved_native_ask(page, question)) is not None:
                    reference = ask.reference(question.question_id)
                outbound = replace(outbound, review_ask=reference)
            if not started:
                if not status.start_review_dispatch_locked(delivery, slots, intent, question=True):
                    finished = True
                    raise StaleQuestionAttempt("The Review question has a delivery result.")
                started = True

    def send(recipient: staff.StaffId | MissingRecipient) -> DeliveryFailure | QuestionSendState:
        if isinstance(recipient, MissingRecipient):
            return DeliveryFailure(recipient, "no showrunner to send to")
        try:
            with unrouted_alert.limited_list_sends():
                outcome = outbound.send(recipient, SENDER, key)
        except Exception as error:
            return DeliveryFailure(recipient, str(error))
        if (isinstance(outcome, DeliveryUnconfirmed) and outcome.held and outcome.needs_staff_receipt
                and _watch_message(status, delivery, (recipient,)) and outcome.kept):
            # The sender keeps the words for this person, and the watch alerts if no receipt arrives.
            return QuestionSendState.QUEUED
        return QuestionSendState.UNKNOWN if isinstance(outcome, DeliveryUnconfirmed) else QuestionSendState.SENT

    try:
        if not studio:
            delivery, question = restore_review_ask_save(delivery, status, intent, question)
        page = delivery.page
        recipients: tuple[staff.StaffId | MissingRecipient, ...] = delivery.recipients or (MissingRecipient(),)
        failures: list[DeliveryFailure] = []
        states: set[QuestionSendState] = set()
        error: Exception | None = None
        try:
            with exclusive(question_record.lock_path(page.review_list, question.question_id)):
                for recipient in dict.fromkeys(recipients):
                    authorize()
                    outcome = send(recipient)
                    if isinstance(outcome, DeliveryFailure):
                        failures.append(outcome)
                    else:
                        states.add(outcome)
        except Exception as failure:
            error = failure
        if isinstance(error, StaleQuestionAttempt):
            if finished and intent.kind == "verdict":
                status.send_pending_alerts(status.closeout_path(page, row))
            return DeliveryUnconfirmed()
        if (isinstance(error, ClosedQuestionSource)
                or isinstance(error, FileNotFoundError) and not page.review_list.exists()):
            with status.locked():
                slots = status.slots(page, row)
                if intent in slots.intents() and review_open_question(page, slots, intent) == question:
                    status.finish_intent_locked(delivery, slots, intent)
            return DeliveryUnconfirmed()
        if isinstance(error, reply_tokens.UnavailableReplyWait):
            _question_error(row, error)
            status.keep_unsent_question(delivery)
            return DeliveryUnconfirmed()
        if studio and error is not None and not started:
            _question_error(row, error)
            return defer_studio_review(status, delivery, intent, [DeliveryFailure(recipients[0], str(error))])
        # The sender refuses the key after all relay tries. A question that does not match its record cannot go out.
        send_again = isinstance(error, OSError) or any(not relay_failed(failure.error) for failure in failures)
        if error is not None and not failures:
            failures = [DeliveryFailure(MissingRecipient(), " ".join(str(error).splitlines()))]
        if failures:
            refusal = _fail_review_question(status, replace(delivery, message=outbound.text), intent, question, failures,
                                            send_again=send_again)
            if send_again:
                status.keep_unsent_question(delivery)
            return refusal
        with status.locked():
            slots = status.slots(page, row)
            if intent not in slots.intents() or review_open_question(page, slots, intent) != question:
                return DeliveryUnconfirmed()
            if QuestionSendState.UNKNOWN in states:
                # The person can have the words. The question thread sends the same key again until a receipt arrives.
                status.keep_unsent_question(delivery)
                return DeliveryUnconfirmed()
            queued = QuestionSendState.QUEUED in states
            if not queued:
                if intent.kind == "question":
                    status.write_save_receipt(page, row, intent)
                status.record_result_locked(delivery, NoFailedDelivery(), question_id=question.question_id)
            status.finish_intent_locked(delivery, slots, intent)
        return DeliveryUnconfirmed() if queued else DeliveryConfirmed()
    except (OSError, ValueError) as failure:
        _question_error(row, failure)
        status.keep_unsent_question(delivery)
        return DeliveryUnconfirmed()
    finally:
        status.release_owned_claims((delivery.attempt,))


def deliver(delivery: MessageDelivery | NoMessageDelivery, status: DeliveryStatus) -> None:
    """Deliver each saved message and report exhausted attempts to its showrunner."""
    _ = deliver_with_outcome(delivery, status)


def legacy_superseded_ask_message(original: str, current_words: str, command: str) -> str:
    return original + SUPERSEDED_ASK_NOTICE + current_words + CURRENT_ASK_REPLY_HEADING + command


def delayed_ask_message(original: str, command: str) -> str:
    return original + SUPERSEDED_ASK_NOTICE.rstrip("\n") + ASK_REPLY_HEADING + command


def read_delivery_question(source: Path, owner: str = "") -> update_registration.QuestionRecord:
    """Report unreadable Questions as delivery errors."""
    try:
        # TEMPORARY: removed in List 2973 phase 4
        return update_registration.read_question_record(source, owner)
    except (update_registration.RegistrationFailure, update_registration.InputError) as error:
        raise OSError(str(error)) from error


def without_ask_routing_line(message: str, header: str) -> str:
    prefix = header + "For: "
    if message.startswith(prefix):
        return header + message.removeprefix(prefix).partition("\n")[2]
    return message


def review_ask_text(title: str, unit: str, words: str) -> str:
    route = f"\nFor: {unit}" if unit else ""
    return REVIEW_ASK_LEAD + title + route + "\n" + words.strip()


def native_ask_route_unit(record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> str:
    if "review_submission" in record.item:
        return ""
    try:
        scope = update_registration.question_scope(record.owner, members)
        return update_registration.question_relay(record, scope, update_registration.QuestionStaff.for_record(members)).unit
    except (OSError, ValueError, Refusal, update_registration.RegistrationFailure):
        return ""


def stored_ask_words(page: UserQuestionPage) -> str:
    """Read Ask words from an older message without a separate copy."""
    message, _, _ = page.saved["message"].rpartition(ASK_REPLY_HEADING)
    header = REVIEW_ASK_LEAD + page.saved["question"] + "\n"
    if not message.startswith(header):
        return message.partition("\n")[2]
    words = message.removeprefix(header)
    if not words.startswith("For: "):
        return words
    try:
        record = read_delivery_question(page.review_list, page.saved["owner"])
    except (OSError, ValueError):
        return words
    if unit := native_ask_route_unit(record, staff.snapshot()):
        return words.removeprefix(f"For: {unit}\n")
    return words


def current_studio_alert_message(message: str, source: Path) -> str:
    """Remove an expired reply command from a pending Studio alert."""
    _, _, ask = message.partition(f"\n{DELIVERY_ALERT_HANDOFF}\n")
    if ask.startswith(REVIEW_ASK_LEAD):
        words, heading, command = message.rsplit("\n", 2)
        if (f"\n{heading}\n" in (ASK_REPLY_HEADING, CURRENT_ASK_REPLY_HEADING)
                and command.startswith(reply_command("").partition(" --item ")[0] + " --item question/")):
            record = read_delivery_question(source)
            if record.status == "closed":
                return words + ASK_CLOSED_NOTICE
    return message


def studio_question_message(delivery: MessageDelivery, status: DeliveryStatus) -> str:
    """Keep the Ask's reply command while the native Question accepts replies."""
    page, message = delivery.page, delivery.message
    if not isinstance(page, UserQuestionPage) or page.saved.get("kind") != "question":
        return message
    question_id = page.saved.get("question_id", "")
    slots = status.slots(page, page.review_list.stem)
    question = slots.question
    words, separator, command = message.rpartition(ASK_REPLY_HEADING)
    if not separator:
        return message
    if isinstance(question, OpenQuestion) or question_id in slots.earlier_questions:
        record = read_delivery_question(page.review_list, page.saved["owner"])
        if record.status == "open":
            if isinstance(question, OpenQuestion) and question.question_id == question_id:
                return message
            if f" --question {shlex.quote(question_id)} " in command:
                return delayed_ask_message(words, command)
    return words + ASK_CLOSED_NOTICE


def defer_studio_review(status: DeliveryStatus, delivery: MessageDelivery, intent: DeliveryIntent,
                        failures: list[DeliveryFailure]) -> DeliveryUnconfirmed:
    page, row = delivery.page, delivery.row
    retry = True
    try:
        with status.locked():
            if intent not in status.slots(page, row).intents():
                retry = False
                return DeliveryUnconfirmed()
            try:
                message = studio_question_message(delivery, status)
            except OSError:
                words, _, _ = delivery.message.rpartition(ASK_REPLY_HEADING)
                message = words + "\n\nThe Question status is unavailable."
            status.record_studio_failure_locked(delivery, failures, 1, message=message)
    except (OSError, ValueError) as error:
        print(f"review-links delivery alert {row}: {error}", file=sys.stderr)
    finally:
        status.release_owned_claims((delivery.attempt,))
        if retry and isinstance(page, UserQuestionPage) and page.saved.get("kind") == "question":
            status.keep_unsent_question(delivery)
        elif retry:
            status.defer_studio_notice(status.path(page, row), delivery)
    status.send_pending_alerts(status.closeout_path(page, row))
    return DeliveryUnconfirmed()


def deliver_with_outcome(delivery: MessageDelivery | NoMessageDelivery, status: DeliveryStatus) -> DeliveryOutcome:
    """Send the message and return the result of this attempt."""
    if isinstance(delivery, NoMessageDelivery):
        return DeliveryUnconfirmed()
    if isinstance(delivery, PageQuestionSend):
        return deliver_page_question(delivery, status)
    tracked_review = False
    page = delivery.page
    studio = studio_review_delivery(page)
    confirm = studio or (isinstance(page, ReviewMessagePage) and page.needs_confirmation())
    with status.locked():
        slots = status.slots(delivery.page, delivery.row)
        ownership = status.request_attempts.get(delivery.attempt)
        if ownership is not None and ownership.state == "sending":
            return DeliveryUnconfirmed()
        intent = next((intent for intent in slots.intents() if intent.attempt == delivery.attempt), None)
        if intent is None:
            _ = status.request_attempts.pop(delivery.attempt, None)
            return DeliveryUnconfirmed()
        question = review_open_question(page, slots, intent)
        if isinstance(question, NoQuestion) and isinstance(page, UserQuestionPage) and page.saved.get("kind") == "question":
            status.finish_intent_locked(delivery, slots, intent)
            _ = status.request_attempts.pop(delivery.attempt, None)
            return DeliveryUnconfirmed()
        if isinstance(question, NoQuestion):
            if isinstance(page, ReviewMessagePage) and delivery.row.startswith(IMAGE_QUESTION_ROW_PREFIX):
                previous = status.image_question_dispatch(page, delivery.row)
                unconfirmed = (not isinstance(previous, NoImageQuestionDispatch) and previous["state"] != "accepted"
                               and isinstance(status.failed_delivery(page, delivery.row), NoFailedDelivery))
                started = replace(page, saved={**page.saved, "image_question_dispatch": {
                    "attempt": delivery.attempt, "state": "started_after_unconfirmed" if unconfirmed else "started"}})
                status.write_slots(started, delivery.row, slots.updated("verdict", NoDelivery()))
            else:
                tracked_review = isinstance(page, (ReviewMessagePage, UserQuestionPage)) and intent.kind == "verdict"
                if tracked_review:
                    _ = status.request_attempts.pop(delivery.attempt, None)
                    if not status.start_review_dispatch_locked(delivery, slots, intent):
                        return DeliveryUnconfirmed()
        status.request_attempts[delivery.attempt] = AttemptOwnership(status.path(page, delivery.row), "sending")
    if isinstance(question, OpenQuestion):
        return deliver_review_question(delivery, status, intent, question)
    change_verdict = intent.kind == "verdict" and not isinstance(page, (ReviewMessagePage, UserQuestionPage))
    kept: set[staff.StaffId] = set()
    held: set[staff.StaffId] = set()
    try:
        outbound = outbound_review_message(delivery)
    except ReportAwaitingList as error:
        status.release_owned_claims((delivery.attempt,))
        print(f"review-links delivery {delivery.row}: {error}", file=sys.stderr)
        return DeliveryUnconfirmed()
    except (OSError, ValueError) as error:
        reason = " ".join(str(error).splitlines())
        failures = [DeliveryFailure(recipient, reason) for recipient in delivery.recipients]
        if not failures:
            failures = [DeliveryFailure(MissingRecipient(), reason)]
    else:
        key = review_delivery_key(page.review_list, delivery.row, delivery.attempt)

        pending: set[staff.StaffId] = set()
        failures = (send_once(SENDER, delivery.recipients, outbound.text, key=key,
                              confirm=confirm, pending_recipients=pending,
                              kept_recipients=kept, accept_kept_staff=change_verdict,
                              held_recipients=held) if delivery.recipients
                    else [DeliveryFailure(MissingRecipient(), "no showrunner to send to")])
        # A PENDING result lacks the handoff that KEPT and QUEUED prove.
        failures += [DeliveryFailure(recipient, "The sender has not confirmed delivery.") for recipient in sorted(pending)]
    waiting = tuple(failure.recipient for failure in failures if isinstance(failure, UnconfirmedDelivery)
                    and failure.held and isinstance(failure.recipient, str))
    # The sender already alerts for an ended group. Keep the reply open for a receipt.
    remaining = [failure for failure in failures
                 if not isinstance(failure, UnconfirmedDelivery) or not failure.not_arrived]
    if failures and not remaining:
        if held:
            _ = _watch_message(status, delivery, tuple(sorted(held)))
        status.release_owned_claims((delivery.attempt,))
        if studio:
            status.defer_studio_notice(status.path(page, delivery.row), delivery)
        return DeliveryUnconfirmed(held=True)
    failures = remaining
    if failures and tracked_review and all(isinstance(failure, UnconfirmedDelivery) and failure.held for failure in failures):
        status.mark_review_held(replace(delivery, recipients=waiting))
    elif held and not _watch_message(status, delivery, tuple(sorted(held))):
        held.clear()
    if (all(isinstance(failure, UnconfirmedDelivery) for failure in failures)
            and any(isinstance(failure, UnconfirmedDelivery) and failure.needs_staff_receipt for failure in failures)):
        status.release_owned_claims((delivery.attempt,))
        if studio:
            status.defer_studio_notice(status.path(page, delivery.row), delivery)
        return DeliveryUnconfirmed(needs_staff_receipt=True)
    if studio and failures and not any(relay_failed(failure.error) for failure in failures):
        return defer_studio_review(status, delivery, intent, failures)
    result = (FailedDelivery(delivery.attempt, delivery.page.review_list, delivery.row, failures[-1].error)
              if failures else NoFailedDelivery())
    # The receipt watch handles held recipients. Keep the original result for the page.
    alert_failures = [failure for failure in failures if failure.recipient not in held]
    showrunners_for_alert: tuple[AlertTarget, ...] = delivery.alert_recipients
    if alert_failures and isinstance(page, (ReviewMessagePage, UserQuestionPage)):
        try:
            showrunners_for_alert = review_alert_showrunners(staff.StaffId(page.saved["owner"]))
        except (OSError, ValueError) as error:
            print(f"review-links delivery alert {delivery.row}: {error}", file=sys.stderr)
            showrunners_for_alert = ()
    change_verdict = change_verdict and bool(showrunners_for_alert)
    alerts = (pending_delivery_alerts(delivery, alert_failures, 1, showrunners_for_alert, retry_on_restart=change_verdict)
              if tracked_review or change_verdict else ())
    try:
        status.record(delivery, result, alerts=alerts)
    except (OSError, ValueError) as error:
        if isinstance(result, FailedDelivery) and not confirm:
            raise
        print(f"review-links delivery result {delivery.row}: {error}", file=sys.stderr)
        # Recovery uses the same message key for the saved intent.
        if kept and not isinstance(result, FailedDelivery):
            return DeliveryUnconfirmed(held=True, kept=True)
        return result if isinstance(result, FailedDelivery) else DeliveryConfirmed()
    if alerts:
        status.send_pending_alerts(status.closeout_path(delivery.page, delivery.row))
    if not change_verdict:
        for failure in alert_failures:
            recipients = tuple(recipient for recipient in showrunners_for_alert if recipient != failure.recipient)
            if not tracked_review or not recipients:
                _ = alert_delivery_failures([failure], 1, source=delivery.page.review_list, row=delivery.row,
                                            message=delivery.message, recipients=recipients, attempt=delivery.attempt)
    if kept and not isinstance(result, FailedDelivery):
        return DeliveryUnconfirmed(held=True, kept=True)
    return result if isinstance(result, FailedDelivery) else DeliveryConfirmed()


def pending_delivery_alerts(delivery: MessageDelivery, failures: list[DeliveryFailure], tries: int,
                            recipients: tuple[AlertTarget, ...], *,
                            retry_on_restart: bool = False) -> tuple[SavedReviewAlert, ...]:
    source, row = delivery.page.review_list, delivery.row
    alerts: list[SavedReviewAlert] = []
    for failure in failures:
        targets = tuple(target for target in recipients if target != failure.recipient)
        if not targets and retry_on_restart:
            targets = recipients
        if not targets:
            continue
        key = review_delivery_key(source, row, delivery.attempt, purpose=f"alert:{failure.recipient}")
        message = delivery_failure_alert(failure, tries, source, row, delivery.message)
        for target in targets:
            if isinstance(target, staff.Duty):
                alert = PendingDutyAlert(duty=target.value, key=key, message=message, retry_on_restart=retry_on_restart)
                if isinstance(failure.recipient, str):
                    alert["excluded_recipient"] = failure.recipient
                alerts.append(alert)
            else:
                alerts.append(PendingDeliveryAlert(recipient=target, key=key, message=message,
                                                   retry_on_restart=retry_on_restart))
    return tuple(alerts)


def delivery_failure_alert(failure: DeliveryFailure, tries: int, source: Path, row: str, message: str,
                           title: str = "Change review delivery needs attention") -> str:
    target = "no recipient" if isinstance(failure.recipient, MissingRecipient) else failure.recipient
    return "\n".join((title, f"List: {source}", f"Row: {row}", f"Recipient: {target}", f"Tries: {tries}",
                      f"Last error: {failure.error}", DELIVERY_ALERT_HANDOFF, message))


def alert_delivery_failures(failures: list[DeliveryFailure], tries: int, *, source: Path, row: str,
                            message: str, recipients: tuple[AlertTarget, ...],
                            attempt: str, title: str = "Change review delivery needs attention",
                            errors: tuple[type[Exception], ...] = SEND_ERRORS, question: bool = False,
                            allow_failed_recipient: bool = False) -> bool:
    reached = False
    routes: list[duty_alert.Recipient] = []
    for recipient in recipients:
        try:
            routes.append(alert_recipient(recipient))
        except (OSError, ValueError) as error:
            if question:
                raise
            print(f"review-links delivery alert {row}: {error}", file=sys.stderr)
    question_error: Exception | None = None
    for failure in failures:
        alert = delivery_failure_alert(failure, tries, source, row, message, title)
        targets = tuple(route for route in routes if alert_route_allowed(route, failure.recipient))
        if allow_failed_recipient and not targets:
            targets = tuple(routes[:1])
        if question and not targets:
            # The alert has its own key. The only showrunner can receive it.
            targets = tuple(routes) or (duty_alert.configured(conf.read("review_links"), "unrouted_alert_recipient", staff.snapshot()),)
        if question:
            targets = targets[:1]
        if not targets:
            print(f"review-links delivery {row}: {failure.error}; no separate showrunner for the alert", file=sys.stderr)
        key = review_delivery_key(source, row, attempt, purpose=f"alert:{failure.recipient}")
        for route in targets:
            try:
                if not isinstance(send_to_staff(route.staff_id, SENDER, route.message(alert), key=key,
                                                purpose="alert"), DeliveryUnconfirmed):
                    reached = True
            except errors as error:
                if question:
                    question_error = error
                print(f"review-links delivery alert {row}: " + " ".join(str(error).splitlines()), file=sys.stderr)
    if question_error is not None:
        raise question_error
    return reached


def recover_verdict_cleanups(status: DeliveryStatus, intents: tuple[Path, ...],
                             unreadable: set[Path], *, stopping: Callable[[], bool] = lambda: False) -> set[Path]:
    """Finish each durable verdict and return the deliveries that must wait."""
    unready: set[Path] = set()
    for intent in intents:
        if stopping():
            break
        if intent.is_symlink():
            continue
        try:
            with status.locked():
                cleanup = change_review.PendingVerdictCleanup.load(intent)
                listing = cleanup.path
                if listing in unreadable:
                    continue
                path = change_routing.delivery_path(status.root, listing, cleanup.row)
                with change_review.checked_review_write(listing, status.root, lambda: None):
                    if any(ownership.row_file == path for ownership in status.request_attempts.values()):
                        continue
                    if cleanup.work is not change_review.VerdictWork.CLOSEOUT:
                        if cleanup.work is not change_review.VerdictWork.SCRATCH:
                            cleanup.retry_commit()
                        if cleanup.work is change_review.VerdictWork.COMMIT:
                            continue
                    try:
                        with item_changes.named((item_changes.row_key(listing, cleanup.row),)):
                            snapshot = change_review.review_snapshot(listing, selected_rows=frozenset({cleanup.row}))
                    except (OSError, ValueError, change_review.ChangeReviewError) as error:
                        unreadable.add(listing)
                        print(f"review-links recovery {listing}: {error}", file=sys.stderr)
                        continue
                    target = cleanup.list_target
                    if target is None:
                        saved = any(row['#'] == cleanup.row and row['Verdict'] == cleanup.verdict for row in snapshot.reviewed)
                    else:
                        saved = any(row['#'] == cleanup.row and
                                    change_review.linked_verdict_for_attempt(row, target.attempt) == cleanup.verdict
                                    for row in (*snapshot.pending, *snapshot.reviewed))
                    if not saved:
                        intent.unlink(missing_ok=True)
                        continue
                    try:
                        if cleanup.work is change_review.VerdictWork.CLOSEOUT:
                            cleanup.confirm_durability()
                            apply_saved_linked_verdict(cleanup, status)
                    except change_review.VerdictDurabilityUnconfirmed as error:
                        unready.add(path)
                        print(f"review-links recovery {intent.name}: {error}", file=sys.stderr)
                        continue
            for line in finish_saved_verdict(cleanup, status):
                print(f"review-links {line}", file=sys.stderr)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, change_review.ChangeReviewError) as error:
            print(f"review-links recovery {intent.name}: {error}", file=sys.stderr)
    return unready


def deliver_unsent_review_question(delivery: MessageDelivery, status: DeliveryStatus) -> None:
    """Send a kept Review question again. An answered or replaced question does not go again."""
    page, row = delivery.page, delivery.row
    with status.locked():
        slots = status.slots(page, row)
        intent = next((intent for intent in slots.intents() if intent.attempt == delivery.attempt), None)
        if intent is None:
            return
        if isinstance(review_open_question(page, slots, intent), NoQuestion):
            status.finish_intent_locked(delivery, slots, intent)
            return
    deliver(delivery, status)


@item_changes.session
def recover_change_slots(status: DeliveryStatus, listing: Path, row: str, fields: StoredDeliverySlots) -> DeliverySlots:
    """Finish a new handoff or remove the pending delivery of a completed handoff."""
    raw = decode_change_delivery(fields)
    if not item_changes.moved() or not raw.intents():
        return decode_change_delivery(change_history_fields(listing, row, fields))
    key = item_changes.row_key(listing, row)
    holder = item_changes.holder(key)
    if holder is item_changes.NoChangeHolder.ABSENT:
        return raw
    item = holder.item
    details = cast(new_records.ChangeDetails, item.record_details[key])
    new_validation = (isinstance(raw.validation, DeliveryIntent) and not item_changes.pending_validation(details)
                      and raw.validation.attempt != details.get("validation", {}).get("completed_validation"))
    question = raw.question
    new_question = (isinstance(question, OpenQuestion) and isinstance(question.delivery, DeliveryIntent)
                    and not any(pair.source_key == key and pair.exchange_id == "question:" + question.question_id
                                for pair in item.filed_exchanges))
    if new_validation or new_question:
        save_change_slots(listing, row, fields)
    current = decode_change_delivery(change_history_fields(listing, row, fields))
    if current != raw:
        status.write_slots(ReviewPage(listing, listing, (row,), ""), row, current)
    return current


@dataclass(frozen=True)
class ChangeRecovery:
    """The change lists of one recovery, and the delivery files that can hold unfinished work."""

    snapshots: dict[Path, change_review.ReviewListSnapshot]
    unfinished: frozenset[Path]


@dataclass(frozen=True)
class RecoverySelection:
    """Use the same table revision for routing and for the selected changes."""

    tables: dict[Path, change_review.ReviewListSnapshot]
    numbers: dict[Path, set[str]]

    def snapshot(self, listing: Path) -> change_review.ReviewListSnapshot:
        table = self.tables[listing]
        numbers = self.numbers[listing]
        if not numbers:
            return change_review.ReviewListSnapshot(table.text, [], [])
        rows = item_changes.selected_rows(listing, numbers)
        pending = [row for row in rows if not row.get("Verdict")]
        reviewed = [row for row in rows if row.get("Verdict")]
        # After the move, only rows without a holder come from the table. They belong to history.
        for row in (*table.pending, *table.reviewed):
            if row["#"] in numbers:
                key = item_changes.row_key(listing, row["#"])
                if item_changes.holder(key) is item_changes.NoChangeHolder.ABSENT:
                    reviewed.append(row)
        return change_review.ReviewListSnapshot(table.text, pending, reviewed)


class FullRecovery(Enum):
    REQUIRED = "the delivery files need a full review read"


def _needs_recovery(path: Path) -> bool:
    try:
        fields = delivery_state.read_fields(path)
        if decode_change_delivery(fields).intents():
            return True
        # An exchange can supply missing question text. Only the file can supply its delivery attempt.
        question = fields.get("question")
        if isinstance(question, dict):
            saved = cast(dict[str, object], question)
            if (not isinstance(saved.get("answer"), str)
                    and isinstance(delivery_state.decode_slot(saved.get("delivery"), "question"), DeliveryIntent)):
                return True
        # Removing a closed question or a completed validation can expose a legacy attempt.
        if fields.get("kind") == "validation":
            return isinstance(delivery_state.decode_validation(fields), DeliveryIntent)
        return fields.get("kind") == "verdict" and isinstance(delivery_state.decode_slot(fields, "verdict"), DeliveryIntent)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return True


def recovery_selection(root: Path, folder: Path, paths: frozenset[Path], unreadable: set[Path],
                       stopping: Callable[[], bool]) -> RecoverySelection | FullRecovery:
    from scripts.production import the_list

    if unreadable:
        return FullRecovery.REQUIRED
    tables: dict[Path, change_review.ReviewListSnapshot] = {}
    numbers: dict[Path, set[str]] = {}
    resolved: dict[str, Path] = {}
    checked: dict[Path, bool] = {}

    def has_delivery(name: str, number: str) -> bool:
        listing = folder / name
        if name not in resolved:
            resolved[name] = listing.resolve()
        path = root / change_routing.delivery_name(resolved[name], number)
        if path not in paths or path.is_symlink():
            return False
        if path not in checked:
            checked[path] = _needs_recovery(path)
        if checked[path]:
            numbers.setdefault(listing, set()).add(number)
        return True

    validations = the_list.change_review_rows(has_delivery)
    if not isinstance(validations, dict):
        return FullRecovery.REQUIRED
    listings = dict.fromkeys([*folder.glob(change_review.PREFIX+"*.md"), *(folder / name for name in validations)])
    for listing in listings:
        if stopping():
            return RecoverySelection({}, {})
        try:
            source = tables[listing] = change_review.source_snapshot(listing)
            numbers.setdefault(listing, set()).update(validations.get(listing.name, ()))
            for row in (*source.pending, *source.reviewed):
                _ = has_delivery(listing.name, row["#"])
        except (OSError, ValueError, change_review.ChangeReviewError):
            # The full read prints the fault once, in list order.
            return FullRecovery.REQUIRED
    return RecoverySelection(tables, numbers)


def read_change_recovery(status: DeliveryStatus, only: change_review.PendingVerdictCleanup | change_review.NoVerdictCleanup,
                         unreadable: set[Path], *, stopping: Callable[[], bool]) -> ChangeRecovery:
    """The caller reads each unfinished change again under its lock."""
    if isinstance(only, change_review.PendingVerdictCleanup):
        paths = frozenset({change_routing.delivery_path(status.root, only.path, only.row)})
        return _read_recovery_rows(status, paths, only, unreadable, stopping)

    paths = status.read_view().paths
    if not paths or stopping():
        return ChangeRecovery({}, frozenset())
    if item_changes.moved():
        selection = recovery_selection(status.root, change_review.lists_directory().resolve(), paths, unreadable, stopping)
        if isinstance(selection, RecoverySelection):
            keys = (item_changes.row_key(path, number) for path, numbers in selection.numbers.items() for number in numbers)
            with item_changes.named(keys):
                return _read_recovery_rows(status, paths, selection, unreadable, stopping)
    return _read_recovery_rows(status, paths, FullRecovery.REQUIRED, unreadable, stopping)


@item_changes.session
def _read_recovery_rows(status: DeliveryStatus, paths: frozenset[Path],
                        selection: RecoverySelection | FullRecovery | change_review.PendingVerdictCleanup,
                        unreadable: set[Path], stopping: Callable[[], bool]) -> ChangeRecovery:
    snapshots: dict[Path, change_review.ReviewListSnapshot] = {}
    unfinished: set[Path] = set()
    if isinstance(selection, RecoverySelection):
        listings: Iterable[Path] = selection.tables
    elif isinstance(selection, change_review.PendingVerdictCleanup):
        listings = (selection.path,)
    else:
        if stopping():
            return ChangeRecovery({}, frozenset())
        folder = change_review.lists_directory().resolve()
        listings = dict.fromkeys([*folder.glob(change_review.PREFIX+"*.md"), *item_changes.paths(folder)])
    for listing in listings:
        if stopping():
            break
        if listing in unreadable:
            continue
        try:
            snapshot = (selection.snapshot(listing) if isinstance(selection, RecoverySelection)
                        else change_review.review_snapshot(listing))
            snapshots[listing] = snapshot
        except (OSError, ValueError, change_review.ChangeReviewError) as error:
            print(f"review-links recovery {listing}: {error}", file=sys.stderr)
            continue
        for row in (*snapshot.pending, *snapshot.reviewed):
            path = change_routing.delivery_path(status.root, listing, row["#"])
            if path not in paths or path.is_symlink():
                continue
            try:
                fields = cast(StoredDeliverySlots, json.loads(path.read_text(encoding="utf-8")))
                if (decode_change_delivery(fields).intents()
                        or decode_change_delivery(change_history_fields(listing, row["#"], fields)).intents()):
                    unfinished.add(path)
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                # The read under the lock reports the fault.
                unfinished.add(path)
    return ChangeRecovery(snapshots, frozenset(unfinished))


def recover_pending(status: DeliveryStatus, *,
                    only: change_review.PendingVerdictCleanup | change_review.NoVerdictCleanup = change_review.NO_VERDICT_CLEANUP,
                    stopping: Callable[[], bool] = lambda: False) -> None:
    """Recover scratch cleanup before the saved deliveries."""
    targeted = isinstance(only, change_review.PendingVerdictCleanup)
    if not targeted:
        for path in status.root.glob(CLOSEOUT_PREFIX + "*.json"):
            if stopping():
                return
            if not path.is_symlink():
                status.send_pending_alerts(path, stopping=stopping)
    intents = (only.intent,) if targeted else tuple(sorted(status.root.glob(change_review.VERDICT_CLEANUP_PREFIX+'*')))
    if not intents and not status.read_view().paths:
        return
    unreadable: set[Path] = set()
    unready = recover_verdict_cleanups(status, intents, unreadable, stopping=stopping)
    if not targeted:
        recover_question_answers(status, stopping=stopping)
        recover_review_messages(status, stopping=stopping)
    if stopping():
        return
    work = read_change_recovery(status, only, unreadable, stopping=stopping)
    snapshots = work.snapshots
    routing: change_routing.StaffRouting | None = None
    for listing, snapshot in snapshots.items():
        for row in (*snapshot.pending, *snapshot.reviewed):
            if stopping():
                return
            if targeted and row["#"] != only.row:
                continue
            path = change_routing.delivery_path(status.root, listing, row["#"])
            if path not in work.unfinished or path in unready or path.is_symlink():
                continue
            recovered_attempts: tuple[str, ...] = ()
            try:
                keys = (item_changes.row_key(listing, row["#"]),)
                with status.locked(), item_changes.named(keys):
                    if any(ownership.row_file == path for ownership in status.request_attempts.values()):
                        continue
                    fields = cast(StoredDeliverySlots, json.loads(path.read_text(encoding="utf-8")))
                    decoded = recover_change_slots(status, listing, row["#"], fields)
                    intents = decoded.intents()
                    if not intents or any(intent.attempt in status.request_attempts for intent in intents):
                        continue
                    verdict = row.get('Verdict', '')
                    if isinstance(intent := decoded.verdict, DeliveryIntent) and intent.attempt.startswith('list-'):
                        verdict = change_review.linked_verdict_for_attempt(
                            answer_row(ReviewPage(listing, listing, (row['#'],), ''), row['#']), intent.attempt,
                        )
                        if not verdict:
                            page = ReviewPage(listing, listing, (row['#'],), '')
                            status.clear_locked(page, row['#'], decoded, 'verdict')
                            decoded = decoded.updated('verdict', NoDelivery())
                    elif isinstance(decoded.verdict, DeliveryIntent) and not verdict:
                        row_id = row["#"]
                        current = change_review.review_snapshot(listing, selected_rows=frozenset({row_id}))
                        row = next((record for record in current.reviewed if record["#"] == row_id), row)
                        verdict = row.get('Verdict', '')
                        if not verdict:
                            record_page = ReviewPage(listing, listing, (row_id,), "")
                            status.clear_locked(record_page, row_id, decoded, "verdict")
                            decoded = decoded.updated("verdict", NoDelivery())
                    intents = tuple(intent for intent in decoded.intents()
                                    if not row.get("Verdict") or intent.kind == "verdict"
                                    or intent.kind == "question" and isinstance(decoded.question, OpenQuestion)
                                    and change_accepts_question_answer(row, decoded.question))
                    recovered_attempts = tuple(intent.attempt for intent in intents)
                    for attempt in recovered_attempts:
                        status.request_attempts[attempt] = AttemptOwnership(path, "claimed")
                if not intents:
                    continue
                if routing is None:
                    routing = list_routing(snapshots)
                assignment = routing.owner_and_production(listing, row)
                owner = assignment.owner
                if isinstance(assignment.production, change_routing.UnavailableProduction):
                    raise ValueError("the production document is not available")
                page = AssignedReviewPage(listing, assignment.production, (row["#"],), "", owner)
                for intent in intents:
                    if stopping():
                        return
                    validation_question = intent.kind == "question" and decoded.validation_requested
                    recipients = intent.recipients
                    if not recipients and (intent.kind == "validation" or validation_question):
                        raise ValueError("the saved validator is unavailable")
                    recipients = recipients or (verdict_recipients(owner, verdict)
                                                if intent.kind == "verdict" else owner.showrunner_recipients)
                    question = decoded.question
                    if intent.kind == "question" and isinstance(question, OpenQuestion):
                        sender = question_sender(recipients) if validation_question else None
                        message = _request_message(page, row, question.question_id, question.text,
                                                   isinstance(question, OpenFeedback), sender=sender)
                    elif intent.kind == "validation":
                        message = validation_message(page, row, intent.attempt, intent.feedback)
                    else:
                        message = review_message(page, row, verdict, f"Merged: {row.get('Merged', '')}",
                                                 f"User feedback: {verdict}")
                    alerts = recipients if validation_question else owner.showrunner_recipients
                    show_delivery_result = intent.kind == "verdict" and test_delivery_recipient(routing.record, recipients)
                    deliver(MessageDelivery(page, row["#"], recipients, message, intent.attempt, alerts,
                                            show_delivery_result=show_delivery_result), status)
            except (OSError, ValueError, KeyError, TypeError, StopIteration, RuntimeError) as error:
                status.report_delivery_error(path, error)
            finally:
                status.release_owned_claims(recovered_attempts)


def stored_record(path: Path) -> object:
    """Read a delivery file that holds one JSON object; raise ValueError for any other value."""
    return delivery_state.read_fields(path)


def recover_deferred_studio_notices(status: DeliveryStatus, *, stopping: Callable[[], bool] = lambda: False) -> None:
    """Retry Studio notices that do not ask a question."""
    for path, delivery in status.take_deferred_studio_notices().items():
        if stopping():
            return
        try:
            deliver(delivery, status)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            _question_error(delivery.row, error)
            status.defer_studio_notice(path, delivery)


def action_words_pending(status: DeliveryStatus, path: Path) -> bool:
    """Return whether the recipient still waits for the saved words of a Review action."""
    try:
        fields = cast(StoredDeliverySlots, stored_record(path))
        saved = fields.get("review_message")
        if saved is None or "action_feedback" not in saved:
            return False
        source = Path(saved["source"])
        page = ReviewMessagePage(source, source.parent, (saved.get("row", source.stem),), "", saved)
        intent = decode_change_delivery(fields).verdict
        if page.delivery_confirmed() or not isinstance(intent, DeliveryIntent):
            return False
        return status.review_save_state(page, page.rows[0], intent) is not ReviewMessageSaveState.UNKNOWN
    except FileNotFoundError:
        return False


def pending_action_words(status: DeliveryStatus) -> set[Path]:
    """Find the words that the server must send again without a restart. Keep an unreadable file for the next read."""
    pending: set[Path] = set()
    for path in status.read_view().paths:
        try:
            if action_words_pending(status, path):
                pending.add(path)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            status.report_delivery_error(path, error)
            pending.add(path)
    return pending


def recover_review_messages(status: DeliveryStatus, *, paths: Iterable[Path] | None = None,
                            stopping: Callable[[], bool] = lambda: False) -> None:
    """Restore Review messages through the existing claims, retries and alerts."""
    for path in status.read_view().paths if paths is None else paths:
        if stopping():
            return
        claimed: tuple[str,...] = ()
        try:
            fields = delivery_state.read_fields(path)
            if "question_attempt" in fields:
                record = _decode_question_for_recovery(fields)
                recover_page_question(status, path, record)
                continue
            with status.locked():
                if any(owner.row_file == path for owner in status.request_attempts.values()):
                    continue
                fields = cast(StoredDeliverySlots, stored_record(path))
                saved = fields.get('review_message')
                if saved is None:
                    continue
                source = Path(saved['source'])
                row = saved.get('row',source.stem)
                if row.startswith((IMAGE_QUESTION_ROW_PREFIX, "List item ")):
                    continue
                page = ReviewMessagePage(source,source.parent,(row,),'',saved)
                if page.delivery_confirmed():
                    continue
                slots = status.slots(page,row)
                if saved.get("submission_request") and isinstance(slots.verdict, DeliveryIntent):
                    with status.deferred_delivery_lock:
                        status.claimed_messages.add(path)
                if not saved['saved']:
                    if row.startswith(IMAGE_QUESTION_ROW_PREFIX):
                        status.clear_locked(page,row,slots,'verdict')
                        continue
                    if not isinstance(slots.verdict, DeliveryIntent):
                        continue
                    save_state = status.review_save_state(page, row, slots.verdict)
                    if save_state is ReviewMessageSaveState.NOT_SAVED:
                        status.clear_locked(page, row, slots, 'verdict')
                        continue
                    if save_state is ReviewMessageSaveState.UNKNOWN:
                        print(f'review-links recovery {path.name}: review save state unknown; message kept',
                              file=sys.stderr)
                        continue
                    page = replace(page, saved={**saved, 'saved': True})
                claimed = tuple(intent.attempt for intent in slots.intents())
                for attempt in claimed:
                    status.request_attempts[attempt] = AttemptOwnership(path,'claimed')
            for intent in slots.intents():
                if stopping():
                    return
                deliver(MessageDelivery(page,row,intent.recipients,saved['message'],intent.attempt,
                                        (staff.StaffId(saved['owner']),)), status)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError) as error:
            status.report_delivery_error(path, error)
        finally:
            status.release_owned_claims(claimed)


def recover_question_answers(status: DeliveryStatus, *, stopping: Callable[[], bool] = lambda: False) -> None:
    """Recover saved user answers through the existing delivery claims and retry budget."""
    for path in status.read_view().paths:
        if stopping():
            return
        claimed: tuple[str, ...] = ()
        try:
            with status.locked():
                if any(owner.row_file == path for owner in status.request_attempts.values()):
                    continue
                fields = cast(StoredDeliverySlots, stored_record(path))
                saved = fields.get("user_answer")
                if saved is None:
                    continue
                slots = delivery_state.decode_value(fields)
                intents = slots.intents()
                if not intents:
                    continue
                source = Path(saved["source"])
                row = saved.get("studio_delivery_row", source.stem)
                page = UserQuestionPage(source, Path(saved["production"]), (row,), "", saved)
                if not studio_review_delivery(page):
                    try:
                        questions = update_registration.selected_question_records(
                            [page.review_list], (), None, owner=saved["owner"], strict=True)
                    except OSError as error:
                        # The strict reader wraps errors from the source file.
                        if not isinstance(error.__cause__, FileNotFoundError):
                            raise
                        questions = []
                    question = next(iter(questions), None)
                    expected = "closed" if saved.get("kind", "answer") in ("answer", "feedback") else "open"
                    if question is None or question.status != expected:
                        status.clear_locked(page, row, slots, "verdict")
                        continue
                if not saved.get("saved", False):
                    confirmed, reference = status.read_review_save_receipt(page, row, slots.verdict)
                    if not confirmed:
                        status.clear_locked(page, page.rows[0], slots, "verdict")
                        print(f"review-links recovery {path.name}: answer save state unknown; not sent", file=sys.stderr)
                        continue
                    confirmed_save: StoredUserAnswer = {**saved, "saved": True}
                    if reference:
                        confirmed_save["review_ask"] = reference
                    page = replace(page, saved=confirmed_save)
                claimed = tuple(intent.attempt for intent in intents)
                for attempt in claimed:
                    status.request_attempts[attempt] = AttemptOwnership(path, "claimed")
            for intent in intents:
                if stopping():
                    return
                delivery = MessageDelivery(page, row, intent.recipients, saved["message"], intent.attempt,
                                           (staff.StaffId(saved["owner"]),))
                try:
                    deliver(delivery, status)
                except (OSError, ValueError) as error:
                    if not studio_review_delivery(page):
                        raise
                    _question_error(row, error)
                    status.defer_studio_notice(path, delivery)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, update_registration.RegistrationFailure,
                update_registration.InputError) as error:
            status.report_delivery_error(path, error)
        finally:
            status.release_owned_claims(claimed)


def console_folder(root: Path) -> Path:
    """Create the fixed console folder and its browser token once; later calls keep both."""
    folder = root / CONSOLE_FOLDER
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / BROWSER_MANIFEST
    if target.exists():
        return folder
    manifest: BrowserManifest = {"token": secrets.token_urlsafe(), "initial": ""}
    draft = folder / f"{BROWSER_MANIFEST}.{secrets.token_hex(8)}"
    atomic_file.write_bytes_atomic(draft, json.dumps(manifest).encode(), mode=0o600)
    try:
        # A link never replaces a token that a concurrent first request created.
        os.link(draft, target)
    except FileExistsError:
        pass
    finally:
        draft.unlink()
    return folder


def console_url() -> str:
    """Return the fixed console address; the server renders it from the current code at each request."""
    return f"http://{review_link.link_host()}:{conf.read('review_links').whole('server_port')}/{CONSOLE_FOLDER}/"


def page_url() -> str:
    """Open Studio after the changes move."""
    _ = console_folder(review_link.review_root().resolve())
    if list_settings.is_moved(list_settings.Family.CHANGES):
        return page_frame.STUDIO_PAGE_PATH
    return f"/{CONSOLE_FOLDER}/{PAGE_NAME}"


def questions_url() -> str:
    """Use the question route even when changes have a different route."""
    _ = console_folder(review_link.review_root().resolve())
    if list_settings.is_moved(list_settings.Family.QUESTIONS):
        return page_frame.STUDIO_PAGE_PATH + "#type=question"
    return f"/{CONSOLE_FOLDER}/{PAGE_NAME}?type=questions"


def rebuilds_url() -> str:
    """Return the open rebuild needs beside the console's browser."""
    return page_url().rsplit("/", 1)[0] + "/" + REBUILDS_NAME


def reply_command(key: str, question: str = '', machine: str = '') -> str:
    """Build the answer command of a Review item. A New item names the machine that has it, which is this one by default."""
    place = ' --machine '+shlex.quote(machine or remote.local_machine()) if key.startswith(new_item_dialog.KEY_PREFIX) else ''
    return ('~/.claude/scripts/lib/py ~/.claude/scripts/review_links/change_page.py answer-question '
            + '--item '+shlex.quote(key)+(' --question '+shlex.quote(question) if question else '')+place
            + " --text '<your answer>'")


@dataclass(frozen=True)
class ReplyCommandPending:
    """The recipient may have accepted the saved reply command."""

    item: str


@dataclass(frozen=True)
class WaitingReply:
    """The reply command of a waiting item and the owner that can use it."""

    owner: staff.StaffId
    shown: str
    command: OutboundReviewMessage


@contextmanager
def waiting_submission_reply(key: str) -> Generator[WaitingReply]:
    """Build the reply command of a waiting item and hold its owner locks until the send ends."""
    from scripts.review_links import review_submissions

    with review_submissions.scoped_submission(new_item_dialog.read_submission_key(key)) as located:
        saved = located.saved()
        if not saved.awaiting_reply:
            raise question_record.AnswerRefused("The item is not waiting for a reply.")
        if isinstance(saved.record, investigation.Investigation):
            _ = require_report_list_item(saved.record)
        shown = saved.record.value(proposal_issue.NUMBER_FIELD) if isinstance(saved.record, Issue) else saved.id
        reply = review_submissions.list_reply(saved.key)
        if reply is not None and not reply.command:
            raise question_record.AnswerRefused("The item is not waiting for a reply.")
        yield WaitingReply(reply.receiver if reply is not None else saved.owner, shown, scoped_reply_message(saved.key))


def resend_submission_reply(reference: str) -> str | ReplyCommandPending:
    """Send the answer command to the first agent in the route of a waiting item."""
    from scripts.review_links import review_items

    key = reference
    if not reference.startswith(new_item_dialog.KEY_PREFIX):
        kinds = {review_items.ReviewType.BUG: new_item_dialog.SubmissionKind.BUG,
                 review_items.ReviewType.QUESTION: new_item_dialog.SubmissionKind.QUESTION,
                 review_items.ReviewType.RESPONSE: new_item_dialog.SubmissionKind.QUESTION,
                 review_items.ReviewType.INVESTIGATION: new_item_dialog.SubmissionKind.INVESTIGATION,
                 review_items.ReviewType.PROPOSAL: new_item_dialog.SubmissionKind.PROPOSAL}
        matches: list[str] = []
        for item in review_items.read(review_link.review_root(), kinds=tuple(kinds)):
            identity = item.id.rsplit("/", 1)[-1]
            if reference not in (identity, item.id, item.key):
                continue
            details = review_items.submission_origin(item)
            if isinstance(details, new_item_dialog.ReviewSubmission):
                if isinstance(item.source, review_items.ProposalSource):
                    identity = proposal_issue.submission_identity(item.source.record)
                matches.append(new_item_dialog.submission_key(kinds[item.type], item.owner, identity, details.request_id))
        if not matches:
            raise question_record.AnswerRefused("No sent item has that ID.")
        if len(matches) > 1:
            raise question_record.AnswerRefused("More than one sent item has that ID. Use its full key.")
        key, = matches
    with waiting_submission_reply(key) as reply:
        shown, command = reply.shown, reply.command
        key = "console:resend-reply:" + secrets.token_hex(16)
        try:
            outcome = send_to_staff(reply.owner, SENDER, f"Reply command for {shown}.\n\n{command.text}", action_key=key)
            if isinstance(outcome, DeliveryUnconfirmed):
                return ReplyCommandPending(shown)
        except SEND_ERRORS as error:
            raise question_record.AnswerRefused(str(error)) from None
    return shown


def _change_answer_item(status: DeliveryStatus, page: ReviewPage, row: str,
                        members: staff.StaffSnapshot) -> ReviewItem | None:
    from scripts.review_links import review_items

    path = page.review_list
    key = item_changes.row_key(path, row)
    selection = review_items.ExactReviewRecord(path, key, staff.StaffId(""))
    items = review_items.change_items(status.root, members, zone=user_zone(), sources=[], selection=selection)
    return next((item for item in items if item.key == key), None)


def _save_and_file_change_reply(status: DeliveryStatus, page: ReviewPage, row: str, question_id: str,
                                words: str, author: staff.StaffId) -> bool:
    from scripts.review_links import review_items

    answered_at = status.save_question_answer(page, row, question_id, words, author=author)
    changed = isinstance(answered_at, datetime)
    with review_items.after_store_write(f"{page.review_list}/{row}"):
        if not changed and item_changes.moved():
            events = review_events.decode(answer_row(page, row).get("Review log", ""))
            if any(event.feedback_request_id == answer_log_id(question_id) for event in events):
                return changed
            fields = change_history_fields(page.review_list, row, delivery_state.read_fields(status.path(page, row)))
            if isinstance(fields, dict):
                history = cast(dict[str, object], fields)
                saved = decode_change_delivery(history).question
                if isinstance(saved, AnsweredQuestion) and saved.question_id == question_id:
                    author = staff.StaffId(str(history.get("answered_by", author)))
                    words = saved.answer
                    if when := history.get("answered_at"):
                        answered_at = datetime.fromisoformat(str(when))
        if author and isinstance(answered_at, datetime):
            change_review.record_review_log(page.review_list, row, 'Answer: ' + words.strip(),
                                            row_production(page, answer_row(page, row)), author,
                                            feedback_request_id=answer_log_id(question_id), event_time=answered_at)
        if item_changes.moved():
            return changed
        members = staff.snapshot()
        current = _change_answer_item(status, page, row, members)
        if current is not None:
            if question_id.startswith('list-'):
                file_linked_change_reply = cast(Callable[[Path, ReviewItem, staff.StaffSnapshot], None],
                    import_module("scripts.review_links.review_actions").file_linked_change_reply)
                file_linked_change_reply(status.root, current, members)
            else:
                file_saved_review = cast(Callable[[review_items.ReviewItem, staff.StaffSnapshot, Path], None],
                                         import_module("scripts.review_links.answer_sources").file_saved_review)
                file_saved_review(current, members, status.root)
    return changed


def matching_delivered_asks(record: update_registration.QuestionRecord, members: staff.StaffSnapshot,
                            command: str, asks: dict[int, str], delivered: set[str]) -> list[int]:
    delayed_ending = " " + " ".join((CURRENT_ASK_REPLY_HEADING + command).split())
    title = record.item["text"]

    def matches_delivered(delivered_blocks: set[str], unit: str) -> list[int]:
        messages = {" ".join(message.split()) for message in delivered_blocks}
        delayed = {message for message in messages if message.endswith(delayed_ending)}
        matches: list[int] = []
        earlier_blocks: list[str] = []
        for index, words in asks.items():
            block = review_ask_text(title, unit, words)
            if (" ".join((block + ASK_REPLY_HEADING + command).split()) in messages
                    or " ".join(delayed_ask_message(block, command).split()) in messages
                    or (delayed and any(
                        " ".join(legacy_superseded_ask_message(earlier, words, command).split()) in delayed
                        for earlier in earlier_blocks))):
                matches.append(index)
            earlier_blocks.append(block)
        return matches

    unit = native_ask_route_unit(record, members)
    matches = matches_delivered(delivered, unit)
    if unit and not matches:
        matches = matches_delivered(delivered, "")
    if matches:
        return matches
    header = REVIEW_ASK_LEAD + title + "\n"
    stripped = {without_ask_routing_line(message, header) for message in delivered}
    return matches_delivered(stripped, "") if stripped != delivered else []


@dataclass(frozen=True)
class DeliveredNativeAsk:
    question: OpenQuestion | AnsweredQuestion
    log_position: int


def native_asks(events: tuple[review_events.ReviewLog, ...]) -> dict[int, str]:
    return {index: event.words.removeprefix("question: ").strip() for index, event in enumerate(events)
            if event.who == "nate" and event.words.startswith("question: ")}


def earlier_legacy_ask_position(question: OpenQuestion, slots: DeliverySlots, candidates: list[int],
                               asks: dict[int, str], events: tuple[review_events.ReviewLog, ...]) -> int:
    """Match earlier slots to their superseded Asks in save order."""
    latest = slots.question
    last = max(asks)
    if not isinstance(latest, (OpenQuestion, AnsweredQuestion)) or latest.text.split() != asks[last].split():
        return -1
    recorded = {events[index].feedback_request_id for index in asks}
    earlier = [identity for identity, words in slots.earlier_questions.items()
               if identity not in recorded and words.split() == question.text.split()]
    positions = [index for index in candidates if index < last and native_ask_superseded(events, asks, index)]
    if question.question_id in earlier and len(earlier) == len(positions):
        return positions[earlier.index(question.question_id)]
    return -1


def native_ask_superseded(events: tuple[review_events.ReviewLog, ...], asks: dict[int, str], start: int) -> bool:
    end = next((index for index in asks if index > start), len(events))
    marker = "Superseded followup: " + " ".join(asks[start].split())
    return any(event.who == "nate" and " ".join(event.words.split()) == marker for event in events[start + 1:end])


def sent_native_question(record: update_registration.QuestionRecord, key: str, question_id: str,
                         members: staff.StaffSnapshot, slots: DeliverySlots, latest_reference: str
                         ) -> DeliveredNativeAsk | NoQuestion:
    """Recover an earlier Ask from its accepted Review message."""
    from scripts.message.review_hold import message_state_directory, review_ask_lines

    events = review_events.decode(record.item.get("review_log", ""))
    asks = native_asks(events)
    recorded = [index for index in asks if events[index].feedback_request_id == question_id]
    command = reply_command(key, question_id)
    references: set[str] = set()
    legacy_messages: set[str] = set()
    headings = (ASK_REPLY_HEADING, CURRENT_ASK_REPLY_HEADING)
    item_command = command.partition(" --question ")[0]
    reply_items = tuple(" " + " ".join((heading + item_command).split()) for heading in headings)
    reply_endings = tuple(" " + " ".join((heading + command).split()) for heading in headings)
    for line in review_ask_lines(message_state_directory()):
        if question_id not in line:
            continue
        try:
            entry = cast(object, json.loads(line))
        except ValueError:
            continue
        match entry:
            case {"from": str(sender), "outcome": "sent" | "queued" | "kept", "key": str(delivery_key),
                  "text": str(message)} if sender == SENDER and delivery_key.startswith(REVIEW_DELIVERY_KEY_PREFIX):
                pass
            case _:
                continue
        normalized = " ".join(message.split())
        if not normalized.startswith(REVIEW_ASK_LEAD):
            continue
        match entry:
            case {"review_ask": str(reference)}:
                if (reference.startswith(question_id + ":")
                        and normalized.rpartition(" --question ")[0].endswith(reply_items)
                        and normalized.endswith(" --text '<your answer>'")):
                    references.add(reference)
            case _:
                if normalized.endswith(reply_endings):
                    legacy_messages.add(message)

    if recorded:
        matches = recorded
        if len(matches) != 1 or (references and references != {f"{question_id}:{matches[0]}"}):
            raise question_record.AnswerRefused("The recorded Ask ID does not identify one saved Ask.")
    elif references:
        matches = [index for index in asks if f"{question_id}:{index}" in references]
        if len(matches) != 1:
            raise question_record.AnswerRefused("The recorded Ask ID does not identify one saved Ask.")
    elif legacy_messages:
        matches = matching_delivered_asks(record, members, command, asks, legacy_messages)
        if not matches:
            raise question_record.AnswerRefused("The delivered question does not match any saved Ask.")
        if len(matches) > 1:
            latest = max(asks)
            slot = slots.question
            earlier = slots.earlier_questions.get(question_id)
            if (isinstance(slot, (OpenQuestion, AnsweredQuestion)) and slot.question_id == question_id
                    and latest in matches and slot.text == asks[latest]):
                matches = [latest]
            elif earlier is not None and any(asks[index].split() == earlier.split() for index in matches):
                # The saved reference proves which Ask owns the current slot.
                if not isinstance(slot, (OpenQuestion, AnsweredQuestion)) or (
                        latest_reference != f"{slot.question_id}:{latest}"
                        and events[latest].feedback_request_id != slot.question_id):
                    return NoQuestion()
                earlier_matches = [index for index in matches if index < latest]
                if len(earlier_matches) != 1:
                    return NoQuestion()
                matches = earlier_matches
            else:
                raise question_record.AnswerRefused("The delivered question matches more than one saved Ask.")
    else:
        return NoQuestion()

    start, = matches
    if events[start].feedback_request_id not in ("", question_id):
        raise question_record.AnswerRefused("The matching Ask has a different ID.")
    end = next((index for index in asks if index > start), len(events))
    prompt = asks[start]
    if not references:
        positions = record.item.get("reply_log_positions", {})
        for index, exchange in enumerate(record.item.get("followups", [])):
            if start < positions.get(str(index), -1) < end and exchange["followup"].split() == prompt.split():
                saved_id = exchange.get("question_id", "")
                if saved_id and saved_id != question_id:
                    continue
                return DeliveredNativeAsk(AnsweredQuestion(question_id, exchange["followup"], exchange["reply"]), start)
    pending = record.item.get("followup")
    if (start == max(asks) and pending is not None and pending["text"].split() == prompt.split()
            or native_ask_superseded(events, asks, start)):
        return DeliveredNativeAsk(OpenQuestion(question_id, prompt, NoDelivery()), start)
    if recorded or references:
        raise question_record.AnswerRefused("The recorded Ask does not wait for an answer.")
    return NoQuestion()


def answer_native_question(record: update_registration.QuestionRecord, page: ReviewPage, row: str, key: str,
                           question_id: str, text: str, who: str, status: DeliveryStatus,
                           members: staff.StaffSnapshot) -> bool:
    """Save a tracked reply and file it on the linked Studio item."""
    from scripts.review_links.answer_sources import file_saved_question, save_source_reply

    recovered_record: update_registration.QuestionRecord | None = None
    recovered_slots: DeliverySlots | None = None
    recovered: DeliveredNativeAsk | NoQuestion = NoQuestion()

    def delivered_ask(current: update_registration.QuestionRecord, slots: DeliverySlots) -> DeliveredNativeAsk | NoQuestion:
        nonlocal recovered_record, recovered_slots, recovered
        if current != recovered_record or slots != recovered_slots:
            metadata = status.metadata_page(page)
            reference = (metadata.saved.get("review_ask", "")
                         if isinstance(metadata, UserQuestionPage) and metadata.saved["saved"] else "")
            recovered = sent_native_question(current, key, question_id, members, slots, reference)
            recovered_record = current
            recovered_slots = slots
        return recovered

    def reply_target(current: update_registration.QuestionRecord, slots: DeliverySlots) -> OpenQuestion | AnsweredQuestion:
        for exchange in current.item.get("followups", []):
            if exchange.get("question_id") == question_id:
                saved = AnsweredQuestion(question_id, exchange["followup"], exchange["reply"])
                return status.question_for_reply(replace(slots, question=saved), question_id, text)
        proof = delivered_ask(current, slots)
        if isinstance(proof, DeliveredNativeAsk):
            return status.question_for_reply(replace(slots, question=proof.question), question_id, text)
        if isinstance(slots.question, NoQuestion) or slots.question.question_id != question_id:
            prompt = slots.earlier_questions.get(question_id)
            if prompt is not None:
                return OpenQuestion(question_id, prompt, NoDelivery())
        return status.question_for_reply(slots, question_id, text)

    def read_current() -> update_registration.QuestionRecord:
        # TEMPORARY: removed in List 2973 phase 4
        current = update_registration.read_question_record(record.path, record.owner)
        identity = record.item.get("review_id", "")
        if (current.owner != record.owner or current.item.get("review_id", "") != identity
                or "review_submission" in current.item):
            raise update_registration.RegistrationFailure("reply", f"{record.path}: The selected Question changed.")
        if current.status != "open":
            raise update_registration.RegistrationFailure("reply", f"{record.owner}/{identity or record.path.name}: no longer open")
        return current

    record = read_current()
    slots = status.slots(page, row)
    review_key = update_registration.reply_review_key(record, question_id)
    # List 2495: a repeat of words that saved in a rewritten form matches that saved form.
    text = console_text.saved_form(text, review_key)
    selected = reply_target(record, slots)
    if not text:
        raise update_registration.RegistrationFailure("reply", "the reply is empty")
    if isinstance(selected, OpenQuestion):
        # List 2495: a failed reply saves in its simple form at the first call.
        settled = update_registration.review_console_reply(record, text, question_id, key=review_key)
        saved_words, unavailable = settled.words, settled.unavailable
    else:
        saved_words, unavailable = text, None
    with (exclusive(question_record.lock_path(page.review_list, question_id)), status.locked(),
          update_registration.wrap_question_locks(record.owner)):
        current = read_current()
        slots = status.slots(page, row)
        question = reply_target(current, slots)
        latest_slot = isinstance(slots.question, OpenQuestion) and slots.question.question_id == question_id
        pending = current.item.get("followup")
        finish_slot = latest_slot and pending is None
        changed = isinstance(question, OpenQuestion)
        if changed:
            if question.text != selected.text:
                raise update_registration.RegistrationFailure("reply", "The selected Question changed.")
            # A legacy delivery needs its answer in the original slot until List 2973 phase 5.
            first = latest_slot and not slots.earlier_questions and not current.item.get("followups")
            saved_reply = save_source_reply(current, members, words=saved_words, question_id=question_id,
                                            prompt=question.text, allow_import=first, allow_create=False)
            if saved_reply is not None:
                if latest_slot:
                    answered = AnsweredQuestion(question_id, question.text, saved_words)
                    status.write_slots(status.metadata_page(page), row, replace(slots, question=answered))
                console_text.clear_refusal(review_key)
                return saved_reply
            events = review_events.decode(current.item.get("review_log", ""))
            asks = native_asks(events)
            proof = delivered_ask(current, slots)
            candidates = [index for index, words in asks.items() if words.split() == question.text.split()
                          and not events[index].feedback_request_id]
            position = proof.log_position if isinstance(proof, DeliveredNativeAsk) else -1
            if position < 0 and len(candidates) == 1:
                position, = candidates
            if position < 0 and len(candidates) > 1:
                if latest_slot:
                    position = candidates[-1]
                elif question_id in slots.earlier_questions:
                    position = earlier_legacy_ask_position(question, slots, candidates, asks, events)
            # A stopped save can advance the slot before it saves the native Ask.
            latest = (pending is not None and pending["text"].split() == question.text.split()
                      and (position == max(asks) if position >= 0 else latest_slot and not asks))
            if not latest:
                current.item["followup"] = {"text": question.text, "sent": ""}
            update_registration.record_followup_reply(current.item, saved_words, who, review_unavailable=unavailable)
            assert "followups" in current.item and "answered_at" in current.item
            current.item["followups"][-1].update(question_id=question_id, replied_at=current.item["answered_at"])
            if not latest and pending is not None:
                current.item["followup"] = pending
            if position >= 0:
                events = (*events[:position], replace(events[position], feedback_request_id=question_id),
                          *events[position + 1:])
            answer = review_events.decode(current.item.get("review_log", ""))[-1]
            current.item["review_log"] = review_events.encode(
                (*events, replace(answer, feedback_request_id=answer_log_id(question_id))))
            # TEMPORARY: removed in List 2973 phase 2
            update_registration.write_question_record(current)
            finish_slot = latest
        if finish_slot:
            answered = AnsweredQuestion(question_id, question.text, saved_words)
            status.write_slots(status.metadata_page(page), row, replace(slots, question=answered))
    console_text.clear_refusal(review_key)
    file_saved_question(current, members)
    return changed


def _answer_with_staff_copy(save: Callable[[], bool]) -> bool:
    """Use the staff copy of the Mac first. An agent that cannot answer with that copy needs the record of natedev."""
    members = staff.local_snapshot()
    try:
        with staff.supplied_snapshot(members):
            return save()
    except list_records.NotAnAnswerer:
        with suppress(staff.StaffUnreadable, staff.StaffRefused):
            members = staff.authority_snapshot()
    with staff.supplied_snapshot(members):
        return save()


def _calling_agent(members: staff.StaffSnapshot) -> staff.StaffRow:
    caller = members.by_current_session(staff.caller_identity())
    if caller is None:
        raise list_records.NotAnAnswerer("The current session has no staff row.")
    return caller


def _change_author(row: Mapping[str, str], item: ReviewItem | None) -> staff.StaffId:
    """Return the calling agent when it can answer a question on this change."""
    from scripts.review_links import review_items

    members = staff.snapshot()
    caller = _calling_agent(members)
    asked = (item.owner, *item.source.validators) if item is not None and isinstance(item.source, review_items.ChangeSource) else ()
    cast(Callable[[Mapping[str, str], tuple[staff.StaffId, ...], staff.StaffRow, staff.StaffSnapshot], None],
         import_module("scripts.production.the_list").require_change_answerer)(row, asked, caller, members)
    return caller.id


def answer_new_item(key: str, words: str, named: str = "") -> bool:
    """Save the answer of the calling agent, with the same check as the List answer command."""
    members = staff.snapshot()
    caller = _calling_agent(members)
    save = cast(Callable[[str, str, staff.StaffRow, staff.StaffSnapshot, str], bool],
                import_module("scripts.production.the_list").answer_sent_item)
    try:
        return save(key, words, caller, members, named)
    except record_store.SubmissionError as error:
        raise question_record.AnswerRefused(str(error)) from error


def new_item_answer_commands(key: str, question: str = "", machine: str = "") -> tuple[str, ...]:
    """Return the commands that can save the words of a refused answer. Only the machine of the item can read it."""
    same = (reply_command(key, question, machine),)
    if machine and machine != remote.local_machine():
        host = remote.machine_alias(machine)
        if isinstance(host, remote.MachineNameRefused) or host.alias != remote.this_machine():
            return same
    from scripts.review_links import review_submissions

    # The refusal must show its words, also when the item cannot be read.
    with suppress(OSError, ValueError, update_registration.RegistrationFailure, staff.StaffRefused):
        listed = cast(Callable[[str], tuple[str, ...] | None],
                      import_module("scripts.production.the_list").sent_answer_commands)(key)
        if listed is not None:
            return listed
        return (scoped_reply_message(key).text,) if review_submissions.sent_item(key).awaiting_reply else ()
    return same


# TEMPORARY: removed in List 2973 phase 4
def answer_item(key: str, words: str, question_id: str, status: DeliveryStatus) -> bool:
    from scripts.review_links import decision_store, efficiency_reviews, review_items, review_submissions
    if key.startswith(review_submissions.KEY_PREFIX):
        return answer_new_item(key, words, question_id)
    from scripts.production import investigation
    members = staff.snapshot()
    targets = review_items.read(status.root, members=members, reply_target=key) if key else []
    if not targets and key and (moved := change_review.joined_key(key)) is not None:
        # A reply command written before a join names the row's old key.
        targets = review_items.read(status.root, members=members, reply_target=moved)
    if not targets:
        raise question_record.AnswerRefused('The Review item does not exist.')
    item, = targets
    source = item.source
    who = review_items.name(item.owner, members)

    def file_exchange() -> None:
        with review_items.after_store_write(item.key):
            members = staff.snapshot()
            current = review_items.read_current(status.root, item, members, include_filed=True)
            file_saved_review = cast(Callable[[review_items.ReviewItem, staff.StaffSnapshot, Path], None],
                                     import_module("scripts.review_links.answer_sources").file_saved_review)
            file_saved_review(current, members, status.root)
    if isinstance(source, (review_items.QuestionSource, review_items.InvestigationSource,
                           review_items.ProposalSource, review_items.EfficiencySource)):
        if isinstance(source, (review_items.QuestionSource, review_items.ProposalSource)):
            path, row = source.record.path, source.record.path.stem
        elif isinstance(source, review_items.InvestigationSource):
            path = investigation.folder(source.record.owner)/(source.record.id+'.md')
            row = source.record.id
        else:
            path, row = efficiency_reviews.path(source.path), decision_store.efficiency_identity(item)
        page = ReviewPage(path, path.parent, (row,), '')
        text = words.strip()
        if question_id and isinstance(source, review_items.QuestionSource) and "review_submission" not in source.record.item:
            return answer_native_question(source.record, page, row, item.key, question_id, text, who, status, members)
        if isinstance(source, review_items.QuestionSource):
            review_key = update_registration.reply_review_key(source.record, question_id)
        elif isinstance(source, review_items.InvestigationSource):
            review_key = investigation.answer_review_key(source.record.owner, source.record.id, question_id)
        else:
            review_key = console_text.key_for_identity("reply", f"{path}/{row}/{question_id}")
        # List 2495: a repeat of words that saved in a rewritten form matches that saved form.
        text = console_text.saved_form(text, review_key)
        slots = status.slots(page, row)
        selected = slots.question
        tracked = not isinstance(selected, NoQuestion) or bool(question_id)
        file_decision_reply = isinstance(source, (review_items.ProposalSource, review_items.EfficiencySource))
        if tracked and isinstance(status.question_for_reply(slots, question_id, text), AnsweredQuestion):
            if file_decision_reply:
                file_exchange()
            return False

        save: Callable[[], bool | investigation.Investigation | None]
        if isinstance(source, review_items.QuestionSource):
            save = update_registration.prepare_reply_record(
                source.record, words, who, identities=update_registration.QuestionStaff.read(), question_id=question_id)
        elif isinstance(source, review_items.InvestigationSource):
            save = investigation.prepare_answer(
                source.record.owner, source.record.id, words, question_id=question_id)
        else:
            # Capture the proposal before the review, so a change during the review refuses the answer.
            answer = decision_store.prepare_answer(item, who)
            # List 2495: a failed answer saves in its simple form at the first call.
            saved_words = console_text.settle(words, "reply", key=review_key).words
            save = partial(answer, saved_words)

        with exclusive(question_record.lock_path(path, question_id)), status.locked():
            slots = status.slots(page, row)
            question = status.question_for_reply(slots, question_id, text) if tracked else slots.question
            if tracked and isinstance(question, AnsweredQuestion):
                changed = False
            else:
                if question != selected:
                    raise question_record.AnswerRefused("The current question changed.")
                page = status.metadata_page(page)
                try:
                    changed = save() is not False
                except decision_store.NoOpenQuestion as error:
                    raise question_record.AnswerRefused(str(error)) from error
                if isinstance(question, OpenQuestion):
                    # The native record holds the saved form, so the slot holds it too.
                    saved = console_text.saved_form(words.strip(), review_key)
                    status.write_slots(page, row, replace(slots, question=AnsweredQuestion(question.question_id,
                                                                                           question.text, saved)))
        if file_decision_reply:
            console_text.clear_refusal(review_key)
            file_exchange()
        return changed
    if isinstance(source,review_items.ChangeSource):
        assert isinstance(source.assignment.production,Path)
        page = ReviewPage(source.path,source.assignment.production,(source.row['#'],),'')
        return _save_and_file_change_reply(status, page, source.row['#'], question_id, words, _change_author(source.row, item))
    raise question_record.AnswerRefused('this item cannot receive an answer')


def _forward_reply(machine: str, key: str, question: str, words: str) -> int:
    """Send the reply and its caller to the machine of the item. SSH to the Mac ends with 0 also after a refusal, so the machine prints the exit code."""
    from scripts.lib import ssh_command
    from scripts.mac_test import mac_transport
    from scripts.notify.review import review_timeout_seconds
    arguments = shlex.join(["answer-question", "--item=" + key, *(["--question=" + question] if question else []),
                            "--text=" + words])
    command = ssh_command.caller_prefix() + '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/review_links/change_page.py" ' + arguments
    result = mac_transport.run_mac_command(
        ["ssh", "-o", "BatchMode=yes", machine], command,
        lambda argv: subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=30 + review_timeout_seconds(), check=False), final_marker=True)
    print(result.stderr, end="", file=sys.stderr)
    if isinstance(result, mac_transport.MacCommandUnconfirmed):
        print(f"change page: {machine} gave no exit code. The result is not known. "
              + "Read the item before you send the answer again. "
              + new_item_answer.returned_words(words, (reply_command(key, question, machine),)), file=sys.stderr)
        return result.ssh_status or 1
    print(result.output.removesuffix("\n"), end="")
    return result.status


def main(arguments: list[str]) -> int:
    """Run on natedev. A New item that the Mac sent keeps its reply there, and the console link needs no record."""
    returned = ""
    if arguments[:1] == ["answer-question"]:
        parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        for option in ("--item", "--question", "--text"):
            _ = parser.add_argument(option, default="")
        options, _ = parser.parse_known_args(arguments[1:])
        if (key := cast(str, options.item)).startswith(new_item_dialog.KEY_PREFIX):
            return _local_main(arguments)
        returned = new_item_answer.returned_words(
            cast(str, options.text), (reply_command(key, cast(str, options.question)),) if key else None)
    return staff.record_command(__file__, arguments, _local_main, returned=returned) if arguments else _local_main(arguments)


@admitted
def _local_main(arguments: list[str]) -> int:
    if arguments and arguments[0] == "answer-question":
        parser = argparse.ArgumentParser(description="Answer an Ask question action on a Review item.")
        _ = parser.add_argument("--item", default="")
        _ = parser.add_argument("--production")
        _ = parser.add_argument("--list", type=Path)
        _ = parser.add_argument("--row")
        _ = parser.add_argument("--question", default="")
        _ = parser.add_argument("--machine", default="")
        _ = parser.add_argument("--text", required=True)
        _ = parser.add_argument(new_item_answer.NEW_ITEM_OPTION, default="", help=new_item_answer.NEW_ITEM_HELP)
        args = parser.parse_args(arguments[1:])
        # An old command for a New item has a reply code in --question. It only tells which wait the command is for.
        key, named = cast(str, args.item), cast(str, args.question)
        scoped = key.startswith(new_item_dialog.KEY_PREFIX)
        try:
            words = new_item_answer.checked_text(cast(str, args.text), cast(str, args.new_item))
            machine = cast(str, args.machine)
            if machine:
                if not scoped:
                    raise ValueError("Use --machine with a sent item's full key.")
                if machine != remote.local_machine():
                    host = remote.machine_alias(machine)
                    if isinstance(host, remote.MachineNameRefused):
                        raise ValueError(host.reason)
                    if host.alias != remote.this_machine():
                        return _forward_reply(host.alias, key, named, words)
            if key:
                def save() -> bool:
                    return answer_item(key, words, named, DeliveryStatus(review_link.review_root()))

                changed = _answer_with_staff_copy(save) if scoped and not staff.is_owner() else save()
                print(f'Answered {key}' if changed else f'{key} already has this answer')
                return 0
            if not all((cast(str | None,args.production),cast(Path | None,args.list),cast(str | None,args.row),cast(str,args.question))):
                parser.error('pass --item, or --production, --list, --row and --question')
            target = change_review.resolve_row(cast(str, args.row), production=cast(str, args.production),
                                               review_list=cast(Path, args.list))
            shown = change_review.row_display_id(target.path, target.row)
            page = ReviewPage(target.path, change_review.production_doc(cast(str, args.production)), (target.row,), "")
            status = DeliveryStatus(review_link.review_root())
            item: ReviewItem | None = None
            # The row alone can prove the caller, so an unreadable Review item does not stop the answer.
            try:
                item = _change_answer_item(status, page, page.rows[0], staff.snapshot())
            except (OSError, ValueError, change_review.ChangeReviewError) as error:
                print(f"change page: The Review item cannot be read: {error}", file=sys.stderr)
            author = _change_author(answer_row(page, page.rows[0]), item)
            changed = _save_and_file_change_reply(status, page, page.rows[0], cast(str, args.question), words, author)
        except new_item_answer.AnswerNotOnList as error:
            print(f"change page: {error}", file=sys.stderr)
            return 1
        except (OSError, ValueError, change_review.ChangeReviewError, Refusal, subprocess.SubprocessError,
                update_registration.RegistrationFailure, staff.StaffRefused) as error:
            print(f"change page: {error}", file=sys.stderr)
            if scoped:
                print(new_item_answer.refused_answer(
                    cast(str, args.text), new_item_answer_commands(key, named, cast(str, args.machine))), file=sys.stderr)
            elif isinstance(error, (update_registration.RegistrationFailure, staff.StaffRefused, list_records.NotAnAnswerer)):
                print(new_item_answer.refused_answer(cast(str, args.text), (reply_command(key, named),) if key else None),
                      file=sys.stderr)
            return 1
        print(f"Answered {shown}" if changed else f"{shown} already has this answer")
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("rows", nargs="*")
    _ = parser.add_argument("--production")
    _ = parser.add_argument("--list", type=Path)
    args = parser.parse_args(arguments)
    rows = cast(list[str], args.rows)
    production = cast(str | None, args.production)
    review_list = cast(Path | None, args.list)
    try:
        if not rows:
            print(console_url())
            return 0
        if production is None:
            raise ValueError("pass --production for an older selected-row link")
        doc = change_review.production_doc(production)
        targets = [change_review.resolve_row(row, production=production, review_list=review_list) for row in rows]
        if any(target.path.resolve() != targets[0].path.resolve() for target in targets):
            raise ValueError("selected rows must belong to one review list")
        print(publish(doc, targets[0].path, [target.row for target in targets]))
    except (OSError, ValueError, change_review.ChangeReviewError, subprocess.SubprocessError, Refusal,
            staff.StaffRefused) as error:
        print(f"change page: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
