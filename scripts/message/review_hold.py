"""Store messages for producer batches and paused sessions."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from threading import get_ident
from time import time
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast, override
from uuid import uuid4

from scripts.lib import conf, file_lock, operation_deadline
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone

if TYPE_CHECKING:
    from scripts.production.staff import Kind, StaffId, StaffRow


BATCH_READ_ERRORS = (OSError, ValueError, OverflowError, TypeError, KeyError, AttributeError, RecursionError)


class ReviewFileError(ValueError):
    """A saved review file could not be read or formatted."""

    def __init__(self, path: Path, error: Exception) -> None:
        super().__init__(f"saved review messages: {path}: {' '.join(str(error).splitlines())}")
        self.path: Path = path


_reported_review_files: ContextVar[set[Path] | None] = ContextVar("reported_review_files", default=None)


@contextmanager
def report_review_errors_once() -> Generator[None]:
    token = _reported_review_files.set(set())
    try:
        yield
    finally:
        _reported_review_files.reset(token)


def report_review_error(error: ReviewFileError) -> None:
    reported = _reported_review_files.get()
    if reported is not None:
        if error.path in reported:
            return
        reported.add(error.path)
    print(error, file=sys.stderr)


@contextmanager
def read_and_format_review(path: Path) -> Generator[None]:
    try:
        yield
    except BATCH_READ_ERRORS as error:
        raise ReviewFileError(path, error) from error


URGENT_PREFIX = "URGENT:"
DIRECTOR_BATCH_PREFIX = "director:"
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


@dataclass(frozen=True, kw_only=True)
class DirectorReviewMessage(ReviewMessage):
    sender_staff_id: StaffId


def message_state_directory() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "message"


@contextmanager
def lock_message_state(directory: Path) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    if _try_director_release_locks.get():
        with _file_lock(directory / ".lock", fcntl.LOCK_EX):
            yield
        return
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

    @classmethod
    def director(cls, session: str) -> BatchRecipientKey:
        return cls(DIRECTOR_BATCH_PREFIX + session)


@dataclass(frozen=True)
class LegacyReviewHoldKey(BatchRecipientKey):
    @property
    @override
    def state_path(self) -> Path:
        return _legacy_hold_directory() / (self.value + ".json")


def review_file_keys(identity: str) -> tuple[BatchRecipientKey, LegacyReviewHoldKey]:
    return BatchRecipientKey(identity), LegacyReviewHoldKey(identity)


def direct_review_keys(session: str, member: StaffRow | None) -> tuple[BatchRecipientKey, ...]:
    if member is None:
        return review_file_keys(session)
    if isinstance(batch_wait(member.kind), NoBatchWait):
        return review_file_keys(member.id)
    return ()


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
    DIRECTOR = "director"


@dataclass(frozen=True)
class DirectorBatchGeneration:
    pid: int
    started: str


class NoDirectorBatchGeneration(Enum):
    UNPROVED = "the original process generation is unavailable"


class NoDirectorBatchOwner(Enum):
    UNSAVED = "the group has no saved staff ID"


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
    wait: BatchWait = BatchWait.GROUP
    generation: DirectorBatchGeneration | NoDirectorBatchGeneration = NoDirectorBatchGeneration.UNPROVED
    director_owner: StaffId | NoDirectorBatchOwner = NoDirectorBatchOwner.UNSAVED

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


class DirectorTimerUnavailable(RuntimeError):
    """The message needs direct delivery."""


class DirectorReleaseLockBusy(TimeoutError):
    """A lock prevented the director group release."""


def producer_batch_minutes() -> float:
    return conf.read("send").number("producer_batch_minutes")


def director_batch_bytes() -> int:
    return conf.read("send").whole("director_batch_bytes")


def _review_root() -> Path:
    return Path.home() / ".local/state/adhoc_review"


def _legacy_hold_directory() -> Path:
    return _review_root() / ".holds"


def _batch_directory() -> Path:
    return _review_root() / ".batches"


def held_file(key: BatchRecipientKey) -> Path:
    return _legacy_hold_directory() / (key.value + ".held.md")


_try_director_release_locks: ContextVar[bool] = ContextVar("try_director_release_locks", default=False)


@contextmanager
def try_director_release_locks() -> Generator[None]:
    token = _try_director_release_locks.set(True)
    try:
        yield
    finally:
        _try_director_release_locks.reset(token)


@contextmanager
def _file_lock(path: Path, mode: int) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if mode == fcntl.LOCK_EX and _try_director_release_locks.get():
        operation_deadline.check()
        with file_lock.exclusive(path, wait=False) as acquired:
            if acquired is file_lock.LockResult.BUSY:
                raise DirectorReleaseLockBusy(f"the lock {path.name} is busy")
            yield
        return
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
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    record = cast(object, json.loads(text))
    if not isinstance(record, dict):
        raise ValueError("review hold must be a JSON object")
    return cast(dict[str, object], record)


def _read_state(path: Path) -> RecipientBatchState:
    return _decode_state(path, _read_batch_record(path))


def _decode_state(path: Path, value: dict[str, object]) -> RecipientBatchState:
    from scripts.production.staff import StaffId

    owner = value.get("director_owner")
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
    messages = read_review_messages(value.get("messages", []))
    releasing: ReservedMessageBatch | NoReservedMessageBatch = NoReservedMessageBatch.EMPTY
    release = cast(dict[str, object], value.get("releasing") or {})
    if release:
        releasing = ReservedMessageBatch(str(release["id"]),
                                  read_review_messages(release["messages"]),
                                  str(release.get("urgent_id", "")))
    legacy = read_review_messages(value.get("reserved", []))
    timer: ScheduledProducerTimer | NoScheduledProducerTimer = NoScheduledProducerTimer.UNSCHEDULED
    timer_record = cast(dict[str, object], value.get("timer") or {})
    if timer_record:
        timer = ScheduledProducerTimer(str(timer_record["unit"]), ProducerReleaseTime(cast(float, timer_record["epoch"])))
    paused = tuple(SavedBatchPauseTransfer(str(item["receipt"]), str(item["resume_key"]),
                       read_review_messages(item["messages"]),
                       str(item.get("urgent_id", "")))
                   for item in cast(list[dict[str, object]], value.get("paused", [])))
    saved = (*legacy, *messages)
    if _is_legacy_review(value):
        if isinstance(typed_at, float):
            _ = datetime.fromtimestamp(typed_at, timezone.utc)
        saved = tuple(item if item.message_id else replace(item, message_id=hashlib.sha256(
            f"{path.parent.name}/{path.name}:{index}:{json.dumps(asdict(item), sort_keys=True)}".encode()).hexdigest())
            for index, item in enumerate(saved))
    generation = cast(dict[str, object], value.get("generation") or {})
    pid, started = generation.get("pid"), generation.get("started")
    return RecipientBatchState(typed_at, saved, releasing,
                              value.get("ready") is True or value.get("release_pending") is True, timer, paused,
                              next((wait for wait in BatchWait if wait.value == value.get("wait")), BatchWait.GROUP),
                              DirectorBatchGeneration(pid, started)
                              if isinstance(pid, int) and isinstance(started, str)
                              else NoDirectorBatchGeneration.UNPROVED,
                              StaffId(owner) if isinstance(owner, str) and owner else NoDirectorBatchOwner.UNSAVED)


def read_review_messages(value: object) -> tuple[ReviewMessage, ...]:
    from scripts.production.staff import StaffId

    messages: list[ReviewMessage] = []
    for item in cast(list[dict[str, str | float | bool]], value):
        key = str(item.get("key", ""))
        sent = float(item["sent"])
        _ = datetime.fromtimestamp(sent, timezone.utc)
        fields = (str(item["sender"]), sent, str(item["text"]),
                  str(item.get("native_id", "unavailable")), key, str(item.get("key_recipient", "")),
                  item.get("once_per_key", key.startswith("agents-resume:")) is True,
                  str(item.get("message_id", "")))
        sender = item.get("sender_staff_id")
        messages.append(DirectorReviewMessage(*fields, sender_staff_id=StaffId(sender))
                        if isinstance(sender, str) and sender else ReviewMessage(*fields))
    return tuple(messages)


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
              "wait": state.wait.value}
    if isinstance(state.generation, DirectorBatchGeneration):
        record["generation"] = asdict(state.generation)
    if not isinstance(state.director_owner, NoDirectorBatchOwner):
        record["director_owner"] = state.director_owner
    write_text_atomic(path, json.dumps(record), new_file_mode=0o600)


def _is_legacy_review(record: dict[str, object]) -> bool:
    return "typed_at" not in record and "messages" in record


def _migration_batch_state(path: Path) -> RecipientBatchState:
    state = _read_state(path)
    for message in state.saved:
        _ = message.sender.encode(), message.native_id.encode(), message.text.encode()
    return state


def validate_batch_file(path: Path) -> None:
    _ = _migration_batch_state(path)


def merge_legacy_hold(source: Path, target: Path, *, dry_run: bool) -> None:
    """Combine pending review messages under the migration command's locks."""
    incoming = _migration_batch_state(source)
    current = _migration_batch_state(target)
    if dry_run:
        return

    releasing = current.releasing
    if isinstance(releasing, NoReservedMessageBatch):
        releasing = incoming.releasing
    paused_receipts = {transfer.receipt for transfer in current.paused}
    paused = (*current.paused, *(transfer for transfer in incoming.paused if transfer.receipt not in paused_receipts))
    staged = replace(current, releasing=releasing, paused=paused)
    saved = Counter(json.dumps(asdict(message), sort_keys=True) for message in staged.saved)
    messages = list(staged.messages)
    for message in incoming.saved:
        identity = json.dumps(asdict(message), sort_keys=True)
        if saved[identity]:
            saved[identity] -= 1
        else:
            messages.append(message)
    prompts = tuple(value for value in (current.typed_at, incoming.typed_at) if isinstance(value, float))
    typed_at = max(prompts, default=NoTypedPrompt.UNRECORDED)
    _write_state(target, replace(staged, typed_at=typed_at, messages=tuple(messages),
                                 ready=current.ready or incoming.ready))


