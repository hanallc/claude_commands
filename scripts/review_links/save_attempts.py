"""Record and resolve console page save attempts."""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum, StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NewType, cast

from scripts.lib import atomic_file
from scripts.review_links import send_hold

if TYPE_CHECKING:
    from scripts.review_links import change_page


PageId = NewType('PageId', str)
ActionKind = NewType('ActionKind', str)
ItemIdentity = NewType('ItemIdentity', str)
AttemptId = NewType('AttemptId', str)
_ATTEMPT_ID = re.compile(r'[0-9a-f]{32}')


@dataclass(frozen=True)
class SubmittedWords:
    text: str


@dataclass(frozen=True)
class NoWords:
    pass


type SaveWords = SubmittedWords | NoWords


@dataclass(frozen=True)
class NativeReceipt:
    request_key: str


@dataclass(frozen=True)
class NoSaveAdmitted:
    pass


@dataclass(frozen=True)
class AdmittedPayloadDigest:
    sha256: str


@dataclass(frozen=True)
class HeldSend:
    hold_id: str


@dataclass(frozen=True)
class DirectSave:
    pass


class SaveState(StrEnum):
    MISSING = 'missing'
    PENDING = 'pending'
    UNKNOWN = 'unknown'
    UNDONE = 'undone'


class SavedPart(StrEnum):
    DELIVERY = 'delivery'
    SCREENSHOT = 'screenshot'


@dataclass(frozen=True)
class SavedItem:
    key: ItemIdentity


class EvidenceItem(Enum):
    ATTEMPT_ITEM = 'attempt item'


@dataclass(frozen=True)
class Saved:
    words_saved: bool


@dataclass(frozen=True)
class Refused:
    reason: str
    retry: Literal['save', 'none']


@dataclass(frozen=True)
class DeliveryFailed:
    words_saved: bool
    reason: str
    retry: Literal['delivery', 'none']
    part: SavedPart
    saved_item: SavedItem | Literal[EvidenceItem.ATTEMPT_ITEM] = EvidenceItem.ATTEMPT_ITEM


type SaveOutcome = SaveState | Saved | Refused | DeliveryFailed
HOLD_WRITE_REFUSAL = Refused('The server could not record the hold.', 'save')


@dataclass(frozen=True)
class SaveAttempt:
    page: PageId
    action: ActionKind
    item: ItemIdentity
    attempt: AttemptId
    words: SaveWords
    receipt: NativeReceipt | NoSaveAdmitted
    request_digest: AdmittedPayloadDigest | NoSaveAdmitted
    hold: HeldSend | DirectSave
    outcome: SaveOutcome

    def target(self) -> tuple[PageId, ActionKind, ItemIdentity]:
        return self.page, self.action, self.item


class AttemptMismatch(ValueError):
    """An attempt ID belongs to another request."""


class ReportWordsTooLong(ValueError):
    """The missing save report exceeds the action's word limit."""


class SaveAdmission(Enum):
    ACCEPTED = 'accepted'


@dataclass(frozen=True)
class _PageAction:
    authorize: Callable[[ItemIdentity, str], bool]
    read_receipt: Callable[[SaveAttempt], SaveOutcome]
    word_limit: int


@dataclass(frozen=True)
class HeldSaveRequest:
    page: PageId
    action: ActionKind
    item: ItemIdentity
    words: SaveWords
    receipt: NativeReceipt
    token: str


class HeldSaveForm(Enum):
    UNREGISTERED = 'unregistered'


type ReadHeldSave = Callable[[bytes, str], HeldSaveRequest | Literal[HeldSaveForm.UNREGISTERED]]


def _encode_attempt(attempt: SaveAttempt) -> dict[str, object]:
    receipt = attempt.receipt
    outcome: dict[str, object]
    match attempt.outcome:
        case Saved(words_saved):
            outcome = {'state': 'saved', 'words_saved': words_saved}
        case Refused(reason, retry):
            outcome = {'state': 'refused', 'reason': reason, 'retry': retry}
        case DeliveryFailed(words_saved, reason, retry, part, saved_item):
            outcome = {'state': 'delivery_failed', 'words_saved': words_saved, 'reason': reason, 'retry': retry,
                       'part': part.value}
            if isinstance(saved_item, SavedItem):
                outcome['saved_item'] = saved_item.key
        case SaveState() as state:
            outcome = {'state': state.value}
    return {
        'format': 2, 'page': attempt.page, 'action': attempt.action, 'item': attempt.item,
        'attempt': attempt.attempt, 'words': attempt.words.text if isinstance(attempt.words, SubmittedWords) else None,
        'receipt': {'request_key': receipt.request_key} if isinstance(receipt, NativeReceipt) else 'no_save_admitted',
        'request_digest': attempt.request_digest.sha256 if isinstance(attempt.request_digest, AdmittedPayloadDigest) else None,
        'hold': attempt.hold.hold_id if isinstance(attempt.hold, HeldSend) else None,
        'outcome': outcome,
    }


