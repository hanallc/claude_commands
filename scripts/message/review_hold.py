"""Store messages for producer batches and paused sessions."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from threading import get_ident
from time import time
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone

if TYPE_CHECKING:
    from scripts.production.staff import Kind, StaffId, StaffRow, StaffSnapshot


URGENT_PREFIX = "URGENT:"
RELEASED_AT = "Released at "
PAUSE_NOTICE = "Finish your current turn. Hold at the prompt. Do not start new work. Wait for agents resume."
PAUSE_CONTINUATION = "Continue where you stopped."
RESUME_WORKERS_NOTICE = "Resume your existing workers. Do not open new workers."
PAUSE_FILE_NOTICE = "Read the messages held during the pause in "
PAUSE_FOLLOWUP_NOTICE = "Read the messages that arrived while resume was pending in "


class SessionMessageKind(Enum):
    ORDINARY = "ordinary message"
    USER_ANNOUNCEMENT = "user announcement"


@dataclass(frozen=True)
class ReviewMessage:
    sender: str
    sent: float
    text: str
    native_id: str = "unavailable"
    key: str = ""
    key_recipient: str = ""
    once_per_key: bool = False
    message_id: str = field(default_factory=lambda: str(uuid4()), compare=False)


def message_state_directory() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "message"


@contextmanager
def lock_message_state(directory: Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_message_keys(directory: Path) -> object:
    try:
        return cast(object, json.loads((directory / "keys.json").read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def write_message_keys(directory: Path, keys: object) -> None:
    write_text_atomic(directory / "keys.json", json.dumps(keys, indent=2, sort_keys=True) + "\n")


@contextmanager
def message_keys(directory: Path, lock: AbstractContextManager[None]) -> Generator[object]:
    """Save changes to the message keys under the message state lock."""
    with lock:
        keys = read_message_keys(directory)
        before = json.dumps(keys, sort_keys=True)
        yield keys
        if json.dumps(keys, sort_keys=True) != before:
            write_message_keys(directory, keys)


class _ReleaseKeyState(TypedDict):
    last: dict[str, str]
    once_accepted: NotRequired[bool]


def record_released_acceptances(held: tuple[ReviewMessage, ...], fallback_recipient: str, at: float, *,
                                directory: Path) -> None:
    """Start the repeat window for each key when its message reaches the recipient."""
    keyed = [(item.key, item.key_recipient or fallback_recipient) for item in held if item.key]
    if not keyed:
        return
    accepted_at = datetime.fromtimestamp(at, timezone.utc)
    with message_keys(directory, lock_message_state(directory)) as records:
        states = cast(dict[str, _ReleaseKeyState], records)
        for key, address in keyed:
            state = states.setdefault(key, {"last": {}})
            last = state["last"].get(address)
            if last is None or datetime.fromisoformat(last) < accepted_at:
                state["last"][address] = accepted_at.isoformat()
        for item in held:
            if item.key and item.once_per_key:
                states[item.key]["once_accepted"] = True


class NoTypedPrompt(Enum):
    UNRECORDED = "no typed prompt"


@dataclass(frozen=True)
class BatchRecipientKey:
    """The staff ID or conversation ID that owns the saved messages."""

    value: str

    def __post_init__(self) -> None:
        if not self.value or Path(self.value).name != self.value or self.value.startswith("."):
            raise ValueError("invalid batch recipient ID")

    @property
    def state_path(self) -> Path:
        return _batch_directory() / (self.value + ".json")


@dataclass(frozen=True)
class ProducerReleaseTime:
    epoch: float


class NoReservedMessageBatch(Enum):
    EMPTY = "no reserved message batch"


@dataclass(frozen=True)
class ReservedMessageBatch:
    """The messages and the fixed receipt for one release attempt."""

    id: str
    messages: tuple[ReviewMessage, ...]
    urgent_id: str = ""

    @property
    def receipt(self) -> str:
        return f"producer-batch:{self.id}"


ProducerBatchKey = BatchRecipientKey
ProducerBatch = ReservedMessageBatch
NoProducerBatch = NoReservedMessageBatch


@dataclass(frozen=True)
class ScheduledProducerTimer:
    unit: str
    release: ProducerReleaseTime


class NoScheduledProducerTimer(Enum):
    UNSCHEDULED = "no producer timer"


@dataclass(frozen=True)
class SavedBatchPauseTransfer:
    receipt: str
    resume_key: str
    messages: tuple[ReviewMessage, ...]
    urgent_id: str = ""


class BatchWait(Enum):
    """When kept messages to one recipient go out."""
    GROUP = "group"  # A producer: every normal message waits for its group.
    WHILE_TYPING = "while_typing"  # A showrunner: messages wait only while nate types in its tab.


class NoBatchWait(Enum):
    DIRECT = "the recipient takes each message at once"


BATCH_WAITS: dict[Kind, BatchWait] = {"producer": BatchWait.GROUP, "showrunner": BatchWait.WHILE_TYPING}


def batch_wait(kind: Kind) -> BatchWait | NoBatchWait:
    return BATCH_WAITS.get(kind, NoBatchWait.DIRECT)


@dataclass(frozen=True)
class RecipientBatchState:
    typed_at: float | NoTypedPrompt = NoTypedPrompt.UNRECORDED
    messages: tuple[ReviewMessage, ...] = ()
    releasing: ReservedMessageBatch | NoReservedMessageBatch = NoReservedMessageBatch.EMPTY
    ready: bool = False
    timer: ScheduledProducerTimer | NoScheduledProducerTimer = NoScheduledProducerTimer.UNSCHEDULED
    paused: tuple[SavedBatchPauseTransfer, ...] = ()
    legacy_sources: tuple[str, ...] = ()
    release_legacy: bool = False
    wait: BatchWait = BatchWait.GROUP

    @property
    def committed(self) -> tuple[ReviewMessage, ...]:
        paused = tuple(message for transfer in self.paused for message in transfer.messages)
        if isinstance(self.releasing, ReservedMessageBatch):
            return (*paused, *self.releasing.messages)
        return paused

    @property
    def saved(self) -> tuple[ReviewMessage, ...]:
        return (*self.committed, *self.messages)


class AlreadyKeptForReview:
    """A saved message already owns this key."""


def producer_batch_minutes() -> float:
    return conf.read("send").number("producer_batch_minutes")


def _review_root() -> Path:
    return Path.home() / ".local/state/adhoc_review"


def _legacy_hold_directory() -> Path:
    return _review_root() / ".holds"


def _batch_directory() -> Path:
    return _review_root() / ".batches"


def held_file(key: BatchRecipientKey) -> Path:
    return _legacy_hold_directory() / (key.value + ".held.md")


@contextmanager
def _file_lock(path: Path, mode: int) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as lock:
        fcntl.flock(lock, mode)
        yield


def _locked(path: Path) -> AbstractContextManager[None]:
    return _file_lock(path.with_suffix(".lock"), fcntl.LOCK_EX)


@contextmanager
def _try_file_lock(path: Path) -> Generator[bool]:
    with ExitStack() as locks:
        try:
            _ = locks.enter_context(_file_lock(path, fcntl.LOCK_EX | fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True


def _read_batch_record(path: Path) -> dict[str, object]:
    try:
        return cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}


def _read_state(path: Path) -> RecipientBatchState:
    return _decode_state(path, _read_batch_record(path))


def _decode_state(path: Path, value: dict[str, object]) -> RecipientBatchState:
    typed = value.get("typed_at")
    typed_at: float | NoTypedPrompt = NoTypedPrompt.UNRECORDED
    if isinstance(typed, (int, float)):
        typed_at = float(typed)
    elif "typed_at" not in value:
        try:
            prompt = _legacy_hold_directory() / path.with_suffix(".prompt").name
            typed_at = float(prompt.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
    messages = _read_messages(cast(list[dict[str, str | float | bool]], value.get("messages", [])))
    releasing: ReservedMessageBatch | NoReservedMessageBatch = NoReservedMessageBatch.EMPTY
    release = cast(dict[str, object], value.get("releasing") or {})
    if release:
        releasing = ReservedMessageBatch(str(release["id"]),
                                  _read_messages(cast(list[dict[str, str | float | bool]], release["messages"])),
                                  str(release.get("urgent_id", "")))
    legacy = _read_messages(cast(list[dict[str, str | float | bool]], value.get("reserved", [])))
    timer: ScheduledProducerTimer | NoScheduledProducerTimer = NoScheduledProducerTimer.UNSCHEDULED
    timer_record = cast(dict[str, object], value.get("timer") or {})
    if timer_record:
        timer = ScheduledProducerTimer(str(timer_record["unit"]), ProducerReleaseTime(cast(float, timer_record["epoch"])))
    paused = tuple(SavedBatchPauseTransfer(str(item["receipt"]), str(item["resume_key"]),
                       _read_messages(cast(list[dict[str, str | float | bool]], item["messages"])),
                       str(item.get("urgent_id", "")))
                   for item in cast(list[dict[str, object]], value.get("paused", [])))
    saved = (*legacy, *messages)
    if _is_legacy_review(value):
        saved = tuple(item if item.message_id else replace(item, message_id=hashlib.sha256(
            f"{path.name}:{index}:{json.dumps(asdict(item), sort_keys=True)}".encode()).hexdigest())
            for index, item in enumerate(saved))
    return RecipientBatchState(typed_at, saved, releasing,
                              value.get("ready") is True or value.get("release_pending") is True, timer, paused,
                              tuple(cast(list[str], value.get("legacy_sources", []))),
                              value.get("release_legacy") is True,
                              BatchWait.WHILE_TYPING if value.get("wait") == BatchWait.WHILE_TYPING.value
                              else BatchWait.GROUP)


def _read_messages(messages: list[dict[str, str | float | bool]]) -> tuple[ReviewMessage, ...]:
    return tuple(
        ReviewMessage(str(item["sender"]), float(item["sent"]), str(item["text"]),
                      str(item.get("native_id", "unavailable")), str(item.get("key", "")),
                      str(item.get("key_recipient", "")),
                      item.get("once_per_key", str(item.get("key", "")).startswith("agents-resume:")) is True,
                      str(item.get("message_id", "")))
        for item in messages)


def _write_state(path: Path, state: RecipientBatchState) -> None:
    release = state.releasing
    timer = state.timer
    record = {"typed_at": None if isinstance(state.typed_at, NoTypedPrompt) else state.typed_at,
              "messages": [asdict(item) for item in state.messages],
              "releasing": asdict(release) if isinstance(release, ReservedMessageBatch) else None,
              "ready": state.ready,
              "timer": {"unit": timer.unit, "epoch": timer.release.epoch}
              if isinstance(timer, ScheduledProducerTimer) else None,
              "paused": [asdict(transfer) for transfer in state.paused],
              "legacy_sources": state.legacy_sources,
              "release_legacy": state.release_legacy,
              "wait": state.wait.value}
    write_text_atomic(path, json.dumps(record), new_file_mode=0o600)


def _is_legacy_review(record: dict[str, object]) -> bool:
    return "typed_at" not in record and "messages" in record


def import_legacy_review(key: BatchRecipientKey, session: str, *, release_now: bool) -> bool:
    """Move old review messages to their recipient's fixed batch."""
    path = key.state_path
    sources = tuple(_legacy_hold_directory() / (identity + ".json")
                    for identity in dict.fromkeys((key.value, BatchRecipientKey(session).value)))
    if not path.exists() and not any(source.exists() for source in sources):
        return False
    with _locked(path):
        state = _read_state(path)
        for source in sources:
            if not source.exists():
                continue
            with _locked(source):
                record = _read_batch_record(source)
                if not _is_legacy_review(record):
                    continue
                legacy = _decode_state(source, record)
                identity = hashlib.sha256((source.stem + json.dumps(record, sort_keys=True)).encode()).hexdigest()
                if identity not in state.legacy_sources:
                    typed = state.typed_at
                    if isinstance(legacy.typed_at, float):
                        typed = legacy.typed_at if isinstance(typed, NoTypedPrompt) else max(typed, legacy.typed_at)
                    seen = {item.message_id for item in state.saved if item.message_id}
                    messages = tuple(item for item in legacy.messages if not item.message_id or item.message_id not in seen)
                    updated = replace(state, typed_at=typed, messages=(*state.messages, *messages),
                                      legacy_sources=(*state.legacy_sources, identity),
                                      ready=state.ready or release_now, release_legacy=release_now)
                    state = updated if release_now else _schedule_pending(key, updated, time())
                    if state is updated:
                        _write_state(path, state)
                elif not release_now:
                    state = _schedule_pending(key, state, time())
                source.unlink(missing_ok=True)
        return state.release_legacy and bool(state.messages or isinstance(state.releasing, ReservedMessageBatch))