def kept_once(key: str) -> bool:
    """Recover acceptance from a saved batch or pause file."""
    for path in (*_batch_directory().glob("*.json"), *_legacy_hold_directory().glob("*.json")):
        if path.name.startswith(DIRECTOR_BATCH_PREFIX):
            continue
        try:
            with read_and_format_review(path):
                state = _read_state(path)
        except ReviewFileError as error:
            report_review_error(error)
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
def pause_lock(identity: StaffId, *, timeout: float = math.inf) -> Generator[None]:
    """Serialize deliveries and let a nested send reuse its thread's lock."""
    path = _pause_lock_path(identity)
    owner = (os.getpid(), get_ident(), path)
    active = _pause_locks.get()
    if owner in active:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ExitStack() as locks:
        if timeout == math.inf:
            _ = locks.enter_context(_file_lock(path, fcntl.LOCK_EX))
        elif locks.enter_context(file_lock.exclusive_within(path, timeout)) is file_lock.LockResult.BUSY:
            error = "deadline passed while waiting for the conversation lock"
            if _try_director_release_locks.get():
                raise DirectorReleaseLockBusy(error)
            raise TimeoutError(error)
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

    @classmethod
    def for_key(cls, key: str) -> PauseFiles | None:
        from scripts.production.staff import StaffId

        continuation = key.removeprefix("pause-followup:")
        suffix = continuation.removeprefix("agents-resume:")
        identity, _, stamp = suffix.partition(":")
        if suffix != continuation and identity and stamp:
            return cls(StaffId(identity), continuation)
        return None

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

    @property
    def followup_path(self) -> Path:
        return self.sealed_path.with_suffix("").with_suffix(".next.md")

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
        path = self.followup_path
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