def _decode_outcome(value: object) -> SaveOutcome:
    if not isinstance(value, dict):
        raise ValueError('Invalid save outcome.')
    fields = cast(dict[str, object], value)
    match fields:
        case {'state': 'saved', 'words_saved': bool(words_saved)}:
            return Saved(words_saved)
        case {'state': 'refused', 'reason': str(reason), 'retry': ('save' | 'none') as retry}:
            return Refused(reason, 'save' if retry == 'save' else 'none')
        case {'state': 'delivery_failed', 'words_saved': bool(words_saved), 'reason': str(reason),
              'retry': ('delivery' | 'none') as retry}:
            part = fields.get('part', SavedPart.DELIVERY)
            if not isinstance(part, str):
                raise ValueError('Invalid saved part.')
            item = fields.get('saved_item')
            return DeliveryFailed(words_saved, reason, 'delivery' if retry == 'delivery' else 'none', SavedPart(part),
                                  SavedItem(ItemIdentity(item)) if isinstance(item, str) else EvidenceItem.ATTEMPT_ITEM)
        case {'state': str(state)}:
            return SaveState(state)
        case _:
            raise ValueError('Invalid save outcome.')


def _decode_attempt(fields: object, attempt_id: str) -> SaveAttempt:
    if not isinstance(fields, dict):
        raise ValueError('Invalid save attempt.')
    match cast(dict[str, object], fields):
        case {'page': str(page), 'action': str(action), 'item': str(item), 'attempt': str(saved_id),
              'words': (str() | None) as words, 'receipt': receipt, 'request_digest': (str() | None) as digest,
              'hold': (str() | None) as hold, 'outcome': outcome} if saved_id == attempt_id:
            match receipt:
                case {'request_key': str(key)}:
                    reference = NativeReceipt(key)
                case 'no_save_admitted':
                    reference = NoSaveAdmitted()
                case _:
                    raise ValueError('Invalid save receipt reference.')
            return SaveAttempt(PageId(page), ActionKind(action), ItemIdentity(item), AttemptId(saved_id),
                               SubmittedWords(words) if words is not None else NoWords(), reference,
                               AdmittedPayloadDigest(digest) if digest is not None else NoSaveAdmitted(),
                               HeldSend(hold) if hold is not None else DirectSave(), _decode_outcome(outcome))
        case _:
            raise ValueError('Invalid save attempt.')


def held_delivery_result(outcome: change_page.DeliveryOutcome, no_message: bool = False) -> dict[str, object]:
    """Report the transport result without changing the status of the saved action."""
    from scripts.review_links import change_page

    if no_message:
        return {"no_message": True}
    if isinstance(outcome, change_page.FailedDelivery):
        return {"send_failure": "Delivery failed: " + outcome.last_error}
    if isinstance(outcome, change_page.DeliveryUnconfirmed):
        return {"send_failure": "The sender has not confirmed delivery."}
    return {}


class ReviewSaveAttemptState(StrEnum):
    MISSING = "missing"
    PENDING = "pending"
    UNDONE = "undone"
    UNKNOWN = "unknown"


class ReviewHoldAbsent(Enum):
    DIRECT_SAVE = "direct save"


class ReviewDeliveryFailureAbsent(Enum):
    NO_REPORTED_FAILURE = "no reported failure"


@dataclass(frozen=True)
class ReviewDeliveryFailure:
    message: str
    failure_attempt: str
    part: Literal[SavedPart.DELIVERY] = SavedPart.DELIVERY


@dataclass(frozen=True)
class ReviewDeliveryInProgress:
    failure_attempt: str
    last_failure: ReviewDeliveryFailure | ReviewDeliveryFailureAbsent = ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE

    def failure_after_interruption(self) -> ReviewDeliveryFailure:
        if isinstance(self.last_failure, ReviewDeliveryFailure):
            return self.last_failure
        attempt = hashlib.sha256(f'{self.failure_attempt}:unconfirmed'.encode()).hexdigest()[:32]
        return ReviewDeliveryFailure("The sender has not confirmed delivery.", attempt)


class ReviewDeliveryIdAbsent(Enum):
    NO_MESSAGE = "no message"


class ReviewDeliveryRetryAbsent(Enum):
    NO_SAVED_RESPONSE = "no saved response"


@dataclass(frozen=True)
class ResponseFeedbackDeliveryTarget:
    card_key: str
    source: Path
    words: str

    def receipt_fields(self) -> dict[str, str]:
        return {'card': self.card_key, 'source': str(self.source), 'words': self.words}