def sweep_legacy_reviews(read_staff: Callable[[], StaffSnapshot], *,
                         message_kind: SessionMessageKind = SessionMessageKind.ORDINARY) -> None:
    """Move every matched legacy hold to its fixed staff batch."""
    if message_kind is SessionMessageKind.USER_ANNOUNCEMENT:
        return
    paths = tuple(_legacy_hold_directory().glob("*.json"))
    if not paths:
        return
    from scripts.production import staff

    try:
        record = read_staff()
    except staff.StaffAbsent:
        return
    for path in paths:
        row = record.by_current_session(path.stem)
        if row is None:
            continue
        try:
            _ = import_legacy_review(BatchRecipientKey(str(row.id)), path.stem, release_now=row.kind != "producer")
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"saved review messages: {error}", file=sys.stderr)


def kept_once(key: str) -> bool:
    """Recover acceptance from a saved batch or pause file."""
    for path in (*_batch_directory().glob("*.json"), *_legacy_hold_directory().glob("*.json")):
        try:
            state = _read_state(path)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if any(item.key == key and item.once_per_key for item in state.saved):
            return True
    marker = _key_marker(_pause_once_key(key))
    for pattern in ("*.held.md", "*.closed.md", "*.next.md"):
        for path in _pause_root().glob(pattern):
            try:
                if marker in path.read_text(encoding="utf-8"):
                    return True
            except FileNotFoundError:
                continue
    return False