def numbered_entries(messages: tuple[ReviewMessage, ...], *, fallback_utc: bool = False) -> str:
    """Number the messages in sent order with sender, Sent line, reply address and text."""
    entries: list[str] = []
    for item in sorted(messages, key=lambda item: item.sent):
        at = datetime.fromtimestamp(item.sent, timezone.utc)
        stamp = sent_line(at)
        if not stamp and fallback_utc:
            stamp = f"\nSent: {at:%H:%M} UTC"
        stamp = stamp.replace("\n", "\n   ")
        sender = " ".join(item.sender.splitlines())
        body = "\n".join("   " + line for line in quote_sender_lines(item.text).splitlines())
        native_id = " ".join(item.native_id.splitlines())
        entries.append(f"{len(entries) + 1}. {sender}{stamp}\n   Sender native id: {native_id}\n{body}")
    return "\n\n".join(entries)


def director_batch_text(messages: tuple[ReviewMessage, ...]) -> str:
    return "Grouped messages\n\n" + numbered_entries(messages, fallback_utc=True)


def director_batch_fits(key: BatchRecipientKey, message: ReviewMessage) -> bool:
    with _locked(key.state_path):
        state = _read_state(key.state_path)
    return len(director_batch_text((*state.messages, message)).encode("utf-8")) <= director_batch_bytes()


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
    if state.wait is BatchWait.DIRECTOR:
        return ProducerReleaseTime(first + conf.read("send").number("session_batch_minutes") * 60)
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
                                 text=True, timeout=operation_deadline.remaining(2), check=False)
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