@dataclass(frozen=True)
class SavedReviewAttempt:
    words_saved: bool
    hold_id: str | ReviewHoldAbsent = ReviewHoldAbsent.DIRECT_SAVE
    delivery_id: str | ReviewDeliveryIdAbsent = ReviewDeliveryIdAbsent.NO_MESSAGE
    response_delivery: ResponseFeedbackDeliveryTarget | ReviewDeliveryRetryAbsent = ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE
    delivery_outcome: ReviewDeliveryFailure | ReviewDeliveryFailureAbsent | ReviewDeliveryInProgress = (
        ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE)

    def last_failure(self) -> ReviewDeliveryFailure | ReviewDeliveryFailureAbsent:
        if isinstance(self.delivery_outcome, ReviewDeliveryInProgress):
            return self.delivery_outcome.last_failure
        return self.delivery_outcome

    def with_delivery_result(self, outcome: change_page.DeliveryOutcome, failure_attempt: str) -> SavedReviewAttempt:
        reason = held_delivery_result(outcome).get('send_failure')
        delivery = (ReviewDeliveryFailure(reason, failure_attempt) if isinstance(reason, str)
                    else ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE)
        return replace(self, delivery_outcome=delivery)

    def reply_fields(self) -> dict[str, object]:
        fields: dict[str, object] = {'words_saved': self.words_saved}
        if isinstance(self.hold_id, str):
            fields['hold'] = self.hold_id
        if isinstance(self.delivery_outcome, ReviewDeliveryFailure):
            fields['send_failure'] = self.delivery_outcome.message
            if self.response_delivery is not ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE:
                fields['retry_delivery'] = True
        return fields


@dataclass(frozen=True)
class RefusedReviewSave:
    status: int
    reason: str
    attempt: str


@dataclass(frozen=True)
class ReservedResponseSave:
    hold_id: str | ReviewHoldAbsent
    delivery_id: str
    response_delivery: ResponseFeedbackDeliveryTarget
    failure_attempt: str

    def confirmed_save(self) -> SavedReviewAttempt:
        return SavedReviewAttempt(True, self.hold_id, self.delivery_id, self.response_delivery,
                                  ReviewDeliveryInProgress(self.failure_attempt))


class HoldOriginAttemptAbsent(Enum):
    LEGACY_HOLD = "legacy hold"


@dataclass(frozen=True)
class HeldReviewSave:
    hold_id: str
    origin_attempt: str | HoldOriginAttemptAbsent
    replay_started: bool = False
    replay_unconfirmed: bool = False


@dataclass(frozen=True)
class ReviewAttemptHoldReference:
    hold_id: str


@dataclass(frozen=True)
class HeldSaveAttemptReference:
    attempt: AttemptId


class ReviewHoldReceiptFailed(OSError):
    """The receipt could not reserve a hold before admission."""


class ReviewSaveAdmission(Enum):
    ACCEPTED = "accepted"
    UNRECORDED = "unrecorded"


type ReviewSaveOutcome = ReviewSaveAttemptState | SavedReviewAttempt | RefusedReviewSave
type ReviewSaveReceipt = ReviewSaveOutcome | HeldReviewSave | ReservedResponseSave
type ReviewAttemptEntry = ReviewSaveReceipt | ReviewAttemptHoldReference | Literal[ReviewSaveAdmission.UNRECORDED]