def _pause_root() -> Path:
    return _review_root() / ".pause-holds"


def _pause_lock_path(identity: StaffId) -> Path:
    return _pause_root() / (hashlib.sha256(identity.encode()).hexdigest() + ".lock")


_pause_locks: ContextVar[frozenset[tuple[int, int, Path]]] = ContextVar("pause_locks", default=frozenset())


@contextmanager
def pause_lock(identity: StaffId) -> Generator[None]:
    """Serialize deliveries and let a nested send reuse its thread's lock."""
    path = _pause_lock_path(identity)
    owner = (os.getpid(), get_ident(), path)
    active = _pause_locks.get()
    if owner in active:
        yield
        return
    with _file_lock(path, fcntl.LOCK_EX):
        token = _pause_locks.set(active | {owner})
        try:
            yield
        finally:
            _pause_locks.reset(token)


def try_pause_lock(identity: StaffId) -> AbstractContextManager[bool]:
    return _try_file_lock(_pause_lock_path(identity))


class NoDirectorPause:
    """The recipient has no pause left to release."""


class PausedDirector:
    """The director has a pause record."""


class AwaitingContinuation:
    """Resume has not sealed the held messages."""


class SealedContinuation:
    """The continuation has a fixed copy of the held messages."""


class NoPauseFollowup:
    """No messages arrived after the seal."""


@dataclass(frozen=True)
class PauseFollowup:
    path: Path
    key: str


def _pause_once_key(key: str) -> str:
    return f"pause-once:{key}"


@dataclass(frozen=True)
class LocalPauseHold:
    """This machine holds the message."""


@dataclass(frozen=True)
class PeerPauseHold:
    """The named peer holds the message."""

    alias: str


@dataclass(frozen=True)
class UnknownPauseLocation:
    """The saved answer does not name the machine."""


type PauseLocation = LocalPauseHold | PeerPauseHold | UnknownPauseLocation


@dataclass(frozen=True)
class PauseReviewDelivery:
    recipient: str
    key: str

    def marker(self) -> str:
        return "pause-review-delivery:" + json.dumps([self.recipient, self.key])

    def path(self) -> Path:
        digest = hashlib.sha256(self.marker().encode()).hexdigest()
        return _pause_root() / "review-delivery" / digest


@dataclass(frozen=True)
class PauseHeldMessage:
    message: ReviewMessage
    receipt: str

    @classmethod
    def incoming(cls, message: ReviewMessage) -> PauseHeldMessage:
        receipt = _pause_once_key(message.key) if message.once_per_key else f"pause-message:{message.message_id}"
        return cls(message, receipt)

    @classmethod
    def queued(cls, message: ReviewMessage, identity: str) -> PauseHeldMessage:
        receipt = _pause_once_key(message.key) if message.once_per_key else f"pause-queue:{identity}"
        return cls(message, receipt)