def _stop_timer(unit: str) -> bool:
    return not _timer_active(unit) or _run_timer(["systemctl", "--user", "stop", f"{unit}.timer"])


def _timer_prefix(key: BatchRecipientKey) -> str:
    digest = hashlib.sha256(key.value.encode()).hexdigest()[:24]
    return f"producer-batch-{digest}-"


def batch_retry_seconds() -> int:
    return conf.read("send").whole("director_batch_retry_seconds")


def _schedule(key: BatchRecipientKey, state: RecipientBatchState, release: ProducerReleaseTime, *,
              replace_active: bool = False, require_timer: bool = False) -> RecipientBatchState:
    timer = state.timer
    if (not replace_active and isinstance(timer, ScheduledProducerTimer)
            and timer.unit.startswith(_timer_prefix(key))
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
                       f"--on-active={delay:.6f}s", f"--on-unit-inactive={batch_retry_seconds()}s",
                       "--timer-property=AccuracySec=1ms", *environment, *command]):
        if require_timer:
            raise DirectorTimerUnavailable()
        return state
    scheduled = replace(state, timer=ScheduledProducerTimer(unit, release))
    try:
        _write_state(key.state_path, scheduled)
    except OSError as error:
        print(f"producer batch timer: {error}", file=sys.stderr)
        if require_timer:
            raise DirectorTimerUnavailable() from error
        return state
    if isinstance(timer, ScheduledProducerTimer):
        _ = _stop_timer(timer.unit)
    return scheduled


def _director_pause_transfer_is_saved(transfer: SavedBatchPauseTransfer) -> bool:
    files = PauseFiles.for_key(transfer.resume_key)
    if files is None:
        raise ValueError("the director group has an invalid continuation key")
    sealed = files.followup_path if transfer.resume_key == files.followup_key else files.sealed_path
    markers = tuple(_key_marker(PauseHeldMessage.incoming(item).receipt) for item in transfer.messages)
    for path in (files.path, sealed):
        try:
            contents = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        if all(marker in contents for marker in markers):
            return True
    return False