class SaveAttempts:
    """Keep page outcomes after the HTTP reply and any Undo result expire."""

    def __init__(self, folder: Path, *, held_result: Callable[[str], send_hold.HoldState | send_hold.HeldResponse] =
                 lambda _hold: send_hold.HoldState.MISSING) -> None:
        self.folder: Path = folder
        self._lock: threading.RLock = threading.RLock()
        self._active: dict[str, object] = {}
        self._unwritten: dict[str, ReviewSaveReceipt] = {}
        self._actions: dict[tuple[PageId, ActionKind], _PageAction] = {}
        self._hold_routes: dict[str, ReadHeldSave] = {}
        self._held_result: Callable[[str], send_hold.HoldState | send_hold.HeldResponse] = held_result

    def register(self, page: PageId, action: ActionKind, authorize: Callable[[ItemIdentity, str], bool],
                 read_receipt: Callable[[SaveAttempt], SaveOutcome], *, word_limit: int) -> None:
        key = (page, action)
        if key in self._actions:
            raise ValueError('This page action is already registered.')
        if word_limit < 0:
            raise ValueError('The word limit must be zero or more.')
        self._actions[key] = _PageAction(authorize, read_receipt, word_limit)

    def register_hold(self, path: str, read_request: ReadHeldSave) -> None:
        if path in self._hold_routes:
            raise ValueError('This hold path is already registered.')
        self._hold_routes[path] = read_request

    def has_hold_route(self, path: str) -> bool:
        return path in self._hold_routes

    def held_request(self, path: str, body: bytes, content_type: str) -> HeldSaveRequest | Literal[HeldSaveForm.UNREGISTERED]:
        reader = self._hold_routes.get(path)
        return HeldSaveForm.UNREGISTERED if reader is None else reader(body, content_type)

    def accepts_words(self, page: PageId, action: ActionKind, words: SaveWords) -> bool:
        return isinstance(words, NoWords) or len(words.text) <= self._actions[(page, action)].word_limit

    def authorize(self, page: PageId, action: ActionKind, item: ItemIdentity, token: str) -> bool:
        adapter = self._actions.get((page, action))
        return adapter is not None and adapter.authorize(item, token)

    @contextmanager
    def processing(self, attempt: SaveAttempt, *, from_hold: bool = False
                   ) -> Generator[SaveOutcome | Literal[SaveAdmission.ACCEPTED]]:
        """Reserve the ID before a page write or hold admission."""
        key = attempt.attempt
        if _ATTEMPT_ID.fullmatch(key) is None:
            raise ValueError('Invalid save attempt ID.')
        if (attempt.page, attempt.action) not in self._actions:
            raise ValueError('This page action is not registered.')
        if (not isinstance(attempt.request_digest, AdmittedPayloadDigest)
                or isinstance(attempt.receipt, NoSaveAdmitted) or attempt.outcome is not SaveState.PENDING):
            raise ValueError('The save attempt must describe the admitted request.')
        admission: SaveOutcome | Literal[SaveAdmission.ACCEPTED]
        with self._lock:
            saved = self._read(key)
            if isinstance(saved, SaveAttempt):
                self._check_target(saved, attempt.target())
                if isinstance(saved.receipt, NoSaveAdmitted):
                    admission = SaveState.MISSING
                elif (saved.request_digest != attempt.request_digest or saved.receipt != attempt.receipt
                      or saved.words != attempt.words or saved.hold != attempt.hold):
                    raise AttemptMismatch('The save attempt belongs to a different request.')
                elif key in self._active:
                    admission = SaveState.PENDING
                elif from_hold and isinstance(saved.hold, HeldSend) and saved.outcome is SaveState.PENDING:
                    # Persist the replay guard before the held POST can write.
                    self._persist_pending(key, replace(saved, outcome=SaveState.UNKNOWN))
                    self._active[key] = attempt
                    admission = SaveAdmission.ACCEPTED
                elif saved.outcome is SaveState.PENDING and isinstance(saved.hold, DirectSave):
                    admission = SaveState.UNKNOWN
                else:
                    admission = saved.outcome
            elif saved is ReviewSaveAdmission.UNRECORDED and not from_hold:
                if isinstance(attempt.hold, HeldSend):
                    self._reserve_hold_reference(attempt.hold.hold_id, key)
                self._persist_pending(key, attempt)
                self._active[key] = attempt
                admission = SaveAdmission.ACCEPTED
            else:
                raise AttemptMismatch('The save attempt is unavailable for this request.')
        try:
            yield admission
        finally:
            if admission is SaveAdmission.ACCEPTED:
                with self._lock:
                    del self._active[key]

    @staticmethod
    def _check_target(saved: SaveAttempt, target: tuple[PageId, ActionKind, ItemIdentity]) -> None:
        if saved.target() != target:
            raise AttemptMismatch('The save attempt belongs to a different page action.')

    def finish(self, attempt: SaveAttempt, outcome: SaveOutcome) -> None:
        with self._lock:
            key = attempt.attempt
            if self._active.get(key) is not attempt:
                raise AttemptMismatch('The save attempt has no active write.')
            if outcome is not SaveState.PENDING:
                self._write(key, replace(attempt, outcome=outcome))

    def admit_page_hold(self, attempt: SaveAttempt, submit: Callable[[], send_hold.HeldFields]
                        ) -> send_hold.HeldFields | SaveOutcome:
        """Reserve and publish the hold under the same lock."""
        with self._lock:
            with self.processing(attempt) as admission:
                pass
            if admission is not SaveAdmission.ACCEPTED and admission is not SaveState.PENDING:
                return admission
            if attempt.attempt in self._active:
                return SaveState.PENDING
            try:
                return submit()
            except atomic_file.AtomicDurabilityUnconfirmed:
                raise
            except OSError:
                self._write(attempt.attempt, replace(attempt, outcome=HOLD_WRITE_REFUSAL))
                raise

    def outcome(self, page: PageId, action: ActionKind, item: ItemIdentity, attempt_id: AttemptId,
                words: SaveWords) -> SaveOutcome:
        """Resolve the receipt or persist an absence that blocks late admission."""
        if _ATTEMPT_ID.fullmatch(attempt_id) is None:
            raise ValueError('Invalid save attempt ID.')
        target = (page, action, item)
        adapter = self._actions[(page, action)]
        while True:
            with self._lock:
                saved = self._read(attempt_id)
                if saved is ReviewSaveAdmission.UNRECORDED and attempt_id not in self._active:
                    if not self.accepts_words(page, action, words):
                        raise ReportWordsTooLong('The report has too many words.')
                    missing = SaveAttempt(page, action, item, attempt_id, words, NoSaveAdmitted(), NoSaveAdmitted(),
                                          DirectSave(), SaveState.MISSING)
                    self._persist_pending(attempt_id, missing)
                    return SaveState.MISSING
                if not isinstance(saved, SaveAttempt):
                    if saved is ReviewSaveAdmission.UNRECORDED:
                        return SaveState.PENDING
                    raise AttemptMismatch('The save attempt belongs to a legacy Review request.')
                self._check_target(saved, target)
                if attempt_id in self._active:
                    return SaveState.PENDING
                if isinstance(saved.outcome, Saved) or saved.outcome in (SaveState.MISSING, SaveState.UNDONE):
                    return saved.outcome
            try:
                resolved = adapter.read_receipt(saved)
                if isinstance(saved.hold, HeldSend) and resolved is SaveState.UNKNOWN:
                    hold = self._held_result(saved.hold.hold_id)
                    if hold is send_hold.HoldState.UNDONE:
                        resolved = SaveState.UNDONE
                    elif hold is send_hold.HoldState.PENDING:
                        resolved = SaveState.PENDING
            except (OSError, ValueError):
                resolved = SaveState.UNKNOWN
            else:
                if resolved is SaveState.UNKNOWN and isinstance(saved.outcome, (Refused, DeliveryFailed)):
                    resolved = saved.outcome
            with self._lock:
                if attempt_id in self._active:
                    return SaveState.PENDING
                if self._read(attempt_id) != saved:
                    continue
                if resolved not in (SaveState.PENDING, SaveState.UNKNOWN) and resolved != saved.outcome:
                    self._write(attempt_id, replace(saved, outcome=resolved))
                return resolved

    def failure_words(self, attempt_id: AttemptId) -> SaveWords:
        with self._lock:
            saved = self._read(attempt_id)
            if not isinstance(saved, SaveAttempt):
                raise AttemptMismatch('The save attempt has no recorded words.')
            return saved.words

    def _reserve_hold_reference(self, hold_id: str, attempt: AttemptId) -> None:
        if not send_hold.valid_hold_id(hold_id):
            raise ValueError('Invalid hold ID.')
        current = self._read(hold_id)
        reference = HeldSaveAttemptReference(attempt)
        if current is ReviewSaveAdmission.UNRECORDED:
            self._persist_pending(hold_id, reference)
        elif current != reference:
            raise AttemptMismatch('The hold belongs to a different request.')

    def _held_save_attempt(self, hold_id: str, reference: HeldSaveAttemptReference) -> SaveAttempt | None:
        saved = self._read(reference.attempt)
        if isinstance(saved, SaveAttempt) and saved.hold == HeldSend(hold_id):
            return saved
        return None

    def _read(self, attempt: str) -> ReviewAttemptEntry | SaveAttempt | HeldSaveAttemptReference:
        if attempt in self._unwritten:
            return self._unwritten[attempt]
        try:
            fields = cast(object, json.loads(self._path(attempt).read_text(encoding='utf-8')))
        except FileNotFoundError:
            return ReviewSaveAdmission.UNRECORDED
        match fields:
            case {'format': 2}:
                return _decode_attempt(fields, attempt)
            case {'page_save_attempt': str(attempt_id)} if _ATTEMPT_ID.fullmatch(attempt_id):
                return HeldSaveAttemptReference(AttemptId(attempt_id))
            case {"outcome": "response_reserved", "delivery_id": str(delivery_id),
                  "response_delivery": {"card": str(card), "source": str(source), "words": str(words)},
                  "failure_attempt": str(failure_attempt)}:
                hold_id = cast(dict[str, object], fields).get('hold')
                return ReservedResponseSave(hold_id if isinstance(hold_id, str) else ReviewHoldAbsent.DIRECT_SAVE,
                                            delivery_id, ResponseFeedbackDeliveryTarget(card, Path(source), words), failure_attempt)
            case {"outcome": "saved", "words_saved": bool(words_saved)}:
                saved = cast(dict[str, object], fields)
                hold_id = saved.get('hold')
                delivery_id = saved.get('delivery_id')
                target: ResponseFeedbackDeliveryTarget | ReviewDeliveryRetryAbsent = ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE
                match saved.get('response_delivery'):
                    case {'card': str(card), 'source': str(source), 'words': str(words)}:
                        target = ResponseFeedbackDeliveryTarget(card, Path(source), words)
                    case _:
                        pass
                failure: ReviewDeliveryFailure | ReviewDeliveryFailureAbsent = ReviewDeliveryFailureAbsent.NO_REPORTED_FAILURE
                match saved.get('delivery_failure'):
                    case {'reason': str(reason), 'attempt': str(failed_attempt)}:
                        failure = ReviewDeliveryFailure(reason, failed_attempt)
                    case _:
                        pass
                running = saved.get('delivery_running')
                delivery_outcome = ReviewDeliveryInProgress(running, failure) if isinstance(running, str) else failure
                return SavedReviewAttempt(words_saved, hold_id if isinstance(hold_id, str) else ReviewHoldAbsent.DIRECT_SAVE,
                                          delivery_id if isinstance(delivery_id, str) else ReviewDeliveryIdAbsent.NO_MESSAGE,
                                          target, delivery_outcome)
            case {"refused": int(status), "reason": str(reason), "attempt": str(refused_attempt)}:
                return RefusedReviewSave(status, reason, refused_attempt)
            case {"hold": str(hold_id), "replay_started": bool(started)} if send_hold.valid_hold_id(hold_id):
                held = cast(dict[str, object], fields)
                origin = held.get('origin_attempt')
                return HeldReviewSave(hold_id, origin if isinstance(origin, str) else HoldOriginAttemptAbsent.LEGACY_HOLD,
                                      started, held.get('replay_unconfirmed') is True)
            case {"hold_reference": str(hold_id)} if send_hold.valid_hold_id(hold_id):
                return ReviewAttemptHoldReference(hold_id)
            case str(state):
                return ReviewSaveAttemptState(state)
            case _:
                raise ValueError('Invalid Review save receipt.')

    def _path(self, attempt: str) -> Path:
        if re.fullmatch(r'(?:[0-9a-f]{24}|[0-9a-f]{32})', attempt) is None:
            raise ValueError('Invalid save attempt ID.')
        return self.folder / attempt[:2] / f'{attempt}.json'

    def _record(self, attempt: str) -> tuple[str, ReviewSaveReceipt | Literal[ReviewSaveAdmission.UNRECORDED]]:
        entry = self._read(attempt)
        if isinstance(entry, SaveAttempt):
            # A new report can reserve a missing ID before an old Review POST arrives.
            return attempt, (ReviewSaveAttemptState.MISSING if entry.outcome is SaveState.MISSING
                             else ReviewSaveAttemptState.UNKNOWN)
        if isinstance(entry, HeldSaveAttemptReference):
            return attempt, ReviewSaveAttemptState.UNKNOWN
        if not isinstance(entry, ReviewAttemptHoldReference):
            return attempt, entry
        record = self._read(entry.hold_id)
        if isinstance(record, (ReviewAttemptHoldReference, SaveAttempt, HeldSaveAttemptReference)):
            raise ValueError('A Review hold cannot refer to another hold.')
        return entry.hold_id, record

    def _write(self, attempt: str, receipt: ReviewSaveReceipt | ReviewAttemptHoldReference | SaveAttempt |
               HeldSaveAttemptReference) -> None:
        fields: dict[str, object] | str
        match receipt:
            case SaveAttempt():
                fields = _encode_attempt(receipt)
            case ReviewAttemptHoldReference(hold_id):
                fields = {'hold_reference': hold_id}
            case HeldSaveAttemptReference(attempt_id):
                fields = {'page_save_attempt': attempt_id}
            case HeldReviewSave(hold_id, origin_attempt, replay_started, replay_unconfirmed):
                fields = {'hold': hold_id, 'replay_started': replay_started}
                if isinstance(origin_attempt, str):
                    fields['origin_attempt'] = origin_attempt
                if replay_unconfirmed:
                    fields['replay_unconfirmed'] = True
            case ReservedResponseSave():
                fields = {'outcome': 'response_reserved', 'delivery_id': receipt.delivery_id,
                          'response_delivery': receipt.response_delivery.receipt_fields(),
                          'failure_attempt': receipt.failure_attempt}
                if isinstance(receipt.hold_id, str):
                    fields['hold'] = receipt.hold_id
            case SavedReviewAttempt():
                fields = {'outcome': 'saved', 'words_saved': receipt.words_saved}
                if isinstance(receipt.hold_id, str):
                    fields['hold'] = receipt.hold_id
                if isinstance(receipt.delivery_id, str):
                    fields['delivery_id'] = receipt.delivery_id
                if (target := receipt.response_delivery) is not ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE:
                    fields['response_delivery'] = target.receipt_fields()
                if isinstance(receipt.delivery_outcome, ReviewDeliveryInProgress):
                    fields['delivery_running'] = receipt.delivery_outcome.failure_attempt
                if isinstance(failure := receipt.last_failure(), ReviewDeliveryFailure):
                    fields['delivery_failure'] = {'reason': failure.message, 'attempt': failure.failure_attempt,
                                                  'part': failure.part.value}
            case RefusedReviewSave(status, reason, refused_attempt):
                fields = {'refused': status, 'reason': reason, 'attempt': refused_attempt}
            case ReviewSaveAttemptState():
                fields = receipt.value
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file.write_text_atomic(self._path(attempt), json.dumps(fields), new_file_mode=0o600)
        _ = self._unwritten.pop(attempt, None)

    def _remember(self, attempt: str, receipt: ReviewSaveReceipt) -> None:
        try:
            self._write(attempt, receipt)
        except OSError as error:
            self._unwritten[attempt] = receipt
            print(f"review-links Review save receipt: {error}", file=sys.stderr)

    def _persist_pending(self, attempt: str, receipt: HeldReviewSave | ReviewAttemptHoldReference | SaveAttempt |
                         HeldSaveAttemptReference |
                         Literal[ReviewSaveAttemptState.PENDING, ReviewSaveAttemptState.MISSING]) -> None:
        self._write(attempt, receipt)
        # The atomic write syncs the shard. Sync the entries for its parent folders.
        atomic_file.sync_folder(self.folder)
        atomic_file.sync_folder(self.folder.parent)

    @contextmanager
    def review_processing(self, attempt: str, *, from_hold: bool = False, admitting_hold: bool = False
                   ) -> Generator[ReviewSaveOutcome | Literal[ReviewSaveAdmission.ACCEPTED]]:
        if not attempt:
            yield ReviewSaveAdmission.ACCEPTED
            return
        admitted: ReviewSaveOutcome | Literal[ReviewSaveAdmission.ACCEPTED]
        lease = object()
        with self._lock:
            record, receipt = self._record(attempt)
            if admitting_hold and isinstance(receipt, HeldReviewSave):
                admitted = ReviewSaveAdmission.ACCEPTED
            elif record in self._active or isinstance(receipt, ReservedResponseSave) or (isinstance(receipt, HeldReviewSave)
                                             and (not from_hold or receipt.replay_started)) or (
                    isinstance(receipt, SavedReviewAttempt) and isinstance(receipt.delivery_outcome, ReviewDeliveryInProgress)):
                admitted = ReviewSaveAttemptState.PENDING
            elif receipt is ReviewSaveAdmission.UNRECORDED or isinstance(receipt, HeldReviewSave):
                self._active[record] = lease
                admitted = ReviewSaveAdmission.ACCEPTED
            else:
                admitted = receipt
        try:
            yield admitted
        finally:
            if admitted is ReviewSaveAdmission.ACCEPTED:
                with self._lock:
                    if self._active.get(record) is lease:
                        del self._active[record]

    def start_save(self, attempt: str) -> str | ReviewHoldAbsent:
        """Persist the pending attempt before the Review action can write."""
        if attempt:
            with self._lock:
                record, receipt = self._record(attempt)
                if isinstance(receipt, HeldReviewSave):
                    self._persist_pending(record, replace(receipt, replay_started=True))
                    return receipt.hold_id
                self._persist_pending(attempt, ReviewSaveAttemptState.PENDING)
        return ReviewHoldAbsent.DIRECT_SAVE

    def finish_review(self, attempt: str, outcome: ReviewSaveOutcome) -> None:
        if attempt:
            with self._lock:
                record, receipt = self._record(attempt)
                if (receipt in (ReviewSaveAdmission.UNRECORDED, ReviewSaveAttemptState.PENDING)
                        or isinstance(receipt, (HeldReviewSave, ReservedResponseSave))):
                    self._remember(record, outcome)

    def reserve_response(self, attempt: str, reservation: ReservedResponseSave) -> None:
        with self._lock:
            record, _ = self._record(attempt)
            self._write(record, reservation)

    def prepare_delivery(self, attempt: str, receipt: SavedReviewAttempt) -> None:
        if attempt:
            with self._lock:
                record, _ = self._record(attempt)
                self._write(record, receipt)

    def record_delivery(self, attempt: str, receipt: SavedReviewAttempt) -> None:
        if attempt:
            with self._lock:
                record, _ = self._record(attempt)
                self._remember(record, receipt)

    @contextmanager
    def retrying(self, attempt: str) -> Generator[ReviewSaveOutcome]:
        with self._lock:
            record, receipt = self._record(attempt)
            current: ReviewSaveOutcome = ReviewSaveAttemptState.MISSING
            if record in self._active:
                current = ReviewSaveAttemptState.PENDING
            elif isinstance(receipt, ReservedResponseSave):
                current = ReviewSaveAttemptState.PENDING
            elif isinstance(receipt, SavedReviewAttempt):
                current = receipt
                self._active[record] = current
        try:
            yield current
        finally:
            if isinstance(current, SavedReviewAttempt):
                with self._lock:
                    del self._active[record]

    def hold(self, attempt: str, request_id: str, submit: Callable[[str], send_hold.HeldFields]
             ) -> send_hold.HeldFields | ReviewSaveOutcome:
        if not attempt:
            return submit(request_id)
        with self._lock:
            record, receipt = self._record(attempt)
            hold_id = record if record != attempt else request_id or send_hold.new_hold_id()
            try:
                if record == attempt and receipt is ReviewSaveAdmission.UNRECORDED:
                    _, receipt = self._record(hold_id)
                    if receipt is ReviewSaveAdmission.UNRECORDED:
                        receipt = HeldReviewSave(hold_id, attempt)
                        self._persist_pending(hold_id, receipt)
                    self._persist_pending(attempt, ReviewAttemptHoldReference(hold_id))
            except OSError as error:
                raise ReviewHoldReceiptFailed(str(error)) from error
            if isinstance(receipt, (ReviewSaveAttemptState, SavedReviewAttempt, RefusedReviewSave)):
                return receipt
            if isinstance(receipt, ReservedResponseSave):
                return ReviewSaveAttemptState.PENDING
            if isinstance(receipt, HeldReviewSave) and (receipt.replay_started or receipt.replay_unconfirmed):
                return {'hold': hold_id, 'seconds': 0}
            try:
                held = submit(hold_id)
            except OSError as error:
                raise ReviewHoldReceiptFailed(str(error)) from error
            _ = self._active.pop(attempt, None)
            return held

    def record_hold_replay(self, hold_id: str, outcome: send_hold.HoldReplayOutcome) -> send_hold.HeldResponse:
        """Resolve a held receipt if the Review handler did not record the save."""
        response = send_hold.replay_response(hold_id, outcome)
        try:
            with self._lock:
                receipt = self._read(hold_id)
                if isinstance(receipt, HeldSaveAttemptReference):
                    saved = self._held_save_attempt(hold_id, receipt)
                    if saved is not None and saved.outcome is SaveState.PENDING and saved.attempt not in self._active:
                        resolved = (Refused('The server could not release the hold.', 'save')
                                    if isinstance(outcome, send_hold.HoldReplayRefused) else SaveState.UNKNOWN)
                        self._write(saved.attempt, replace(saved, outcome=resolved))
                if isinstance(receipt, HeldReviewSave):
                    if (isinstance(outcome, send_hold.HoldReplayRefused) and not receipt.replay_started
                            and isinstance(receipt.origin_attempt, str)):
                        refused = RefusedReviewSave(response.status, "The server could not release the hold.",
                                                    receipt.origin_attempt)
                        self._remember(hold_id, refused)
                        return replace(response, body=b'{"review_save_record": true}')
                    if not receipt.replay_unconfirmed:
                        self._remember(hold_id, replace(receipt, replay_unconfirmed=True))
        except (OSError, ValueError) as error:
            print(f"review-links Review hold outcome {hold_id}: {error}", file=sys.stderr)
        return response

    def review_outcome(self, attempt: str, status: change_page.DeliveryStatus,
                       read_delivery: Callable[[ResponseFeedbackDeliveryTarget, change_page.DeliveryStatus, str],
                                               change_page.DeliveryOutcome | Literal[ReviewSaveAttemptState.PENDING]]
                       ) -> ReviewSaveOutcome:
        from scripts.review_links import change_page

        with self._lock:
            record, receipt = self._record(attempt)
            if isinstance(receipt, SavedReviewAttempt) and not isinstance(receipt.delivery_outcome, ReviewDeliveryInProgress):
                return receipt
            if isinstance(receipt, (ReviewSaveAttemptState, RefusedReviewSave)):
                return receipt
            if record in self._active:
                return ReviewSaveAttemptState.PENDING
            if isinstance(receipt, HeldReviewSave):
                return ReviewSaveAttemptState.UNKNOWN if receipt.replay_unconfirmed else ReviewSaveAttemptState.PENDING
            if receipt is ReviewSaveAdmission.UNRECORDED:
                self._persist_pending(record, ReviewSaveAttemptState.MISSING)
                return ReviewSaveAttemptState.MISSING
        target, delivery_id = receipt.response_delivery, receipt.delivery_id
        if target is ReviewDeliveryRetryAbsent.NO_SAVED_RESPONSE or not isinstance(delivery_id, str):
            return ReviewSaveAttemptState.PENDING
        outcome = read_delivery(target, status, delivery_id)
        if outcome is ReviewSaveAttemptState.PENDING:
            return outcome
        saved = receipt.confirmed_save() if isinstance(receipt, ReservedResponseSave) else receipt
        running = saved.delivery_outcome
        if not isinstance(running, ReviewDeliveryInProgress):
            return saved
        unconfirmed = isinstance(outcome, change_page.DeliveryUnconfirmed)
        resolved = saved if unconfirmed else saved.with_delivery_result(outcome, running.failure_attempt)
        with self._lock:
            if record in self._active or self._read(record) != receipt:
                return ReviewSaveAttemptState.PENDING
            if resolved != receipt:
                self._remember(record, resolved)
        return replace(saved, delivery_outcome=running.failure_after_interruption()) if unconfirmed else resolved

    def undo(self, hold_id: str) -> None:
        with self._lock:
            receipt = self._read(hold_id)
            if isinstance(receipt, HeldReviewSave):
                self._remember(hold_id, ReviewSaveAttemptState.UNDONE)
            elif isinstance(receipt, HeldSaveAttemptReference):
                saved = self._held_save_attempt(hold_id, receipt)
                if saved is not None and saved.outcome is SaveState.PENDING:
                    self._persist_pending(saved.attempt, replace(saved, outcome=SaveState.UNDONE))