@dataclass(frozen=True)
class PauseFiles:
    identity: StaffId
    continuation_key: str

    @property
    def followup_key(self) -> str:
        return f"pause-followup:{self.continuation_key}"

    @property
    def path(self) -> Path:
        digest = hashlib.sha256(self.identity.encode()).hexdigest()
        return _pause_root() / f"{digest}.held.md"

    @property
    def sealed_path(self) -> Path:
        digest = hashlib.sha256(self.continuation_key.encode()).hexdigest()
        return _pause_root() / f"{digest}.closed.md"

    def restore_legacy(self) -> None:
        legacy = self.sealed_path.with_suffix("").with_suffix(".held.md")
        if not legacy.exists():
            return
        marker = f"\n<!-- imported pause {legacy.stem} -->\n"
        contents = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        if marker not in contents:
            write_text_atomic(self.path, contents + marker + legacy.read_text(encoding="utf-8"),
                              new_file_mode=0o600)

    def discard_accepted(self) -> None:
        if self.sealed_path.exists():
            self.path.unlink(missing_ok=True)

    def late_messages(self) -> str:
        try:
            sealed = self.sealed_path.read_text(encoding="utf-8")
            contents = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        if not contents.startswith(sealed):
            raise ValueError(f"{self.path}: the open file differs from the sealed batch")
        return contents[len(sealed):].lstrip("\n")

    def followup_pending(self, directory: Path) -> bool:
        return not continuation_accepted(self.followup_key, directory) and bool(self.late_messages())

    def delivery_complete(self, directory: Path) -> bool:
        return continuation_accepted(self.continuation_key, directory) and not self.followup_pending(directory)

    def followup(self) -> PauseFollowup | NoPauseFollowup:
        late = self.late_messages()
        if not late:
            return NoPauseFollowup()
        path = self.sealed_path.with_suffix("").with_suffix(".next.md")
        write_text_atomic(path, late, new_file_mode=0o600)
        return PauseFollowup(path, self.followup_key)

    def reopen(self) -> None:
        self.sealed_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class DirectorPauseHold(PauseFiles):
    stage: PausedDirector | AwaitingContinuation | SealedContinuation

    def keep(self, messages: tuple[PauseHeldMessage, ...], at: float) -> None:
        if messages:
            self.restore_legacy()
            _ = _file_once(self.path, tuple(replace(item.message, key=item.receipt) for item in messages),
                           _release_header(at))

    def keep_review_delivery(self, message: ReviewMessage, at: float) -> None:
        delivery = PauseReviewDelivery(self.identity, message.key)
        path = delivery.path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_text_atomic(path, self.continuation_key, new_file_mode=0o600)
        held = (PauseHeldMessage.incoming(message) if message.once_per_key
                else PauseHeldMessage(message, delivery.marker()))
        self.keep((held,), at)

    def continuation_notice(self) -> str:
        if not self.sealed_path.exists():
            self.restore_legacy()
            contents = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
            write_text_atomic(self.sealed_path, contents, new_file_mode=0o600)
        return f"{PAUSE_FILE_NOTICE}{self.sealed_path}."

    def keep_review(self, held: tuple[ReviewMessage, ...], at: float) -> None:
        occurrences: dict[str, int] = {}
        messages: list[PauseHeldMessage] = []
        for message in held:
            if message.once_per_key or message.message_id:
                messages.append(PauseHeldMessage.incoming(message))
                continue
            fields = asdict(message)
            del fields["message_id"]
            digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
            occurrences[digest] = occurrences.get(digest, 0) + 1
            messages.append(PauseHeldMessage(message, f"pause-review:{digest}:{occurrences[digest]}"))
        self.keep(tuple(messages), at)


def director_pause(row: StaffRow, *, directory: Path) -> DirectorPauseHold | NoDirectorPause:
    from scripts.production import staff

    if isinstance(row.paused, staff.Paused):
        key = row.resume_pending.key if isinstance(row.resume_pending, staff.ResumePending) else row.paused.resume_key(row.id)
        return DirectorPauseHold(row.id, key, PausedDirector())
    pending = row.resume_pending
    if isinstance(pending, staff.ResumePending) and not continuation_accepted(pending.key, directory):
        hold = DirectorPauseHold(row.id, pending.key, AwaitingContinuation())
        return replace(hold, stage=SealedContinuation()) if hold.sealed_path.exists() else hold
    return NoDirectorPause()


def continuation_accepted(key: str, directory: Path) -> bool:
    state = cast(dict[str, dict[str, object]], read_message_keys(directory)).get(key, {})
    return bool(state.get("once_accepted") or state.get("once_confirmed"))


def released_pause_reviews(deliveries: set[PauseReviewDelivery], directory: Path) -> set[PauseReviewDelivery]:
    """Confirm reviews that an accepted pause file contains."""
    if not deliveries:
        return set()
    tracked: dict[PauseReviewDelivery, str] = {}
    for delivery in deliveries:
        try:
            tracked[delivery] = delivery.path().read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    state = read_message_keys(directory)
    keys = cast(dict[str, object], state) if isinstance(state, dict) else {}
    contents: dict[Path, str] = {}
    released: set[PauseReviewDelivery] = set()
    for delivery, continuation in tracked.items():
        digest = hashlib.sha256(continuation.encode()).hexdigest()
        for key, suffix in ((continuation, ".closed.md"), ("pause-followup:" + continuation, ".next.md")):
            entry = keys.get(key)
            if not isinstance(entry, dict):
                continue
            receipt = cast(dict[str, object], entry)
            if not (receipt.get("once_accepted") or receipt.get("once_confirmed")):
                continue
            path = _pause_root() / (digest + suffix)
            if path not in contents:
                try:
                    contents[path] = path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    contents[path] = ""
            if any(_key_marker(marker) in contents[path]
                   for marker in (delivery.marker(), _pause_once_key(delivery.key))):
                released.add(delivery)
                break
    released.update(_released_legacy_reviews(deliveries - tracked.keys(), directory, keys))
    return released


@dataclass(frozen=True)
class LegacyPauseMessage:
    file: str
    sent: str
    text: str
    native_id: str