def _pause_transfer_needs_recovery(key: BatchRecipientKey, state: RecipientBatchState) -> bool:
    from scripts.production import staff

    if key.value.startswith(DIRECTOR_BATCH_PREFIX):
        return any(not _director_pause_transfer_is_saved(transfer) for transfer in state.paused)
    return bool(state.paused) and not PauseFiles(staff.StaffId(key.value), state.paused[0].resume_key).path.exists()


def _stop_completed_timer(key: BatchRecipientKey, state: RecipientBatchState, *,
                          unit: str | None = None) -> RecipientBatchState | None:
    if state.messages or isinstance(state.releasing, ReservedMessageBatch) or _pause_transfer_needs_recovery(key, state):
        return None
    timer = state.timer
    if unit is None and isinstance(timer, ScheduledProducerTimer):
        unit = timer.unit
    if unit is not None and _stop_timer(unit) and isinstance(timer, ScheduledProducerTimer) and timer.unit == unit:
        state = replace(state, timer=NoScheduledProducerTimer.UNSCHEDULED)
        _write_state(key.state_path, state)
    return state


def _schedule_pending(key: BatchRecipientKey, state: RecipientBatchState, at: float, *,
                      schedule: bool = True) -> RecipientBatchState:
    completed = _stop_completed_timer(key, state)
    if completed is not None:
        return completed
    if not schedule:
        return state
    if isinstance(state.releasing, ReservedMessageBatch):
        return _schedule(key, state, ProducerReleaseTime(at + batch_retry_seconds()))
    if state.ready or _pause_transfer_needs_recovery(key, state):
        return _schedule(key, state, ProducerReleaseTime(at))
    release = _release_time(state)
    if isinstance(release, ProducerReleaseTime):
        replace_elapsed = isinstance(state.timer, ScheduledProducerTimer) and state.timer.release.epoch < release.epoch
        return _schedule(key, state, release, replace_active=replace_elapsed)
    return state


def _start_release(command: list[str]) -> None:
    try:
        _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as error:
        print(f"producer batch release: {error}", file=sys.stderr)


def start_director_batch_release(session: str) -> None:
    send = Path(__file__).resolve().with_name("send.py")
    _start_release([sys.executable, str(send), "release-director-batch", session])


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
    due = has_saved_review(LegacyReviewHoldKey(key.value))
    try:
        with read_and_format_review(path):
            if path.exists():
                with _locked(path):
                    state = _read_state(path)
                    at = time()
                    _ = _schedule_pending(key, state, at)
                    due |= (_ready(state, at) or isinstance(state.releasing, ReservedMessageBatch)
                            or _pause_transfer_needs_recovery(key, state))
    except ReviewFileError as error:
        report_review_error(error)
    if due:
        _start_release(_release_command(key))


def producer_timer_fired(key: BatchRecipientKey, unit: str) -> bool:
    """Check whether this timer still has a batch to release."""
    prefix = _timer_prefix(key)
    if re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", unit) is None:
        return False
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        timer = state.timer
        if isinstance(timer, ScheduledProducerTimer) and timer.unit != unit and _timer_active(timer.unit):
            _ = _stop_timer(unit)
            return False
        if _stop_completed_timer(key, state, unit=unit) is not None:
            return False
        at = time()
        director = key.value.startswith(DIRECTOR_BATCH_PREFIX)
        if ((not director or isinstance(state.releasing, NoReservedMessageBatch))
                and not _pause_transfer_needs_recovery(key, state)):
            release = _release_time(state)
            if isinstance(release, ProducerReleaseTime) and release.epoch > at and not state.ready:
                _ = _schedule(key, state, release, replace_active=True)
                return not director
        if not isinstance(timer, ScheduledProducerTimer) or timer.unit != unit:
            _write_state(path, replace(state, timer=ScheduledProducerTimer(unit, ProducerReleaseTime(at))))
        return True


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


def has_saved_review(key: BatchRecipientKey) -> bool:
    try:
        with read_and_format_review(key.state_path):
            return has_producer_batch(key)
    except ReviewFileError as error:
        report_review_error(error)
        return False