def _released_legacy_reviews(deliveries: set[PauseReviewDelivery], directory: Path,
                             keys: dict[str, object]) -> set[PauseReviewDelivery]:
    """Match old holds to an accepted continuation with their send log entry."""
    if not deliveries:
        return set()
    recipients = {delivery.recipient for delivery in deliveries}
    files: dict[str, list[tuple[Path, datetime]]] = {}
    for key, entry in keys.items():
        if not isinstance(entry, dict):
            continue
        receipt = cast(dict[str, object], entry)
        if not (receipt.get("once_accepted") or receipt.get("once_confirmed")):
            continue
        continuation = key.removeprefix("pause-followup:")
        prefix, _, reference = continuation.partition(":")
        recipient, _, since = reference.partition(":")
        if prefix != "agents-resume" or recipient not in recipients:
            continue
        try:
            paused_at = datetime.fromisoformat(since)
            if paused_at.tzinfo is None:
                continue
        except ValueError:
            continue
        suffix = ".closed.md" if key == continuation else ".next.md"
        digest = hashlib.sha256(continuation.encode()).hexdigest()
        files.setdefault(recipient, []).append((_pause_root() / (digest + suffix), paused_at))
    if not files:
        return set()
    messages: dict[str, set[LegacyPauseMessage]] = {
        delivery.key: set() for delivery in deliveries if delivery.recipient in files
    }
    hold_names = {PauseFiles(cast("StaffId", recipient), "").path.name for recipient in files}
    matching_keys: dict[LegacyPauseMessage, set[str]] = {}
    try:
        with (directory / "log.jsonl").open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    row = cast(object, json.loads(line))
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                fields = cast(dict[str, object], row)
                key = fields.get("key")
                if not isinstance(key, str) or not key.startswith("review:") or fields.get("outcome") != "kept":
                    continue
                message = _legacy_pause_message(fields)
                if message is None or message.file not in hold_names:
                    continue
                matching_keys.setdefault(message, set()).add(key)
                if key in messages:
                    messages[key].add(message)
    except OSError:
        pass
    released: set[PauseReviewDelivery] = set()
    for delivery in deliveries:
        if delivery.recipient not in files:
            continue
        hold = PauseFiles(cast("StaffId", delivery.recipient), "").path.name
        for path, paused_at in files[delivery.recipient]:
            try:
                written_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                contents = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if (_key_marker(_pause_once_key(delivery.key)) in contents
                    or any(_legacy_message_in_pause(message, paused_at, written_at, contents)
                           for message in messages[delivery.key]
                           if message.file == hold and len(matching_keys[message]) == 1)):
                released.add(delivery)
                break
    return released


def _legacy_pause_message(row: dict[str, object]) -> LegacyPauseMessage | None:
    detail, sent, text, native_id = (row.get(field) for field in ("detail", "time", "text", "sender_native_id"))
    if not (isinstance(detail, str) and isinstance(sent, str) and isinstance(text, str)
            and isinstance(native_id, str)):
        return None
    member, _, path = detail.partition("; held in ")
    if member.endswith(" is paused") and path:
        return LegacyPauseMessage(Path(path).name, sent, text, native_id)
    return None


def _legacy_message_in_pause(message: LegacyPauseMessage, paused_at: datetime,
                             written_at: datetime, contents: str) -> bool:
    try:
        sent_at = datetime.fromisoformat(message.sent)
    except ValueError:
        return False
    if sent_at.tzinfo is None or not paused_at <= sent_at <= written_at:
        return False
    header = "\n" + _release_header(sent_at.timestamp()) + " ("
    preview = message.text if message.text.startswith(URGENT_PREFIX) else f"{URGENT_PREFIX} {message.text}"
    body = "\n".join("   " + line for line in quote_sender_lines(preview).splitlines())
    expected = f"\n   Sender native id: {message.native_id}\n{body}"
    separator = "\n" + RELEASED_AT
    return any((separator + section).startswith(header) and section.rstrip("\n").endswith(expected)
               for section in ("\n" + contents).split(separator)[1:])


def _zone_time(at: datetime, form: str, *, unreadable: str) -> str:
    """Give the time in the user zone; on an unreadable zone, print `unreadable` and the error."""
    try:
        zone = user_zone()
    except (OSError, ValueError) as error:
        print(f"{unreadable}: " + " ".join(str(error).split())[:300], file=sys.stderr)
        return ""
    local = at.astimezone(zone)
    return f"{local:{form}} {local.tzname() or zone.key}"


def sent_line(at: datetime) -> str:
    time = _zone_time(at, "%H:%M", unreadable="send.py: Sent line omitted")
    return f"\nSent: {time}" if time else ""


MESSAGE_LINE_BREAK = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


def quote_sender_lines(text: str) -> str:
    """Separate caller text from generated sender metadata."""
    normalized = MESSAGE_LINE_BREAK.sub("\n", text)
    return re.sub(r"(?m)^([^\S\n]*Sender native id:)", r"> \1", normalized)


def numbered_entries(messages: tuple[ReviewMessage, ...]) -> str:
    """Number the messages in sent order with sender, Sent line, reply address and text."""
    entries: list[str] = []
    for item in sorted(messages, key=lambda item: item.sent):
        stamp = sent_line(datetime.fromtimestamp(item.sent, timezone.utc)).replace("\n", "\n   ")
        sender = " ".join(item.sender.splitlines())
        body = "\n".join("   " + line for line in quote_sender_lines(item.text).splitlines())
        native_id = " ".join(item.native_id.splitlines())
        entries.append(f"{len(entries) + 1}. {sender}{stamp}\n   Sender native id: {native_id}\n{body}")
    return "\n\n".join(entries)


def held_notice(count: int, path: Path, header: str) -> str:
    label = "message" if count == 1 else "messages"
    return f'{count} held {label} in {path}, under "{header}".'


def _key_marker(key: str) -> str:
    return f"\n<!-- review key {hashlib.sha256(key.encode()).hexdigest()} -->\n"


def _file_once(target: Path, messages: tuple[ReviewMessage, ...], header: str) -> list[str]:
    """Publish each keyed entry once and reuse its notice after an interrupted release."""
    try:
        existing = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    new: dict[str, ReviewMessage] = {}
    released: dict[str, int] = {}
    seen: set[str] = set()
    for message in messages:
        if message.key in seen:
            continue
        seen.add(message.key)
        digest = hashlib.sha256(message.key.encode()).hexdigest()
        marker = _key_marker(message.key)
        location = existing.find(marker)
        if location == -1:
            new[digest] = message
        else:
            saved_header = existing[:location].rsplit("\n" + RELEASED_AT, 1)[-1].splitlines()[0]
            saved_header = saved_header.removeprefix(RELEASED_AT)
            section = RELEASED_AT + saved_header
            released[section] = released.get(section, 0) + 1
    if new:
        section_id = next(iter(new))[:12]
        section = f"{header} ({section_id})"
        entries = numbered_entries(tuple(new.values()))
        markers = "".join(f"\n<!-- review key {digest} -->\n" for digest in new)
        contents = existing + ("\n" if existing else "") + f"{section}\n{markers}\n{entries}\n"
        write_text_atomic(target, contents, new_file_mode=0o600)
        released[section] = len(new)
    return [held_notice(count, target, section) for section, count in released.items()]


def _release_header(at: float) -> str:
    released = datetime.fromtimestamp(at, timezone.utc)
    return RELEASED_AT + (_zone_time(released, "%H:%M:%S", unreadable="message release: time in UTC")
                          or f"{released:%H:%M:%S} UTC")


def file_release(key: BatchRecipientKey, batch: ReservedMessageBatch, at: float) -> str:
    """File the batch once and include urgent text in the delivery."""
    urgent = tuple(item for item in batch.messages if batch.urgent_id and item.message_id == batch.urgent_id)
    held = tuple(item for item in batch.messages if not batch.urgent_id or item.message_id != batch.urgent_id)
    notice = numbered_entries(urgent)
    if held:
        target = held_file(key)
        header = f"{_release_header(at)} ({batch.id[:12]})"
        marker = _key_marker(batch.receipt)
        try:
            existing = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = ""
        location = existing.find(marker)
        if location == -1:
            section = f"{header}{marker}\n{numbered_entries(held)}\n"
            write_text_atomic(target, existing + ("\n" if existing else "") + section, new_file_mode=0o600)
        else:
            header = existing[:location].splitlines()[-1]
        filed = held_notice(len(held), target, header)
        notice = f"{notice}\n\n{filed}" if notice else filed
    return notice


def _release_time(state: RecipientBatchState) -> ProducerReleaseTime | NoReservedMessageBatch:
    if not state.messages:
        return NoReservedMessageBatch.EMPTY
    first = min(item.sent for item in state.messages)
    if state.wait is BatchWait.WHILE_TYPING:
        # Only nate's input moves the time: with no input on record the group is due at once.
        return ProducerReleaseTime(first if isinstance(state.typed_at, NoTypedPrompt)
                                   else state.typed_at + producer_batch_minutes() * 60)
    latest = first if isinstance(state.typed_at, NoTypedPrompt) else max(first, state.typed_at)
    return ProducerReleaseTime(latest + producer_batch_minutes() * 60)


def _ready(state: RecipientBatchState, at: float) -> bool:
    if state.ready:
        return bool(state.messages)
    release = _release_time(state)
    return isinstance(release, ProducerReleaseTime) and release.epoch <= at


def _release_command(key: BatchRecipientKey) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve().with_name("send.py")), "release-producer-batch", key.value]


def _timer_command(command: list[str]) -> list[str]:
    if sys.platform == "darwin":
        return ["ssh", "-o", "BatchMode=yes", "natedev", shlex.join(command)]
    return command