def producer_message_is_saved(key: BatchRecipientKey, message: ReviewMessage) -> bool:
    with _locked(key.state_path):
        return any(item.message_id == message.message_id for item in _read_state(key.state_path).saved)


def keep_producer_message(key: BatchRecipientKey, message: ReviewMessage, *,
                          urgent: bool, replace_reserved_key: bool = False,
                          wait: BatchWait = BatchWait.GROUP,
                          generation: DirectorBatchGeneration | NoDirectorBatchGeneration = NoDirectorBatchGeneration.UNPROVED,
                          director_owner: StaffId | NoDirectorBatchOwner = NoDirectorBatchOwner.UNSAVED,
                          ) -> AlreadyKeptForReview | ProducerReleaseTime:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if (wait is BatchWait.DIRECTOR and state.saved
                and (state.generation != generation or (
                    not isinstance(state.director_owner, NoDirectorBatchOwner) and state.director_owner != director_owner))):
            raise DirectorTimerUnavailable()
        if message.key:
            if urgent and replace_reserved_key:
                saved = tuple(item for transfer in state.paused for item in transfer.messages)
            else:
                saved = state.committed if urgent else state.saved
            if any(item.key == message.key for item in saved):
                return AlreadyKeptForReview()
        pending = tuple(item for item in state.messages if not message.key or item.key != message.key)
        updated = replace(state, messages=(*pending, message), ready=state.ready or urgent, wait=wait,
                          generation=generation, director_owner=director_owner)
        release = _release_time(updated)
        assert isinstance(release, ProducerReleaseTime)
        if urgent or isinstance(state.releasing, ReservedMessageBatch):
            retry = ProducerReleaseTime(message.sent + batch_retry_seconds())
        elif updated.ready:
            retry = ProducerReleaseTime(message.sent)
        else:
            retry = release
        scheduled = _schedule(key, state, retry, require_timer=wait is BatchWait.DIRECTOR)
        _write_state(path, replace(updated, timer=scheduled.timer))
        return release


def reserved_batch(key: BatchRecipientKey) -> ReservedMessageBatch | NoReservedMessageBatch:
    with _locked(key.state_path):
        return _read_state(key.state_path).releasing


def reserved_batch_path(group_id: str) -> Path | None:
    """Find the reservation in a batch or a legacy hold."""
    read_error: Exception | None = None
    for directory in (_batch_directory(), _legacy_hold_directory()):
        try:
            paths = list(directory.iterdir())
        except FileNotFoundError:
            continue
        except OSError as error:
            read_error = error
            continue
        for path in paths:
            if path.suffix != ".json":
                continue
            try:
                release = _read_batch_record(path).get("releasing")
            except (OSError, ValueError, RecursionError, AttributeError) as error:
                read_error = error
                continue
            if isinstance(release, dict) and cast(dict[str, object], release).get("id") == group_id:
                return path
    if read_error is not None:
        raise ValueError("A batch reservation is unreadable.") from read_error
    return None


def find_director_group_archive(name: str) -> Path | None:
    """Find the exact archive when the reservation cannot identify its directory."""
    for folder in _batch_directory().iterdir():
        if not folder.name.startswith(DIRECTOR_BATCH_PREFIX) or folder.suffix != ".undeliverable":
            continue
        path = folder / name
        try:
            _ = path.stat()
        except FileNotFoundError:
            continue
        return path
    return None


def director_batch_generation(key: BatchRecipientKey) -> DirectorBatchGeneration | NoDirectorBatchGeneration:
    with _locked(key.state_path):
        return _read_state(key.state_path).generation


def director_batch_owner(key: BatchRecipientKey) -> StaffId | NoDirectorBatchOwner:
    with _locked(key.state_path):
        return _read_state(key.state_path).director_owner


def saved_director_batch_owners() -> dict[str, StaffId]:
    owners: dict[str, StaffId] = {}
    for path in sorted(_batch_directory().glob(f"{DIRECTOR_BATCH_PREFIX}*.json")):
        try:
            state = _read_state(path)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        if not isinstance(state.director_owner, NoDirectorBatchOwner) and state.saved:
            owners[path.stem.removeprefix(DIRECTOR_BATCH_PREFIX)] = state.director_owner
    return owners


def reserve_producer_batch(key: BatchRecipientKey, at: float, *,
                           urgent_id: str = "", force: bool = False, schedule: bool = True
                           ) -> ReservedMessageBatch | NoReservedMessageBatch:
    """Reserve a batch while the caller holds the pause lock."""
    path = key.state_path
    if not path.exists():
        return NoReservedMessageBatch.EMPTY
    with _locked(path):
        state = _read_state(path)
        if isinstance(state.releasing, ReservedMessageBatch):
            if schedule:
                _ = _schedule_pending(key, state, at)
            return state.releasing
        if not state.messages or not (force or _ready(state, at)):
            _ = _schedule_pending(key, state, at, schedule=schedule)
            return NoReservedMessageBatch.EMPTY
        urgent_id = urgent_id or next((item.message_id for item in reversed(state.messages)
                                       if item.text.startswith(URGENT_PREFIX)), "")
        if schedule:
            state = _schedule(key, state, ProducerReleaseTime(at + batch_retry_seconds()))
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
    UNDELIVERABLE = "the batch is saved without a recipient"


def uncertain_batch_log(path: Path) -> Path:
    """Name the audit file of batches that may have reached the recipient."""
    return path.with_name(path.stem + ".uncertain.jsonl")


def _record_uncertain_batch(path: Path, batch: ReservedMessageBatch, at: float) -> None:
    with uncertain_batch_log(path).open("a", encoding="utf-8") as log:
        _ = log.write(json.dumps({"at": at, **asdict(batch)}) + "\n")


def settle_producer_batch(key: BatchRecipientKey, batch: ReservedMessageBatch, at: float,
                          settlement: BatchSettlement, *, schedule: bool = True) -> None:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if any(transfer.receipt == batch.receipt for transfer in state.paused):
            _ = _schedule_pending(key, state, at, schedule=schedule)
            return
        if state.releasing != batch:
            raise ValueError("the producer batch reservation changed")
        if settlement is BatchSettlement.UNCERTAIN:
            _record_uncertain_batch(path, batch, at)
            state = replace(state, releasing=NoReservedMessageBatch.EMPTY)
            _write_state(path, state)
        elif settlement in (BatchSettlement.ACCEPTED, BatchSettlement.UNDELIVERABLE):
            state = replace(state, releasing=NoReservedMessageBatch.EMPTY)
            _write_state(path, state)
        _ = _schedule_pending(key, state, at, schedule=schedule)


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
    hold = DirectorPauseHold(files.identity, files.continuation_key, SealedContinuation())
    for key in review_file_keys(files.identity):
        path = key.state_path
        try:
            with read_and_format_review(path):
                if path.exists():
                    with _locked(path):
                        for transfer in _read_state(path).paused:
                            if transfer.resume_key == resume_key:
                                hold.keep_review(transfer.messages, at)
        except ReviewFileError as error:
            report_review_error(error)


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


def record_resumed_producer_batches(key: BatchRecipientKey, at: float, directory: Path, *, schedule: bool = True) -> None:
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
            if continuation_accepted(transfer.resume_key, directory) and (
                    not key.value.startswith(DIRECTOR_BATCH_PREFIX) or _director_pause_transfer_is_saved(transfer)):
                record_released_acceptances(transfer.messages, f"staff:{key.value}", at, directory=directory)
            else:
                pending.append(transfer)
        if releasing != state.releasing or len(pending) != len(state.paused):
            state = replace(state, releasing=releasing, paused=tuple(pending))
            _write_state(path, state)
            _ = _schedule_pending(key, state, at, schedule=schedule)