def _run_timer(command: list[str], *, report_failure: bool = True) -> bool:
    try:
        outcome = subprocess.run(_timer_command(command), stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=2, check=False)
        if outcome.returncode == 0:
            return True
        if report_failure:
            print(f"producer batch timer: {outcome.stderr.strip()}", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as error:
        if report_failure:
            print(f"producer batch timer: {error}", file=sys.stderr)
    return False


def _timer_active(unit: str) -> bool:
    return _run_timer(["systemctl", "--user", "is-active", "--quiet", f"{unit}.timer"], report_failure=False)


def _stop_timer(unit: str) -> None:
    if _timer_active(unit):
        _ = _run_timer(["systemctl", "--user", "stop", f"{unit}.timer"])


def _timer_prefix(key: BatchRecipientKey) -> str:
    digest = hashlib.sha256(key.value.encode()).hexdigest()[:24]
    return f"producer-batch-{digest}-"


def _schedule(key: BatchRecipientKey, state: RecipientBatchState, release: ProducerReleaseTime, *,
              replace_active: bool = False) -> RecipientBatchState:
    timer = state.timer
    if (not replace_active and isinstance(timer, ScheduledProducerTimer)
            and (timer.release == release or timer.release.epoch <= time()
                 or (state.ready or isinstance(state.releasing, ReservedMessageBatch)) and timer.release.epoch <= release.epoch)
            and _timer_active(timer.unit)):
        return state
    unit = _timer_prefix(key) + uuid4().hex
    if sys.platform == "darwin":
        invocation = ["env", *(f"{name}={os.environ[name]}" for name in ("XDG_STATE_HOME", "CONF_DIR") if name in os.environ),
                      *_release_command(key), unit]
        command = ["ssh", "-o", "BatchMode=yes", "mac", shlex.join(invocation)]
        environment: list[str] = []
    else:
        command = [*_release_command(key), unit]
        environment = [f"--setenv={name}={os.environ[name]}" for name in ("XDG_STATE_HOME", "CONF_DIR") if name in os.environ]
    delay = max(0.001, release.epoch - time())
    if not _run_timer(["systemd-run", "--user", "--collect", f"--unit={unit}",
                       f"--on-active={delay:.6f}s", "--on-unit-inactive=30s",
                       "--timer-property=AccuracySec=1ms", *environment, *command]):
        return state
    scheduled = replace(state, timer=ScheduledProducerTimer(unit, release))
    try:
        _write_state(key.state_path, scheduled)
    except OSError as error:
        print(f"producer batch timer: {error}", file=sys.stderr)
        return state
    if isinstance(timer, ScheduledProducerTimer):
        _stop_timer(timer.unit)
    return scheduled


def _pause_transfer_needs_recovery(key: BatchRecipientKey, state: RecipientBatchState) -> bool:
    from scripts.production import staff

    return bool(state.paused) and not PauseFiles(staff.StaffId(key.value), state.paused[0].resume_key).path.exists()


def _schedule_pending(key: BatchRecipientKey, state: RecipientBatchState, at: float) -> RecipientBatchState:
    if state.release_legacy:
        return state
    if isinstance(state.releasing, ReservedMessageBatch):
        return _schedule(key, state, ProducerReleaseTime(at + 30))
    if state.ready or _pause_transfer_needs_recovery(key, state):
        return _schedule(key, state, ProducerReleaseTime(at))
    release = _release_time(state)
    if isinstance(release, ProducerReleaseTime):
        replace_elapsed = isinstance(state.timer, ScheduledProducerTimer) and state.timer.release.epoch < release.epoch
        return _schedule(key, state, release, replace_active=replace_elapsed)
    if isinstance(state.timer, ScheduledProducerTimer):
        _stop_timer(state.timer.unit)
        state = replace(state, timer=NoScheduledProducerTimer.UNSCHEDULED)
        _write_state(key.state_path, state)
    return state


def _start_release(command: list[str]) -> None:
    try:
        _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as error:
        print(f"producer batch release: {error}", file=sys.stderr)


def start_legacy_review_release(session: str) -> None:
    send = Path(__file__).resolve().with_name("send.py")
    _start_release([sys.executable, str(send), "release-legacy-review", session])


def record_user_prompt(key: BatchRecipientKey, at: float) -> None:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        ready = _ready(state, at)
        typed = at if isinstance(state.typed_at, NoTypedPrompt) else max(at, state.typed_at)
        state = replace(state, typed_at=typed, ready=ready)
        _write_state(path, state)
        if ready or isinstance(state.releasing, ReservedMessageBatch) or _pause_transfer_needs_recovery(key, state):
            _start_release(_release_command(key))
        else:
            _ = _schedule_pending(key, state, at)


def deliver_at_session_start(key: BatchRecipientKey) -> None:
    path = key.state_path
    if not path.exists():
        return
    with _locked(path):
        state = _read_state(path)
        at = time()
        _ = _schedule_pending(key, state, at)
        if (_ready(state, at) or isinstance(state.releasing, ReservedMessageBatch)
                or _pause_transfer_needs_recovery(key, state)):
            _start_release(_release_command(key))


def producer_timer_fired(key: BatchRecipientKey, unit: str) -> None:
    """Keep the retry timer active until the batch has a receipt."""
    prefix = _timer_prefix(key)
    if re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", unit) is None:
        return
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        timer = state.timer
        if isinstance(timer, ScheduledProducerTimer) and timer.unit != unit and _timer_active(timer.unit):
            _stop_timer(unit)
            return
        release = _release_time(state)
        at = time()
        recovering_pause = _pause_transfer_needs_recovery(key, state)
        if not recovering_pause and not state.messages and isinstance(state.releasing, NoReservedMessageBatch):
            _stop_timer(unit)
        elif not recovering_pause and isinstance(release, ProducerReleaseTime) and release.epoch > at and not state.ready:
            _ = _schedule(key, state, release, replace_active=True)
        elif not isinstance(timer, ScheduledProducerTimer) or timer.unit != unit:
            _write_state(path, replace(state, timer=ScheduledProducerTimer(unit, ProducerReleaseTime(at))))


def producer_key_is_saved(key: BatchRecipientKey, message_key: str) -> bool:
    path = key.state_path
    if not path.exists():
        return False
    with _locked(path):
        return any(item.key == message_key for item in _read_state(path).saved)


def typing_recent(key: BatchRecipientKey, at: float) -> bool:
    """Tell whether nate typed in the recipient's tab within producer_batch_minutes."""
    path = key.state_path
    if not path.exists():
        return False
    with _locked(path):
        typed = _read_state(path).typed_at
    return not isinstance(typed, NoTypedPrompt) and typed + producer_batch_minutes() * 60 > at


def has_producer_batch(key: BatchRecipientKey) -> bool:
    path = key.state_path
    if not path.exists():
        return False
    with _locked(path):
        return bool(_read_state(path).saved)


def producer_message_is_saved(key: BatchRecipientKey, message: ReviewMessage) -> bool:
    with _locked(key.state_path):
        return any(item.message_id == message.message_id for item in _read_state(key.state_path).saved)


def keep_producer_message(key: BatchRecipientKey, message: ReviewMessage, *,
                          urgent: bool, replace_reserved_key: bool = False,
                          wait: BatchWait = BatchWait.GROUP) -> AlreadyKeptForReview | ProducerReleaseTime:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if message.key:
            if urgent and replace_reserved_key:
                saved = tuple(item for transfer in state.paused for item in transfer.messages)
            else:
                saved = state.committed if urgent else state.saved
            if any(item.key == message.key for item in saved):
                return AlreadyKeptForReview()
        pending = tuple(item for item in state.messages if not message.key or item.key != message.key)
        updated = replace(state, messages=(*pending, message), ready=state.ready or urgent, wait=wait)
        release = _release_time(updated)
        assert isinstance(release, ProducerReleaseTime)
        if urgent:
            retry = ProducerReleaseTime(message.sent + 30)
        elif isinstance(state.releasing, ReservedMessageBatch):
            retry = ProducerReleaseTime(message.sent + 30)
        elif updated.ready:
            retry = ProducerReleaseTime(message.sent)
        else:
            retry = release
        scheduled = _schedule(key, state, retry)
        _write_state(path, replace(updated, timer=scheduled.timer))
        return release


def reserved_batch(key: BatchRecipientKey) -> ReservedMessageBatch | NoReservedMessageBatch:
    with _locked(key.state_path):
        return _read_state(key.state_path).releasing


def reserve_producer_batch(key: BatchRecipientKey, at: float, *,
                           urgent_id: str = "") -> ReservedMessageBatch | NoReservedMessageBatch:
    """Reserve a batch while the caller holds the pause lock."""
    path = key.state_path
    if not path.exists():
        return NoReservedMessageBatch.EMPTY
    with _locked(path):
        state = _read_state(path)
        if isinstance(state.releasing, ReservedMessageBatch):
            _ = _schedule_pending(key, state, at)
            return state.releasing
        if not _ready(state, at):
            _ = _schedule_pending(key, state, at)
            return NoReservedMessageBatch.EMPTY
        urgent_id = urgent_id or next((item.message_id for item in reversed(state.messages)
                                       if item.text.startswith(URGENT_PREFIX)), "")
        if not state.release_legacy:
            state = _schedule(key, state, ProducerReleaseTime(at + 30))
        batch = ReservedMessageBatch(uuid4().hex, state.messages, urgent_id)
        _write_state(path, replace(state, messages=(), releasing=batch, ready=False))
        return batch


def has_pending_urgent(key: BatchRecipientKey) -> bool:
    with _locked(key.state_path):
        state = _read_state(key.state_path)
        return state.ready and any(item.text.startswith(URGENT_PREFIX) for item in state.messages)


def merge_pending_urgent(key: BatchRecipientKey, batch: ReservedMessageBatch) -> ReservedMessageBatch:
    """Extend a reservation that has no transport receipt."""
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        urgent_id = next((item.message_id for item in reversed(state.messages) if item.text.startswith(URGENT_PREFIX)), "")
        if not urgent_id or state.releasing != batch:
            return batch
        replaced_keys = {item.key for item in state.messages if item.key}
        remaining = tuple(item for item in batch.messages if item.key not in replaced_keys)
        replacement = ReservedMessageBatch(uuid4().hex, (*remaining, *state.messages), urgent_id)
        _write_state(path, replace(state, messages=(), releasing=replacement, ready=False))
        return replacement


class BatchSettlement(Enum):
    ACCEPTED = "the batch has an acceptance receipt"
    RETRY = "the batch remains reserved"
    UNCERTAIN = "the batch may have reached the recipient"


def uncertain_batch_log(path: Path) -> Path:
    """Name the audit file of batches that may have reached the recipient."""
    return path.with_name(path.stem + ".uncertain.jsonl")


def _record_uncertain_batch(path: Path, batch: ReservedMessageBatch, at: float) -> None:
    with uncertain_batch_log(path).open("a", encoding="utf-8") as log:
        _ = log.write(json.dumps({"at": at, **asdict(batch)}) + "\n")


def settle_producer_batch(key: BatchRecipientKey, batch: ReservedMessageBatch, at: float,
                          settlement: BatchSettlement) -> None:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if any(transfer.receipt == batch.receipt for transfer in state.paused):
            _ = _schedule_pending(key, state, at)
            return
        if state.releasing != batch:
            raise ValueError("the producer batch reservation changed")
        if settlement is BatchSettlement.UNCERTAIN:
            _record_uncertain_batch(path, batch, at)
            state = replace(state, releasing=NoReservedMessageBatch.EMPTY)
            _write_state(path, state)
        elif settlement is BatchSettlement.ACCEPTED:
            state = replace(state, releasing=NoReservedMessageBatch.EMPTY)
            _write_state(path, state)
        _ = _schedule_pending(key, state, at)


def transfer_batch_to_pause(key: BatchRecipientKey, batch: ReservedMessageBatch, hold: DirectorPauseHold, at: float) -> None:
    """Save the transfer before the pause file can expose the messages."""
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if not any(transfer.receipt == batch.receipt for transfer in state.paused):
            resume_key = hold.followup_key if hold.sealed_path.exists() else hold.continuation_key
            transfer = SavedBatchPauseTransfer(batch.receipt, resume_key, batch.messages, batch.urgent_id)
            _write_state(path, replace(state, paused=(*state.paused, transfer),
                                       releasing=NoReservedMessageBatch.EMPTY))
        hold.keep_review(batch.messages, at)


def complete_pause_transfers(files: PauseFiles, resume_key: str, at: float) -> None:
    """Complete saved transfers before the continuation reads the pause file."""
    key = BatchRecipientKey(str(files.identity))
    path = key.state_path
    if not path.exists():
        return
    hold = DirectorPauseHold(files.identity, files.continuation_key, SealedContinuation())
    with _locked(path):
        for transfer in _read_state(path).paused:
            if transfer.resume_key == resume_key:
                hold.keep_review(transfer.messages, at)


def recover_batch_pause_transfer(key: BatchRecipientKey, hold: DirectorPauseHold | NoDirectorPause, at: float) -> None:
    """Recover a transfer under the caller's pause lock."""
    path = key.state_path
    if not path.exists():
        return
    with _locked(path):
        state = _read_state(path)
        if not _pause_transfer_needs_recovery(key, state):
            return
        if isinstance(hold, DirectorPauseHold):
            resume_key = hold.followup_key if hold.sealed_path.exists() else hold.continuation_key
            valid_keys = (hold.continuation_key, hold.followup_key)
            transfers = tuple(item if item.resume_key in valid_keys else replace(item, resume_key=resume_key)
                              for item in state.paused)
            if transfers != state.paused:
                _write_state(path, replace(state, paused=transfers))
            for transfer in transfers:
                hold.keep_review(transfer.messages, at)
        elif isinstance(state.releasing, NoReservedMessageBatch):
            transfer, *remaining = state.paused
            batch = ReservedMessageBatch(transfer.receipt.removeprefix("producer-batch:"),
                                         transfer.messages, transfer.urgent_id)
            _write_state(path, replace(state, releasing=batch, paused=tuple(remaining)))


def producer_batch_waits_for_resume(key: BatchRecipientKey, batch: ReservedMessageBatch) -> bool:
    with _locked(key.state_path):
        return any(transfer.receipt == batch.receipt for transfer in _read_state(key.state_path).paused)


def record_resumed_producer_batches(key: BatchRecipientKey, at: float, directory: Path) -> None:
    path = key.state_path
    if not path.exists():
        return
    with _locked(path):
        state = _read_state(path)
        pending: list[SavedBatchPauseTransfer] = []
        releasing = state.releasing
        for transfer in state.paused:
            if isinstance(releasing, ReservedMessageBatch) and releasing.receipt == transfer.receipt:
                releasing = NoReservedMessageBatch.EMPTY
            if continuation_accepted(transfer.resume_key, directory):
                record_released_acceptances(transfer.messages, f"staff:{key.value}", at, directory=directory)
            else:
                pending.append(transfer)
        if releasing != state.releasing or len(pending) != len(state.paused):
            state = replace(state, releasing=releasing, paused=tuple(pending))
            _write_state(path, state)
            _ = _schedule_pending(key, state, at)
