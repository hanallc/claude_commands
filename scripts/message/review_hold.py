"""Store messages for producer batches and paused sessions."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time as system_time
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterator, MutableMapping
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from itertools import batched, chain
from pathlib import Path
from threading import Lock, get_ident
from time import monotonic, sleep, time
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast, override
from urllib.parse import quote, unquote
from uuid import uuid4

from scripts.lib import conf, file_lock, operation_deadline
from scripts.lib.atomic_file import prepared_replacement, sync_folder, write_bytes_atomic, write_text_atomic
from scripts.lib.python_startup.message_paths import MessagePaths, pause_directory
from scripts.lib.user_zone import user_zone
from scripts.message import repeat_guard
from scripts.message.batch_key import DIRECTOR_BATCH_PREFIX as DIRECTOR_BATCH_PREFIX

if TYPE_CHECKING:
    from scripts.production.staff import Kind, StaffId, StaffRow, StaffSnapshot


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
MIGRATED_BATCH_PREFIX = "migrated-batch:"
RELEASED_AT = "Released at "
PAUSE_NOTICE = "Finish your current turn. Hold at the prompt. Do not start new work. Wait for agents resume."
PAUSE_CONTINUATION = "Continue where you stopped."
RESUME_WORKERS_NOTICE = "Resume your existing workers. Do not open new workers."
PAUSE_FILE_NOTICE = "Read the messages held during the pause in "
PAUSE_FOLLOWUP_NOTICE = "Read the messages that arrived while resume was pending in "


class SessionMessageKind(Enum):
    ORDINARY = "ordinary message"
    USER_ANNOUNCEMENT = "user announcement"
    ARRIVAL_WARNING = "arrival warning"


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
    arrival_warning: bool = field(default=False, kw_only=True)
    release_by: float = field(default=0, kw_only=True, compare=False)
    notice_at: float = field(default=0, kw_only=True, compare=False)


@dataclass(frozen=True, kw_only=True)
class DirectorReviewMessage(ReviewMessage):
    sender_staff_id: StaffId


def message_state_directory() -> Path:
    state = os.environ.get("XDG_STATE_HOME", "")
    return Path(MessagePaths("" if state else str(Path.home()), state).state)


@contextmanager
def lock_message_state(directory: Path, *, timeout: float | None = None) -> Generator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ".lock"
    wait = _director_message_lock_wait.get()
    deadline = _message_deadline.get()
    if deadline is not None:
        remaining = max(0.0, deadline - monotonic())
        wait = remaining if wait is None else min(wait, remaining)
    if timeout is not None:
        wait = timeout if wait is None else min(timeout, wait)
    producer_wait = _producer_release_wait.get()
    due_release = _director_message_lock_wait.get() is not None or producer_wait is not None
    if (wait is not None or due_release) and _pause_locks.get():
        operation_deadline.check()
        # Only a due release waits under a conversation lock. Other callers try one time.
        limits = [limit for limit in (wait, producer_wait) if limit is not None]
        seconds = min(limits) if due_release else 0.0
        if seconds > 0:
            seconds = operation_deadline.remaining(min(seconds, release_state_wait_seconds()))
        with (file_lock.exclusive_within(path, seconds) if seconds > 0
              else file_lock.exclusive(path, wait=False)) as acquired:
            if acquired is file_lock.LockResult.BUSY:
                raise MessageStateBusy(f"the lock {path.name} is busy")
            yield
        return
    if wait is not None:
        with file_lock.exclusive_within(path, operation_deadline.remaining(wait)) as acquired:
            if acquired is file_lock.LockResult.BUSY:
                raise MessageStateBusy(f"the lock {path.name} is busy")
            yield
        return
    with path.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            # A duplicate descriptor can outlive this context.
            fcntl.flock(lock, fcntl.LOCK_UN)


REVIEW_ASK_LOG = "review-asks.jsonl"
REVIEW_ASK_LEAD = "From the user (via Review), Ask question: "


def is_review_ask(text: str) -> bool:
    """Identify a Review Ask message by its first words."""
    return " ".join(text.split()).startswith(REVIEW_ASK_LEAD)


def review_ask_lines(directory: Path) -> list[str]:
    """Read the logged Review Ask messages without a read of the whole message log.

    send.py adds each Ask to the small Ask log when it writes the message log. On the first read
    on a machine, one scan of the message log makes the Ask log.
    """
    path = directory / REVIEW_ASK_LOG
    if not path.exists():
        with lock_message_state(directory):
            if not path.exists():
                write_text_atomic(path, "".join(_logged_review_asks(directory / "log.jsonl")))
    return path.read_text(encoding="utf-8").splitlines()


def _logged_review_asks(log: Path) -> Generator[str]:
    try:
        with log.open(encoding="utf-8") as lines:
            for line in lines:
                if "(via Review), Ask question" not in line:
                    continue
                try:
                    entry = cast(object, json.loads(line))
                except ValueError:
                    continue
                match entry:
                    case {"kept_event": str()}:
                        continue
                    case {"text": str(text)} if is_review_ask(text):
                        yield line if line.endswith("\n") else line + "\n"
                    case _:
                        pass
    except FileNotFoundError:
        return


# Keep the file a JSON object. A tab on its own line identifies the record layout.
KEY_HEADER = b"{\n\t\n"
KEY_FOOTER = b"\n}\n"
LARGE_KEY_FILE = 1024 * 1024
DAMAGED_KEYS = "keys.damaged"
KEY_RETENTION = timedelta(days=7)
EVENT_PREFIXES = ("worker-completion:", "producer-batch:", "detached-run:", "switched-input:")
FINISHED_FIELDS = frozenset(("last", "pending", "once_accepted", "once_confirmed"))
# Match a JSON key at the start of a line, including escaped quotes.
KEY_PREFIX = re.compile(rb'\n"[^"\\]*(?:\\.[^"\\]*)*":')


def _key_prefix(key: str) -> bytes:
    return b"\n" + json.dumps(key).encode("ascii") + b":"


def _key_line(key: str, value: object) -> bytes:
    return (json.dumps(key) + ":" + json.dumps(value, separators=(",", ":"))).encode("ascii")


@dataclass(frozen=True)
class KeyBaseVersion:
    """Identify one version of a base file."""

    path: Path
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def of(cls, path: Path, source: os.stat_result) -> KeyBaseVersion:
        return cls(path, source.st_dev, source.st_ino, source.st_size, source.st_mtime_ns, source.st_ctime_ns)


@dataclass(frozen=True)
class ParsedChanges:
    """The complete lines of a changes file and their values. Do not edit the values."""

    lines: bytes
    values: dict[str, object]


class SharedKeyFiles:
    """Hold the last large base and its parsed changes for all threads."""

    def __init__(self) -> None:
        self.load_lock: Lock = Lock()
        self.bases: dict[KeyBaseVersion, bytes] = {}
        self.changes: ParsedChanges = ParsedChanges(b"", {})


_shared_keys = SharedKeyFiles()


def _read_base(path: Path, stream: io.BufferedReader, source: os.stat_result) -> bytes:
    """Read each version of a large base one time in this process."""
    if source.st_size < LARGE_KEY_FILE:
        return stream.read()
    version = KeyBaseVersion.of(path, source)
    # Only a local file read occurs under this lock. The caller can hold the message state lock.
    with _shared_keys.load_lock:
        saved = _shared_keys.bases.get(version)
        if saved is not None:
            return saved
        data = stream.read()
        if len(data) == source.st_size and data.startswith(KEY_HEADER) and data.endswith(KEY_FOOTER):
            _shared_keys.bases = {version: data}
        return data


def _read_changes(path: Path, *, share: bool = False) -> tuple[dict[str, object], bytes]:
    """Return the readable changes and the damaged lines. One bad line must not stop every send.

    With `share`, all threads use the same values. The caller must not edit them.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {}, b""
    parsed = _shared_keys.changes if share else ParsedChanges(b"", {})
    if not data.startswith(parsed.lines):
        # A join removed the file that contained the parsed lines.
        parsed = ParsedChanges(b"", {})
    added: dict[str, object] = {}
    damaged = b""
    start = end = len(parsed.lines)
    stream = io.BytesIO(data)
    _ = stream.seek(start)
    for line in stream:
        if not line.endswith(b"\n"):
            break
        end += len(line)
        try:
            row = cast(object, json.loads(line))
        except (ValueError, RecursionError):
            row = None
        if isinstance(row, dict):
            added.update(cast(dict[str, object], row))
        else:
            damaged += line
    if end == start:
        return parsed.values, b""
    values = {**parsed.values, **added}
    if share and not damaged:
        _shared_keys.changes = ParsedChanges(data[:end], values)
    return values, damaged


def _save_damaged(directory: Path, lines: bytes) -> None:
    """Keep the lines before a full write removes them. The next send reports this file."""
    if not lines:
        return
    path = directory / DAMAGED_KEYS
    try:
        saved = path.read_bytes()
    except FileNotFoundError:
        saved = b""
    if lines not in saved:
        write_bytes_atomic(path, saved + lines, mode=0o600)


class MessageKeyRecords(MutableMapping[str, object]):
    """Read a changed key first. Decode a base record only when a caller needs it."""

    def __init__(self, text: bytes, changes: dict[str, object], *, damaged: bool = False) -> None:
        self.text: bytes = text
        self.changes: dict[str, object] = changes
        self.damaged: bool = damaged
        self.before: dict[str, object] = {}
        self.loaded: dict[str, object] = {}

    def _locate(self, key: str) -> None:
        if key in self.before:
            return
        value = self.changes.get(key)
        if key not in self.changes:
            prefix = _key_prefix(key)
            start = self.text.find(prefix)
            if start >= 0:
                end = self.text.index(b"\n", start + 1)
                value = cast(object, json.loads(self.text[start + len(prefix):end].removesuffix(b",")))
        self.before[key] = value
        if value is not None:
            self.loaded[key] = deepcopy(value)

    @override
    def __getitem__(self, key: str) -> object:
        self._locate(key)
        return self.loaded[key]

    @override
    def __setitem__(self, key: str, value: object) -> None:
        self._locate(key)
        self.loaded[key] = value

    @override
    def __delitem__(self, key: str) -> None:
        self._locate(key)
        del self.loaded[key]

    @override
    def __iter__(self) -> Iterator[str]:
        if self.text:
            records = cast(dict[str, object], json.loads(self.text))
            records.update(self.changes)
            self.changes = records
            self.text = b""
        keys = dict.fromkeys(self.loaded)
        keys.update(dict.fromkeys(key for key, value in self.changes.items() if value is not None and key not in self.before))
        return iter(keys)

    @override
    def __len__(self) -> int:
        return sum(1 for _ in self)

    def save(self, directory: Path) -> None:
        updates = {key: self.loaded.get(key) for key, old in self.before.items() if self.loaded.get(key) != old}
        if not updates:
            return
        base = directory / "keys.json"
        path = directory / "keys.changes"
        size = _append_changes(path, updates)
        self.before.update(deepcopy(updates))
        try:
            if self.damaged or size >= LARGE_KEY_FILE or base.stat().st_size < LARGE_KEY_FILE:
                # Another write under this lock can replace the base after our read.
                changes, damaged = _read_changes(path)
                _save_damaged(directory, damaged)
                write_bytes_atomic(base, _joined_keys(base.read_bytes(), changes))
                _remove_changes(path)
                self.damaged = False
        except (OSError, ValueError) as error:
            print(f"Send saved the changes but could not join {path}: {error}", file=sys.stderr)


def _joined_keys(text: bytes, changes: dict[str, object]) -> bytes:
    """Replace the changed lines. Copy each range of unchanged lines once."""
    if not (text.startswith(KEY_HEADER) and text.endswith(KEY_FOOTER)):
        records = cast(dict[str, object], json.loads(text))
        _apply_changes(records, changes)
        return KEY_HEADER + b",\n".join(_key_line(key, value) for key, value in records.items()) + KEY_FOOTER
    parts: list[bytes | memoryview[int]] = [KEY_HEADER]
    for key, value in changes.items():
        if value is not None:
            parts.extend((_key_line(key, value), b",\n"))
    prefixes = {_key_prefix(key) for key in changes}
    view = memoryview(text)
    cursor = len(KEY_HEADER)
    for match in KEY_PREFIX.finditer(text):
        if match[0] in prefixes:
            start = match.start() + 1
            if cursor < start:
                parts.append(view[cursor:start])
            cursor = text.index(b"\n", start) + 1
    if cursor < len(view) - len(KEY_FOOTER):
        parts.append(view[cursor:-len(KEY_FOOTER)])
    elif len(parts) > 1:
        # Each earlier part ends with a comma and a new line.
        parts[-1] = parts[-1][:-2]
    parts.append(KEY_FOOTER)
    return b"".join(parts)


def _apply_changes(records: dict[str, object], changes: dict[str, object]) -> None:
    for key, value in changes.items():
        if value is None:
            _ = records.pop(key, None)
        else:
            records[key] = value


def _remove_changes(path: Path) -> None:
    path.unlink()
    sync_folder(path.parent)


def _append_changes(path: Path, updates: dict[str, object]) -> int:
    line = json.dumps(updates, separators=(",", ":")).encode("ascii") + b"\n"
    try:
        stream = path.open("r+b")
    except FileNotFoundError:
        write_bytes_atomic(path, line, mode=0o600)
        return len(line)
    with stream:
        end = stream.seek(0, os.SEEK_END)
        if end:
            _ = stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                _ = stream.seek(0)
                end = stream.read().rfind(b"\n") + 1
                _ = stream.truncate(end)
                _ = stream.seek(end)
        _ = stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
        return end + len(line)


def _expired_event(value: object, cutoff: datetime) -> bool:
    if not isinstance(value, dict):
        return False
    record = cast(dict[str, object], value)
    if not FINISHED_FIELDS.issuperset(record) or ("pending" in record and record["pending"] != {}):
        return False
    if record.get("once_accepted", True) is not True or record.get("once_confirmed", True) is not True:
        return False
    last = record.get("last")
    if not isinstance(last, dict) or not last:
        return False
    try:
        for stamp in cast(dict[str, object], last).values():
            if not isinstance(stamp, str) or datetime.fromisoformat(stamp) >= cutoff:
                return False
        return True
    except (ValueError, TypeError, OverflowError):
        return False


def _prune_lines(data: bytes, cutoff: datetime) -> bytes:
    """Check every line in small groups. Keep the original bytes of retained records."""
    if not data.endswith(KEY_FOOTER):
        return data
    rows = data[len(KEY_HEADER):-len(KEY_FOOTER)].split(b",\n")
    removed = False
    for group in batched(range(len(rows)), 256):
        block = b"{" + b",".join(rows[index] for index in group) + b"}"
        records = cast(dict[str, object], json.loads(block))
        for index, (key, value) in zip(group, records.items(), strict=True):
            if key.startswith(EVENT_PREFIXES) and _expired_event(value, cutoff):
                rows[index] = b""
                removed = True
    if not removed:
        return data
    return KEY_HEADER + b",\n".join(filter(None, rows)) + KEY_FOOTER


def _prepare_legacy_keys(data: bytes, cutoff: datetime, *, due: bool) -> bytes:
    decoded = cast(object, json.loads(data))
    if not isinstance(decoded, dict):
        return data
    records = cast(dict[str, object], decoded)
    count = len(records)
    if due:
        for key in tuple(records):
            if key.startswith(EVENT_PREFIXES) and _expired_event(records[key], cutoff):
                del records[key]
    if len(records) == count and len(data) < LARGE_KEY_FILE:
        return data
    rows = (_key_line(key, value) for key, value in records.items())
    return KEY_HEADER + b",\n".join(rows) + KEY_FOOTER


def prepare_message_keys(directory: Path, at: datetime) -> None:
    """Prepare the replacement outside the lock. Replace only the snapshot we read."""
    path = directory / "keys.json"
    checked = directory / "keys.pruned"
    stamp = at.timestamp()
    try:
        with path.open("rb") as stream:
            source = os.fstat(stream.fileno())
            header = stream.read(len(KEY_HEADER))
            try:
                age = stamp - checked.stat().st_mtime
                due = age < 0 or age >= 86400
            except FileNotFoundError:
                due = True
            if not due and (header == KEY_HEADER or source.st_size < LARGE_KEY_FILE):
                return
            _ = stream.seek(0)
            data = stream.read()
        cutoff = at.astimezone(timezone.utc) - KEY_RETENTION
        try:
            if header == KEY_HEADER:
                text = _prune_lines(data, cutoff)
            else:
                text = _prepare_legacy_keys(data, cutoff, due=due)
        except (ValueError, RecursionError):
            # Leave damaged data for the normal reader to report.
            text = data
        replacement = (nullcontext(path) if text is data else
                       prepared_replacement(path, text, mode=source.st_mode & 0o777))
        with replacement as staging, lock_message_state(directory, timeout=0):
            current = path.stat()
            if not os.path.samestat(current, source) or current.st_ctime_ns != source.st_ctime_ns:
                return
            if text is not data:
                os.replace(staging, path)
                sync_folder(directory)
            if due:
                with checked.open("ab"):
                    os.utime(checked, (stamp, stamp))
    except OSError:
        # A busy lock or a failed check must not prevent delivery.
        return


def read_message_keys(directory: Path, *, require_readable: bool = False, state: Path | None = None) -> object:
    """Name the state folder when its lock also protects the keys of another folder."""
    path = directory / "keys.json"
    try:
        for attempt in range(4):
            # The lock stops other writers, so the last read can finish.
            with nullcontext() if attempt < 3 else lock_message_state(state or directory):
                try:
                    stream = path.open("rb")
                except FileNotFoundError:
                    records: dict[str, object] = {}
                    changes, _ = _read_changes(directory / "keys.changes")
                    _apply_changes(records, changes)
                    if not path.exists():
                        return records
                    continue
                with stream:
                    source = os.fstat(stream.fileno())
                    data = _read_base(path, stream, source)
                    large = source.st_size >= LARGE_KEY_FILE and data.startswith(KEY_HEADER) and data.endswith(KEY_FOOTER)
                    changes, damaged = _read_changes(directory / "keys.changes", share=large)
                    if damaged and attempt < 2:
                        # A writer can replace an incomplete line during this read. The caller can hold the lock.
                        continue
                    try:
                        current = path.stat()
                    except FileNotFoundError:
                        continue
                    if not os.path.samestat(source, current) or source.st_mtime_ns != current.st_mtime_ns or source.st_size != current.st_size:
                        continue
                    if large:
                        return MessageKeyRecords(data, changes, damaged=bool(damaged))
                    decoded = cast(object, json.loads(data))
                    if changes:
                        if not isinstance(decoded, dict):
                            raise ValueError(f"Invalid message keys in {path}")
                        _apply_changes(cast(dict[str, object], decoded), changes)
                    return cast(object, decoded)
        raise OSError(f"Message keys changed during every read of {path}")
    except (OSError, ValueError):
        if require_readable:
            raise
        return {}


def write_message_keys(directory: Path, keys: object) -> None:
    if isinstance(keys, MessageKeyRecords):
        keys.save(directory)
        return
    path = directory / "keys.changes"
    pending = path.exists()
    if pending:
        # A full snapshot includes the changes from its read. Keep replay safe until removal.
        changes, damaged = _read_changes(path)
        _save_damaged(directory, damaged)
        records = cast(dict[str, object], keys)
        edits = {key: records.get(key) for key, old in changes.items() if records.get(key) != old}
        if edits:
            _ = _append_changes(path, edits)
    write_text_atomic(directory / "keys.json", json.dumps(keys, separators=(",", ":")) + "\n")
    if pending:
        _remove_changes(path)


class KeyChanges[T](MutableMapping[str, T]):
    """Copy each record on first access so nested edits also count as changes."""

    def __init__(self, records: MutableMapping[str, T]) -> None:
        self.records: MutableMapping[str, T] = records
        self.before: dict[str, T | None] = {}

    def remember(self, key: str) -> None:
        if key not in self.before:
            self.before[key] = deepcopy(self.records.get(key))

    def changed(self) -> bool:
        return any(self.records.get(key) != original for key, original in self.before.items())

    @override
    def __getitem__(self, key: str) -> T:
        self.remember(key)
        return self.records[key]

    @override
    def __setitem__(self, key: str, value: T) -> None:
        self.remember(key)
        self.records[key] = value

    @override
    def __delitem__(self, key: str) -> None:
        self.remember(key)
        del self.records[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self.records)

    @override
    def __len__(self) -> int:
        return len(self.records)


def scan_records[T](records: MutableMapping[str, T]) -> Generator[tuple[str, T]]:
    """Read every record without a copy. Get a record by its key before you edit it."""
    if not isinstance(records, MessageKeyRecords):
        yield from records.items()
        return
    for key in records:
        yield key, cast(T, records.loaded[key] if key in records.loaded else records.changes[key])


class _ReleaseKeyState(TypedDict):
    paused_batches: NotRequired[list[str]]
    paused_receipts: NotRequired[dict[str, str]]
    last: dict[str, str]
    once_accepted: NotRequired[bool]


def record_released_acceptances(held: tuple[ReviewMessage, ...], fallback_recipient: str, at: float, *,
                                directory: Path, require_readable: bool = False) -> None:
    """Start the repeat window for each key when its message reaches the recipient."""
    keyed = [(item.key, item.key_recipient or fallback_recipient) for item in held if item.key]
    if not keyed:
        return
    accepted_at = datetime.fromtimestamp(at, timezone.utc)
    with lock_message_state(directory):
        records = read_message_keys(directory, require_readable=require_readable)
        states = KeyChanges(cast(MutableMapping[str, _ReleaseKeyState], records))
        for key, address in keyed:
            state = states.setdefault(key, {"last": {}})
            last = state["last"].get(address)
            if last is None or datetime.fromisoformat(last) < accepted_at:
                state["last"][address] = accepted_at.isoformat()
        for item in held:
            if item.key and item.once_per_key:
                states[item.key]["once_accepted"] = True
        if states.changed():
            write_message_keys(directory, records)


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


def legacy_review_keys(*identities: str) -> tuple[LegacyReviewHoldKey, ...]:
    return tuple(LegacyReviewHoldKey(identity) for identity in dict.fromkeys(identities) if identity)


def migrated_batch_key(owner: str, session: str) -> LegacyReviewHoldKey:
    return LegacyReviewHoldKey(f"{MIGRATED_BATCH_PREFIX}{quote(owner, safe='')}:{quote(session, safe='')}")


def review_batch_recipient(key: BatchRecipientKey) -> str:
    if key.value.startswith(MIGRATED_BATCH_PREFIX):
        owner, _, _ = key.value.removeprefix(MIGRATED_BATCH_PREFIX).partition(":")
        return unquote(owner)
    return key.value


def migrated_batch_owner(session: str, unit: str) -> str | None:
    """Find the staff ID for a timer that names the old batch."""
    separate = _legacy_hold_directory().glob(f"{MIGRATED_BATCH_PREFIX}*:{quote(session, safe='')}.json")
    merged = (path for path in _batch_directory().glob("[!.]*.json")
              if path.stem != session and not path.name.startswith(DIRECTOR_BATCH_PREFIX))
    for path in chain(separate, merged):
        try:
            with read_and_format_review(path):
                timer = _read_batch_record(path).get("timer")
        except ReviewFileError as error:
            report_review_error(error)
            continue
        if isinstance(timer, dict) and cast(dict[str, object], timer).get("unit") == unit:
            return review_batch_recipient(LegacyReviewHoldKey(path.stem))
    return None


def _legacy_hold_owner_directory(identity: str) -> Path:
    return _legacy_hold_directory() / ".staff" / BatchRecipientKey(identity).value


def legacy_hold_owners(session: str) -> tuple[str, ...]:
    """Find the staff IDs that recorded this legacy hold."""
    directory = _legacy_hold_owner_directory(session).parent
    try:
        return tuple(sorted(path.name for path in directory.iterdir()
                            if not path.name.startswith(".") and (path / session).is_file()))
    except FileNotFoundError:
        return ()


def remember_legacy_hold_owner(identity: StaffId, session: str) -> bool:
    """Record the source of a legacy hold when it needs a marker."""
    hold = LegacyReviewHoldKey(session).state_path
    try:
        if identity != session and hold.exists():
            source = _legacy_hold_owner_directory(identity) / session
            if not source.exists():
                write_text_atomic(source, "", new_file_mode=0o600)
    except OSError as error:
        print(f"Could not record the legacy review hold {str(hold)!r} for staff ID {identity}. {error}",
              file=sys.stderr)
        return False
    return True


def staff_legacy_review_keys(identity: str, *sessions: str, require_readable: bool = False) -> tuple[LegacyReviewHoldKey, ...]:
    """Find the old review holds of a member. An unreadable folder gives one line, or the error with `require_readable`."""
    directory = _legacy_hold_owner_directory(identity)
    try:
        if require_readable and _legacy_hold_directory().exists():
            # The search for the migrated groups does not report an unreadable folder.
            _ = os.listdir(_legacy_hold_directory())
        retained = sorted(path.name for path in directory.iterdir() if not path.name.startswith("."))
    except FileNotFoundError:
        retained = []
    except OSError as error:
        if require_readable:
            raise
        print(f"saved review messages: {directory}: {error}", file=sys.stderr)
        retained = []
    pattern = f"{MIGRATED_BATCH_PREFIX}{quote(identity, safe='')}:*.json"
    migrated = sorted(path.stem for path in _legacy_hold_directory().glob(pattern))
    return legacy_review_keys(identity, *sessions, *retained, *migrated)


def direct_review_keys(session: str, member: StaffRow | None, *, previous_session: str = ""
                       ) -> tuple[BatchRecipientKey, ...]:
    if member is None:
        return BatchRecipientKey(session), *legacy_review_keys(session, previous_session)
    if isinstance(batch_wait(member.kind), BatchWait):
        return ()
    return BatchRecipientKey(member.id), *staff_legacy_review_keys(member.id, session, previous_session)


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
    stalls: int = field(default=0, compare=False)
    archived: bool = False
    refused: bool = field(default=False, compare=False)
    scan_started: float | None = field(default=None, compare=False)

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
    marked: bool = False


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
    from scripts.production.development_roles import base_kind

    return BATCH_WAITS.get(base_kind(kind), NoBatchWait.DIRECT)


@dataclass(frozen=True)
class RecipientBatchState:
    typed_at: float | NoTypedPrompt = NoTypedPrompt.UNRECORDED
    messages: tuple[ReviewMessage, ...] = ()
    reservations: tuple[ReservedMessageBatch, ...] = ()
    ready: bool = False
    timer: ScheduledProducerTimer | NoScheduledProducerTimer = NoScheduledProducerTimer.UNSCHEDULED
    paused: tuple[SavedBatchPauseTransfer, ...] = ()
    wait: BatchWait = BatchWait.GROUP
    generation: DirectorBatchGeneration | NoDirectorBatchGeneration = NoDirectorBatchGeneration.UNPROVED
    director_owner: StaffId | NoDirectorBatchOwner = NoDirectorBatchOwner.UNSAVED
    merged_sources: tuple[str, ...] = ()
    open_timer: ScheduledProducerTimer | NoScheduledProducerTimer = NoScheduledProducerTimer.UNSCHEDULED
    missing_producer_reports: tuple[str, ...] = ()

    @property
    def committed(self) -> tuple[ReviewMessage, ...]:
        paused = tuple(message for transfer in self.paused for message in transfer.messages)
        return (*paused, *(message for batch in self.reservations for message in batch.messages))

    @property
    def saved(self) -> tuple[ReviewMessage, ...]:
        return (*self.committed, *self.messages)


class AlreadyKeptForReview:
    """A saved message already owns this key."""


class DirectorTimerUnavailable(RuntimeError):
    """The message needs direct delivery."""


class DirectorGroupFull(DirectorTimerUnavailable):
    """The open director group has no room for the message."""


class DirectorReleaseLockBusy(TimeoutError):
    """A lock prevented the director group release."""


class MessageStateBusy(DirectorReleaseLockBusy):
    """The release must drop the conversation lock before it waits for message state."""


def producer_batch_minutes() -> float:
    return conf.read("send").number("producer_batch_minutes")


def director_batch_bytes() -> int:
    return conf.read("send").whole("director_batch_bytes")


def _review_root() -> Path:
    return Path(MessagePaths(str(Path.home()), "").review)


def _legacy_hold_directory() -> Path:
    return _review_root() / ".holds"


def _batch_directory() -> Path:
    return _review_root() / ".batches"


def held_file(key: BatchRecipientKey) -> Path:
    return _legacy_hold_directory() / (key.value + ".held.md")


_message_deadline: ContextVar[float | None] = ContextVar("message_deadline", default=None)


@contextmanager
def limit_message_wait(deadline: float) -> Generator[None]:
    token = _message_deadline.set(deadline)
    try:
        yield
    finally:
        _message_deadline.reset(token)


_producer_release_wait: ContextVar[float | None] = ContextVar("producer_release_wait", default=None)


@contextmanager
def producer_release(*, wait_for_message_state: bool = False) -> Generator[None]:
    """Limit the wait for shared state under a conversation lock. Keep the normal producer file locks."""
    wait = batch_retry_seconds() if wait_for_message_state else 0.0
    outer = _producer_release_wait.get()
    if outer is not None:
        wait = min(outer, wait)
    token = _producer_release_wait.set(wait)
    try:
        yield
    finally:
        _producer_release_wait.reset(token)


_director_message_lock_wait: ContextVar[float | None] = ContextVar("director_message_lock_wait", default=None)


@contextmanager
def try_director_release_locks(*, wait_for_message_state: bool = False) -> Generator[None]:
    wait = batch_retry_seconds() if wait_for_message_state else 0.0
    outer = _director_message_lock_wait.get()
    if outer is not None:
        wait = min(outer, wait)
    token = _director_message_lock_wait.set(wait)
    try:
        yield
    finally:
        _director_message_lock_wait.reset(token)


@contextmanager
def _file_lock(path: Path, mode: int) -> Generator[None]:
    _make_state_folder(_review_root().parent, path.parent)
    if mode == fcntl.LOCK_EX and _director_message_lock_wait.get() is not None:
        operation_deadline.check()
        with file_lock.exclusive(path, wait=False) as acquired:
            if acquired is file_lock.LockResult.BUSY:
                raise DirectorReleaseLockBusy(f"the lock {path.name} is busy")
            yield
        return
    deadline = _message_deadline.get()
    if mode == fcntl.LOCK_EX and deadline is not None:
        with file_lock.exclusive_within(path, max(0.0, deadline - monotonic())) as acquired:
            if acquired is file_lock.LockResult.BUSY:
                raise DirectorReleaseLockBusy(f"the lock {path.name} is busy")
            yield
        return
    with path.open("a") as lock:
        fcntl.flock(lock, mode)
        yield


def _locked(path: Path) -> AbstractContextManager[None]:
    return _file_lock(path.with_suffix(".lock"), fcntl.LOCK_EX)


def _read_batch_record(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    if not path.name.startswith(DIRECTOR_BATCH_PREFIX) and not text.strip():
        return {}
    record = cast(object, json.loads(text))
    if not isinstance(record, dict):
        raise ValueError("review hold must be a JSON object")
    return cast(dict[str, object], record)


def _read_state(path: Path) -> RecipientBatchState:
    return _decode_state(path, _read_batch_record(path))


def _reservation_records(record: dict[str, object]) -> tuple[dict[str, object], ...]:
    release = cast(dict[str, object] | None, record.get("releasing"))
    additional = cast(list[dict[str, object]], record.get("additional_reservations", []))
    return (release, *additional) if release else tuple(additional)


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
    reservations = tuple(ReservedMessageBatch(str(release["id"]), read_review_messages(release["messages"]),
                                             str(release.get("urgent_id", "")), int(cast(int, release.get("stalls", 0))),
                                             release.get("archived") is True, release.get("refused") is True,
                                             cast(float | None, release.get("scan_started")))
                         for release in _reservation_records(value))
    legacy = read_review_messages(value.get("reserved", []))
    def read_timer(name: str) -> ScheduledProducerTimer | NoScheduledProducerTimer:
        timer = cast(dict[str, object], value.get(name) or {})
        if not timer:
            return NoScheduledProducerTimer.UNSCHEDULED
        return ScheduledProducerTimer(str(timer["unit"]), ProducerReleaseTime(cast(float, timer["epoch"])))
    paused = tuple(SavedBatchPauseTransfer(str(item["receipt"]), str(item["resume_key"]),
                       read_review_messages(item["messages"]),
                       str(item.get("urgent_id", "")), item.get("marked") is True)
                   for item in cast(list[dict[str, object]], value.get("paused", [])))
    saved = (*legacy, *messages)
    if _is_legacy_review(value):
        if isinstance(typed_at, float):
            _ = datetime.fromtimestamp(typed_at, timezone.utc)
        saved = _identify_review_messages(path, saved)
    generation = cast(dict[str, object], value.get("generation") or {})
    pid, started = generation.get("pid"), generation.get("started")
    return RecipientBatchState(typed_at, saved, reservations,
                              value.get("ready") is True or value.get("release_pending") is True, read_timer("timer"), paused,
                              next((wait for wait in BatchWait if wait.value == value.get("wait")), BatchWait.GROUP),
                              DirectorBatchGeneration(pid, started)
                              if isinstance(pid, int) and isinstance(started, str)
                              else NoDirectorBatchGeneration.UNPROVED,
                              StaffId(owner) if isinstance(owner, str) and owner else NoDirectorBatchOwner.UNSAVED,
                              tuple(cast(list[str], value.get("merged_sources", []))), read_timer("open_timer"),
                              tuple(cast(list[str], value.get("missing_producer_reports", []))))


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
        release_by = float(item.get("release_by", 0))
        notice_at = float(item.get("notice_at", 0))
        arrival_warning = item.get("arrival_warning") is True
        if isinstance(sender, str) and sender:
            messages.append(DirectorReviewMessage(*fields, sender_staff_id=StaffId(sender),
                                                  release_by=release_by, notice_at=notice_at, arrival_warning=arrival_warning))
        else:
            messages.append(ReviewMessage(*fields, release_by=release_by, notice_at=notice_at, arrival_warning=arrival_warning))
    return tuple(messages)


def _write_state(path: Path, state: RecipientBatchState) -> None:
    timer = state.timer
    record: dict[str, object] = {
        "typed_at": None if isinstance(state.typed_at, NoTypedPrompt) else state.typed_at,
        "messages": [asdict(item) for item in state.messages],
        "releasing": asdict(state.reservations[0]) if state.reservations else None,
        "ready": state.ready,
        "timer": {"unit": timer.unit, "epoch": timer.release.epoch}
        if isinstance(timer, ScheduledProducerTimer) else None,
        "paused": [asdict(transfer) for transfer in state.paused],
        "wait": state.wait.value,
    }
    if isinstance(state.open_timer, ScheduledProducerTimer):
        record["open_timer"] = {"unit": state.open_timer.unit, "epoch": state.open_timer.release.epoch}
    if len(state.reservations) > 1:
        record["additional_reservations"] = [asdict(batch) for batch in state.reservations[1:]]
    if isinstance(state.generation, DirectorBatchGeneration):
        record["generation"] = asdict(state.generation)
    if not isinstance(state.director_owner, NoDirectorBatchOwner):
        record["director_owner"] = state.director_owner
    if state.missing_producer_reports:
        record["missing_producer_reports"] = state.missing_producer_reports
    if state.merged_sources:
        record["merged_sources"] = list(state.merged_sources)
    write_text_atomic(path, json.dumps(record), new_file_mode=0o600)


def _is_legacy_review(record: dict[str, object]) -> bool:
    return "typed_at" not in record and "messages" in record


def _legacy_message_fields(message: ReviewMessage) -> dict[str, object]:
    """Keep the original fields for saved receipt hashes."""
    fields: dict[str, object] = asdict(message)
    del fields["release_by"], fields["notice_at"], fields["arrival_warning"]
    return fields


def _identify_review_messages(path: Path, messages: tuple[ReviewMessage, ...]) -> tuple[ReviewMessage, ...]:
    return tuple(item if item.message_id else replace(item, message_id=hashlib.sha256(
        f"{path.parent.name}/{path.name}:{index}:{json.dumps(_legacy_message_fields(item), sort_keys=True)}".encode()).hexdigest())
        for index, item in enumerate(messages))


def _migration_batch_state(path: Path) -> RecipientBatchState:
    state = _read_state(path)
    for message in state.saved:
        _ = message.sender.encode(), message.native_id.encode(), message.text.encode()
    return state


def validate_batch_file(path: Path) -> None:
    _ = _migration_batch_state(path)


class SeparateBatchReservations(ValueError):
    """The batches have different receipts for their active reservations."""


def _merged_batch_state(source: Path, current: RecipientBatchState, incoming: RecipientBatchState
                        ) -> RecipientBatchState:
    reservations = current.reservations or incoming.reservations
    if current.reservations and incoming.reservations and current.reservations != incoming.reservations:
        if {batch.id for batch in current.reservations} == {batch.id for batch in incoming.reservations}:
            raise ValueError("the same release receipt has different reservations")
        raise SeparateBatchReservations("the batches have different release reservations")
    paused: dict[str, SavedBatchPauseTransfer] = {}
    for transfer in (*current.paused, *incoming.paused):
        if paused.setdefault(transfer.receipt, transfer) != transfer:
            raise ValueError("the batches have different pause transfers for the same receipt")
    staged = replace(current, reservations=reservations, paused=tuple(paused.values()))
    saved = Counter(json.dumps(asdict(message), sort_keys=True) for message in staged.saved)
    messages = list(staged.messages)
    for message in _identify_review_messages(source, incoming.messages):
        identity = json.dumps(asdict(message), sort_keys=True)
        if saved[identity]:
            saved[identity] -= 1
        else:
            messages.append(message)
    prompts = tuple(value for value in (current.typed_at, incoming.typed_at) if isinstance(value, float))
    typed_at = max(prompts, default=NoTypedPrompt.UNRECORDED)
    return replace(staged, typed_at=typed_at, messages=tuple(messages), ready=current.ready or incoming.ready)


def merge_legacy_hold(source: Path, target: Path, *, dry_run: bool) -> None:
    """Combine pending review messages under the migration command's locks."""
    incoming = _migration_batch_state(source)
    current = _migration_batch_state(target)
    receipt = f"{source.name}:{hashlib.sha256(source.read_bytes()).hexdigest()}"
    state = current
    if receipt not in current.merged_sources:
        state = _merged_batch_state(source, current, incoming)
        if dry_run:
            return
        if isinstance(incoming.timer, ScheduledProducerTimer) and (
                not isinstance(state.timer, ScheduledProducerTimer) or not _timer_active(state.timer.unit)):
            state = replace(state, timer=incoming.timer)
        state = replace(state, merged_sources=(*state.merged_sources, receipt))
        _write_state(target, state)
    if dry_run:
        return
    if isinstance(incoming.timer, ScheduledProducerTimer):
        state = _schedule_pending(BatchRecipientKey(target.stem), state, time())
    source.unlink()
    # Keep the merge receipt until the source removal is durable.
    sync_folder(source.parent)
    _write_state(target, replace(state, merged_sources=tuple(item for item in state.merged_sources if item != receipt)))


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


_allow_new_state_roots = True


@contextmanager
def without_new_state_roots() -> Generator[None]:
    """Prevent all threads in a release process from restoring a removed state root."""
    global _allow_new_state_roots
    previous = _allow_new_state_roots
    _allow_new_state_roots = False
    try:
        yield
    finally:
        _allow_new_state_roots = previous


def state_roots() -> set[Path]:
    return {message_state_directory().parent, _review_root().parent}


def _make_state_folder(root: Path, folder: Path, *, mode: int = 0o700) -> None:
    """Create state roots on first use. Release processes can create only their children."""
    try:
        folder.mkdir(mode=mode, parents=_allow_new_state_roots, exist_ok=True)
    except FileNotFoundError:
        if _allow_new_state_roots or root not in folder.parent.parents:
            raise
        _make_state_folder(root, folder.parent, mode=0o777)
        folder.mkdir(mode=mode, exist_ok=True)


def _pause_root() -> Path:
    return Path(pause_directory(str(_review_root())))


def _pause_lock_path(identity: StaffId) -> Path:
    return _pause_root() / (hashlib.sha256(identity.encode()).hexdigest() + ".lock")


_pause_locks: ContextVar[frozenset[tuple[int, int, Path]]] = ContextVar("pause_locks", default=frozenset())


@contextmanager
def _standalone_lock(path: Path, timeout: float) -> Generator[int | None]:
    """Keep the descriptor available for a synchronous release in send.py."""
    with path.open("a") as lock:
        descriptor = lock.fileno()
        if timeout == math.inf:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        else:
            deadline = monotonic() + timeout
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        yield None
                        return
                    sleep(min(remaining, file_lock.LOCK_RETRY_SECONDS))
        yield descriptor


@contextmanager
def pause_lock(identity: StaffId, *, timeout: float = math.inf) -> Generator[None]:
    """Serialize deliveries and let a nested send reuse its thread's lock."""
    path = _pause_lock_path(identity)
    owner = (os.getpid(), get_ident(), path)
    active = _pause_locks.get()
    if owner in active:
        yield
        return
    _make_state_folder(_review_root().parent, path.parent)
    held = False
    try:
        with ExitStack() as locks:
            descriptor = None
            if release_marked_group is None and _director_message_lock_wait.get() is None:
                descriptor = locks.enter_context(_standalone_lock(path, timeout))
                if descriptor is None:
                    raise TimeoutError("deadline passed while waiting for the conversation lock")
            elif timeout == math.inf:
                _ = locks.enter_context(_file_lock(path, fcntl.LOCK_EX))
            elif locks.enter_context(file_lock.exclusive_within(path, timeout)) is file_lock.LockResult.BUSY:
                error = "deadline passed while waiting for the conversation lock"
                if _director_message_lock_wait.get() is not None:
                    raise DirectorReleaseLockBusy(error)
                raise TimeoutError(error)
            held = True
            token = _pause_locks.set(active | {owner})
            try:
                if _director_message_lock_wait.get() is None:
                    _release_before_sender(identity, descriptor)
                yield
            finally:
                _pause_locks.reset(token)
    finally:
        if held:
            _after_pause_lock_release(identity)


@contextmanager
def try_pause_lock(identity: StaffId) -> Generator[bool]:
    held = False
    try:
        path = _pause_lock_path(identity)
        _make_state_folder(_review_root().parent, path.parent)
        with _standalone_lock(path, 0) as descriptor:
            held = descriptor is not None
            if held:
                token = _pause_locks.set(_pause_locks.get() | {(os.getpid(), get_ident(), path)})
                try:
                    _release_before_sender(identity, descriptor)
                finally:
                    _pause_locks.reset(token)
            yield held
    finally:
        if held:
            _after_pause_lock_release(identity)


def kept_marker(identity: StaffId) -> Path:
    """A send that met a busy conversation lock kept a message for this staff ID (List 2315)."""
    path = _pause_lock_path(identity)
    return path.with_name(path.name + ".kept")


def mark_kept(identity: StaffId) -> None:
    path = kept_marker(identity)
    _make_state_folder(_review_root().parent, path.parent)
    path.touch()


def write_kept_retry(path: Path, deadline: float, delay: float) -> None:
    """Keep the retry in memory if the pause state root disappears."""
    with suppress(FileNotFoundError):
        _make_state_folder(_review_root().parent, path.parent)
        write_text_atomic(path, f"{deadline} {delay}", make_folder=False)


_result_wakes: ContextVar[dict[StaffId, Callable[[], object]]] = ContextVar("result_wakes", default={})


def defer_result_wake(identity: StaffId, wake: Callable[[], object]) -> bool:
    """The pause lock owns this wake until the sender releases the lock."""
    if (os.getpid(), get_ident(), _pause_lock_path(identity)) not in _pause_locks.get():
        return False
    mark_kept(identity)
    _ = _result_wakes.set({**_result_wakes.get(), identity: wake})
    return True


def request_kept_delivery(identity: StaffId) -> bool:
    """The sender starts delivery when it releases its own pause lock."""
    mark_kept(identity)
    if (os.getpid(), get_ident(), _pause_lock_path(identity)) not in _pause_locks.get():
        return start_kept_delivery(identity)
    return False


def clear_kept_mark(identity: StaffId) -> None:
    kept_marker(identity).unlink(missing_ok=True)


def kept_command(identity: StaffId) -> list[str]:
    return [sys.executable, str(Path(__file__).resolve().with_name("send.py")), "deliver-kept", identity]


def unread_command(identity: StaffId, previous: StaffId, host: str = "", restarted: str = "") -> list[str]:
    return [*kept_command(identity), "--unread", previous, *([host] if host else []),
            *(["--restarted", restarted] if restarted else [])]


def request_unread_delivery(identity: StaffId, previous: StaffId, host: str = "", restarted: str = "") -> None:
    _ = _start_release(unread_command(identity, previous, host, restarted))


def start_kept_delivery(identity: StaffId, *, timer: bool = False) -> bool:
    command = kept_command(identity)
    if timer:
        command.append("timer")
    return _start_release(command)


def wake_kept_at_turn_end(address: str) -> None:
    """Wake the native mailbox and the staff mailbox without delaying the hook for delivery."""
    from scripts.production import staff

    native = staff.StaffId(address)
    if kept_marker(native).exists():
        _ = start_kept_delivery(native)
    with suppress(OSError, staff.StaffUnreadable, staff.StaffRefused):
        row = staff.local_by_current_session(address.partition(":")[2])
        if row is not None and kept_marker(row.id).exists():
            _ = start_kept_delivery(row.id)


def mark_native_waiter(lock_id: StaffId, identity: StaffId) -> None:
    """A native mailbox can wait for the lock of its staff member."""
    folder = _director_release_marks(lock_id)
    _make_state_folder(_review_root().parent, folder)
    (folder / ("kept-" + quote(identity, safe=""))).touch()


def _director_release_marks(identity: StaffId) -> Path:
    return _pause_lock_path(identity).with_suffix(".releases")


@contextmanager
def director_release_lock(identity: StaffId, key: BatchRecipientKey, *, wake_on_unlock: bool) -> Generator[None]:
    """Publish the request before a waiting sender can take the next turn."""
    mark = _director_release_marks(identity) / key.value
    if wake_on_unlock:
        _make_state_folder(_review_root().parent, mark.parent)
        mark.touch()
    with pause_lock(identity, timeout=0):
        # The mark requests the lock. The timer handles retries after we take the lock.
        with suppress(OSError):
            mark.unlink(missing_ok=True)
        yield


# send.py supplies the release function for processes that deliver messages.
release_marked_group: Callable[[str], object] | None = None


def _release_before_sender(identity: StaffId, descriptor: int | None) -> None:
    """Give marked groups the first turn under the new holder's lock."""
    for mark in sorted(_director_release_marks(identity).glob(f"{DIRECTOR_BATCH_PREFIX}*")):
        session = mark.name.removeprefix(DIRECTOR_BATCH_PREFIX)
        if release_marked_group is not None:
            _ = release_marked_group(session)
        else:
            assert descriptor is not None
            if not os.path.samestat(os.fstat(descriptor), _pause_lock_path(identity).stat()):
                raise ValueError("the descriptor does not hold this conversation lock")
            send = Path(__file__).resolve().with_name("send.py")
            _ = subprocess.run([sys.executable, str(send), "release-director-batch", session, "--under-lock", identity],
                               stdin=descriptor, stdout=subprocess.DEVNULL, close_fds=True, check=True)


def release_under_lock(identity: StaffId, session: str, descriptor: int) -> None:
    """Verify the parent's lock and let the normal release reuse it."""
    path = _pause_lock_path(identity)
    if not os.path.samestat(os.fstat(descriptor), path.stat()):
        raise ValueError("the inherited lock belongs to another conversation")
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    token = _pause_locks.set(_pause_locks.get() | {(os.getpid(), get_ident(), path)})
    try:
        assert release_marked_group is not None
        _ = release_marked_group(session)
    finally:
        _pause_locks.reset(token)


def _after_pause_lock_release(identity: StaffId) -> None:
    """Start work that waited for this lock."""
    for mark in _director_release_marks(identity).glob(f"{DIRECTOR_BATCH_PREFIX}*"):
        with suppress(OSError, ValueError):
            key = BatchRecipientKey(mark.name)
            _ = _start_release(_release_command(key))
    wakes = _result_wakes.get().copy()
    if wake := wakes.pop(identity, None):
        _ = _result_wakes.set(wakes)
        _ = wake()
    elif kept_marker(identity).exists():
        _ = start_kept_delivery(identity)
    for mark in _director_release_marks(identity).glob("kept-*"):
        with suppress(OSError):
            mark.unlink()
            native = cast("StaffId", unquote(mark.name.removeprefix("kept-")))
            if kept_marker(native).exists():
                _ = start_kept_delivery(native)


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

    def owns_transfer(self, resume_key: str) -> bool:
        origin = PauseFiles.for_key(resume_key)
        return (origin is not None and origin.identity == self.identity
                and origin.continuation_key == self.continuation_key)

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

    def discard_accepted(self, *, directory: Path | None = None) -> None:
        if self.sealed_path.exists():
            finish_director_pause_transfers(self, time(), message_state_directory() if directory is None else directory)
            remaining = self.uncovered_messages()
            # Director groups have their own retry after finish_director_pause_transfers.
            if remaining:
                sections = 1 + remaining.count("\n" + RELEASED_AT)
                if not remaining.startswith(RELEASED_AT) or sections != remaining.count("\n<!-- review group "):
                    return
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

    def uncovered_messages(self) -> str:
        """Keep words that arrived after the recipient read the follow-up."""
        late = self.late_messages()
        if not late:
            return ""
        try:
            delivered = self.followup_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return late
        return late.removeprefix(delivered).lstrip("\n")

    def followup_pending(self, directory: Path) -> bool:
        return not continuation_accepted(self.followup_key, directory) and bool(self.late_messages())

    def delivery_complete(self, directory: Path) -> bool:
        return continuation_accepted(self.continuation_key, directory) and not self.followup_pending(directory)

    def followup(self) -> PauseFollowup | NoPauseFollowup:
        path = self.followup_path
        late = self.late_messages()
        if not late:
            if not self.path.exists() and path.exists():
                return PauseFollowup(path, self.followup_key)
            return NoPauseFollowup()
        write_text_atomic(path, late, new_file_mode=0o600)
        return PauseFollowup(path, self.followup_key)

    def reopen(self) -> None:
        self.sealed_path.unlink(missing_ok=True)


# This line ends a pause file that had no reader when its notice was saved. A later message makes a new notice.
PAUSE_FILE_REPORTED = "\n<!-- reported without a reader -->\n"


def open_pause_files() -> list[Path]:
    return sorted(_pause_root().glob("*.held.md"))


def pause_files_without_reader(members: StaffSnapshot) -> list[Path]:
    """List each open pause file that belongs to no staff member."""
    from scripts.production import staff

    owners: set[str] = set()
    for row in members.all_rows:
        owners.add(row.id)
        # An older pause file has the name of its resume key.
        if isinstance(row.paused, staff.Paused):
            owners.add(row.paused.resume_key(row.id))
        if isinstance(row.resume_pending, staff.ResumePending):
            owners.add(row.resume_pending.key)
    names = {hashlib.sha256(owner.encode()).hexdigest() + ".held.md" for owner in owners}
    return [path for path in open_pause_files() if path.name not in names]


def unreported_pause_messages(path: Path) -> tuple[str, str]:
    """Return the full contents and the part that no notice has reported."""
    contents = path.read_text(encoding="utf-8")
    return contents, contents.rpartition(PAUSE_FILE_REPORTED)[2]


def mark_pause_file_reported(path: Path, contents: str) -> None:
    lock = path.with_name(path.name.removesuffix(".held.md") + ".lock")
    with file_lock.exclusive_within(lock, 1) as result:
        # A busy or changed file keeps its state. The notice key prevents a second notice for the same contents.
        if result is file_lock.LockResult.ACQUIRED and path.read_text(encoding="utf-8") == contents:
            write_text_atomic(path, contents + PAUSE_FILE_REPORTED, new_file_mode=0o600)


@dataclass(frozen=True)
class DirectorPauseHold(PauseFiles):
    stage: PausedDirector | AwaitingContinuation | SealedContinuation

    def keep(self, messages: tuple[PauseHeldMessage, ...], at: float, *, batch_receipt: str = "") -> None:
        if messages:
            self.restore_legacy()
            _ = _file_once(self.path, tuple(replace(item.message, key=item.receipt) for item in messages),
                           _release_header(at), batch_receipt=batch_receipt)

    def continuation_notice(self) -> str:
        if not self.sealed_path.exists():
            self.restore_legacy()
            contents = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
            write_text_atomic(self.sealed_path, contents, new_file_mode=0o600)
        return f"{PAUSE_FILE_NOTICE}{self.sealed_path}."

    def keep_review(self, held: tuple[ReviewMessage, ...], at: float, *, batch_receipt: str = "") -> None:
        self.keep(pause_review_entries(held), at, batch_receipt=batch_receipt)


def pause_review_entries(held: tuple[ReviewMessage, ...]) -> tuple[PauseHeldMessage, ...]:
    occurrences: dict[str, int] = {}
    messages: list[PauseHeldMessage] = []
    for message in held:
        if message.once_per_key or message.message_id:
            messages.append(PauseHeldMessage.incoming(message))
            continue
        fields = _legacy_message_fields(message)
        del fields["message_id"]
        digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        occurrences[digest] = occurrences.get(digest, 0) + 1
        messages.append(PauseHeldMessage(message, f"pause-review:{digest}:{occurrences[digest]}"))
    return tuple(messages)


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
    return _continuation_accepted(read_message_keys(directory, require_readable=True), key)


def _continuation_accepted(keys: object, key: str) -> bool:
    if not isinstance(keys, MutableMapping):
        raise ValueError("the message receipt file is invalid")
    state = cast(MutableMapping[str, object], keys).get(key, {})
    if not isinstance(state, dict):
        raise ValueError(f"the message receipt for {key} is invalid")
    receipt = cast(dict[str, object], state)
    accepted, confirmed = receipt.get("once_accepted", False), receipt.get("once_confirmed", False)
    if not isinstance(accepted, bool) or not isinstance(confirmed, bool):
        raise ValueError(f"the message receipt for {key} is invalid")
    return accepted or confirmed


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


# The delivery adds these lines to the group text: a sender block, a Sent line and a receipt line.
DIRECTOR_BATCH_ENVELOPE = "\nSender native id: unavailable\nShown sender: send.py\n\nBatch receipt: " + "0" * 32


def director_batch_notice_bytes(messages: tuple[ReviewMessage, ...]) -> int:
    """Measure the full notice the director gets, with the delivery lines, in UTF-8 bytes."""
    stamp = sent_line(datetime.now(timezone.utc)) or "\nSent: 00:00 UTC"
    return len((director_batch_text(messages) + DIRECTOR_BATCH_ENVELOPE + stamp).encode("utf-8"))


def director_batch_fits(key: BatchRecipientKey, message: ReviewMessage) -> bool:
    with _locked(key.state_path):
        state = _read_state(key.state_path)
    return director_batch_notice_bytes((*state.messages, message)) <= director_batch_bytes()


def held_notice(count: int, path: Path, header: str) -> str:
    label = "message" if count == 1 else "messages"
    return f'{count} held {label} in {path}, under "{header}".'


def _key_marker(key: str) -> str:
    return f"\n<!-- review key {hashlib.sha256(key.encode()).hexdigest()} -->\n"


def _group_marker(receipt: str) -> str:
    return f"\n<!-- review group {hashlib.sha256(receipt.encode()).hexdigest()} -->\n"


def _file_once(target: Path, messages: tuple[ReviewMessage, ...], header: str, *, batch_receipt: str = "") -> list[str]:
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
    contents = existing
    if new:
        section_id = next(iter(new))[:12]
        section = f"{header} ({section_id})"
        entries = numbered_entries(tuple(new.values()))
        markers = "".join(f"\n<!-- review key {digest} -->\n" for digest in new)
        contents = existing + ("\n" if existing else "") + f"{section}\n{markers}\n{entries}\n"
        released[section] = len(new)
    if batch_receipt and (marker := _group_marker(batch_receipt)) not in existing:
        contents += marker
    if contents != existing:
        write_text_atomic(target, contents, new_file_mode=0o600)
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
        try:
            existing = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = ""
        # The marker names the reservation and its held entries: a retry reuses the section,
        # and a changed reservation gets a new section built from its saved entries.
        marker = _key_marker(batch.receipt + "\n" + "\n".join(sorted(item.message_id for item in held)))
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


def _timer_output(command: list[str], *, report_failure: bool) -> str | None:
    try:
        outcome = subprocess.run(_timer_command(command), stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=operation_deadline.remaining(2), check=False)
        if outcome.returncode == 0:
            return outcome.stdout
        if report_failure:
            print(f"producer batch timer: {outcome.stderr.strip()}", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as error:
        if report_failure:
            print(f"producer batch timer: {error}", file=sys.stderr)
    return None


def _run_timer(command: list[str], *, report_failure: bool = True) -> bool:
    return _timer_output(command, report_failure=report_failure) is not None


def _timer_active(unit: str) -> bool:
    return _run_timer(["systemctl", "--user", "is-active", "--quiet", f"{unit}.timer"], report_failure=False)


def _stop_timer(unit: str, *, known_active: bool = False) -> bool:
    if not known_active and not _timer_active(unit):
        return True
    return _run_timer(["systemctl", "--user", "stop", f"{unit}.timer"])


def _timer_prefix(key: BatchRecipientKey) -> str:
    digest = hashlib.sha256(key.value.encode()).hexdigest()[:24]
    return f"producer-batch-{digest}-"


def batch_retry_seconds() -> int:
    return conf.read("send").whole("director_batch_retry_seconds")


def release_state_wait_seconds() -> float:
    return conf.read("send").number("release_state_wait_seconds")


def _timer_invocation(invocation: list[str]) -> tuple[list[str], list[str]]:
    names = ("XDG_STATE_HOME", "CONF_DIR", "SHUTDOWN_STATE_DIR")
    environment = [f"{name}={os.environ[name]}" for name in names if name in os.environ]
    if sys.platform == "darwin":
        return ["ssh", "-o", "BatchMode=yes", "mac", shlex.join(["env", *environment, *invocation])], []
    return invocation, [f"--setenv={setting}" for setting in environment]


def release_inbox() -> Path:
    path = message_state_directory() / "releases"
    _make_state_folder(path.parent.parent, path)
    return path


def release_request(command: list[str]) -> tuple[Path, str]:
    payload = json.dumps(command[2:])
    name = hashlib.sha256(payload.encode()).hexdigest()
    return release_inbox() / (name + ".json"), payload


# The timer must check the machine lock before it loads Send. Both hosts have Perl.
# The winner passes the locked file to Send on standard input.
_TIMER_GATE = r"""
use Fcntl qw(:flock O_WRONLY O_NONBLOCK);
my ($root, $path, $request) = splice @ARGV, 0, 3;
use File::Temp qw(tempfile);
my ($out, $temp) = tempfile(DIR => $root);
print $out $request or die $!;
close $out or die $!;
rename $temp, $path or die $!;
if (sysopen my $wake, "$root/wake", O_WRONLY | O_NONBLOCK) {
    syswrite $wake, "x";
}
open STDIN, '>>', "$root/owner" or die $!;
flock STDIN, LOCK_EX | LOCK_NB or exit 0;
delete $ENV{CLAUDE_CONFIG_DIR};
exec @ARGV or die $!;
"""


def timer_gate(command: list[str]) -> list[str]:
    path, payload = release_request(command)
    perl = shutil.which("perl") or "/usr/bin/perl"
    return [perl, "-e", _TIMER_GATE, str(path.parent), str(path), payload, *command]


def _kept_timer_unit(identity: StaffId, deadline: float) -> str:
    return "message-kept-" + hashlib.sha256(f"{release_inbox()}:{identity}:{deadline}".encode()).hexdigest()[:32]


def kept_timer_active(identity: StaffId, deadline: float) -> bool:
    return _timer_active(_kept_timer_unit(identity, deadline))


def start_reply_timer_check() -> None:
    _ = _start_release([sys.executable, str(Path(__file__).resolve().with_name("send.py")), "check-reply-timers"])


def arm_kept_timer(identity: StaffId, deadline: float) -> bool:
    """Wake the release inbox once. The next result determines the next deadline."""
    command = [*kept_command(identity), "timer"]
    invocation, environment = _timer_invocation(timer_gate(command))
    unit = _kept_timer_unit(identity, deadline)
    return _run_timer(["systemd-run", "--user", "--collect", f"--unit={unit}",
                       f"--on-active={max(0.001, deadline - time()):.6f}s",
                       "--timer-property=AccuracySec=1ms", *environment, *invocation],
                      report_failure=False) or _timer_active(unit)


def wait_for_release_turn(key: BatchRecipientKey) -> bool:
    """Wait for one conversation at a time without the message lock."""
    identity = key.value
    if identity.startswith(DIRECTOR_BATCH_PREFIX):
        owner = director_batch_owner(key)
        if not isinstance(owner, NoDirectorBatchOwner):
            identity = owner
    path = _pause_lock_path(cast("StaffId", identity))
    _make_state_folder(_review_root().parent, path.parent)
    with file_lock.exclusive_within(path, operation_deadline.remaining(batch_retry_seconds())) as result:
        return result is file_lock.LockResult.ACQUIRED


def _has_release_timer(state: RecipientBatchState) -> bool:
    # The open batch timer can fire much later than the reservation retry.
    timers = (state.timer,) if state.reservations else (state.timer, state.open_timer)
    return any(isinstance(timer, ScheduledProducerTimer) and _timer_active(timer.unit) for timer in timers)


def renew_release_timer(key: BatchRecipientKey, unit: str = "") -> None:
    """Replace the service that owns the worker or restore a missing timer.

    A mailbox that send.py does not own gets no new timer.
    """
    from scripts.message import mailbox_guard

    with try_director_release_locks(), _locked(key.state_path):
        state = _read_state(key.state_path)
        if not (state.messages or state.reservations or _pause_transfer_needs_recovery(key, state)):
            return
        owner = state.director_owner
        try:
            mailbox_guard.require_old_mailbox(key.value, "" if isinstance(owner, NoDirectorBatchOwner) else owner)
        except mailbox_guard.MailboxNotOwned:
            return
        if not unit:
            scheduled = _schedule_pending(key, state, time())
            if not _has_release_timer(scheduled):
                raise TimeoutError(f"No timer can retry the release for {key.value}.")
            return
        for is_open, timer in ((False, state.timer), (True, state.open_timer)):
            if isinstance(timer, ScheduledProducerTimer) and timer.unit == unit:
                due = ProducerReleaseTime(max(timer.release.epoch, time() + batch_retry_seconds()))
                _ = _schedule(key, state, due, replace_active=True, for_open_batch=is_open)
                return


def enqueue_old_timer(key: BatchRecipientKey, unit: str) -> None:
    """A timer from an older checkout has no launch gate."""
    _ = _start_release([*_release_command(key), unit])


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def machine() -> str:
    return socket.gethostname().split(".")[0]


release_clock: Callable[[], datetime] = now
release_log_directory: Callable[[], Path] = message_state_directory
_lost_release_rows = 0


ReleaseWaitEntry = TypedDict("ReleaseWaitEntry", {
    "time": str, "machine": str, "from": str, "to": str, "key": None, "summary": str,
    "text": str, "outcome": Literal["pending", "measured"], "batch_receipt": str | None,
    "detail": str, "worker_pid": int, "next_retry": str | None, "wait_seconds": NotRequired[float],
    "try_seconds": NotRequired[float], "kept_ids": NotRequired[list[str]],
})


def log_release_wait(recipient: str, receipt: str | None, reason: str, deadline: float | None, *,
                     inbox_ns: int | None = None, summary: str = "",
                     failed_try: tuple[float, list[str]] | None = None) -> None:
    global _lost_release_rows
    # A busy message state lock can cause the wait. Append without taking that lock.
    at = release_clock()
    if deadline is not None and deadline <= at.timestamp():
        deadline = None
    entry: ReleaseWaitEntry = {
        "time": at.isoformat(), "machine": machine(), "from": "send.py", "to": recipient,
        "key": None, "summary": summary or ("Deferred batch" if receipt else "Release worker past lifetime"),
        "text": "", "outcome": "pending", "batch_receipt": receipt, "detail": reason, "worker_pid": os.getpid(),
        "next_retry": None if deadline is None else datetime.fromtimestamp(deadline, at.tzinfo).isoformat(),
    }
    if inbox_ns is not None:
        entry["summary"] = "Release inbox wait"
        entry["wait_seconds"] = max(0, system_time.time_ns() - inbox_ns) / 1_000_000_000
    if failed_try is not None:
        entry["try_seconds"], entry["kept_ids"] = round(failed_try[0], 3), failed_try[1]
    if failed_try is not None or entry["summary"] in ("Release inbox wait", "Release worker past lifetime"):
        entry["outcome"] = "measured"
    directory = release_log_directory()
    try:
        _make_state_folder(directory.parent, directory, mode=0o777)
        with (directory / "log.jsonl").open("a+b", buffering=0) as log:
            repeat_guard.write_jsonl_row(log.fileno(), entry)
    except OSError as error:
        _lost_release_rows += 1
        repeat_guard.warn(f"lost {_lost_release_rows} release rows in PID {os.getpid()}: {receipt or recipient}: {error}")


def log_failed_try(recipient: str, reason: str, seconds: float, kept_ids: list[str]) -> None:
    """A failed try can delay the message. The later delivery row cannot show the cause."""
    log_release_wait(recipient, None, reason, None, summary="Delivery try without an arrival", failed_try=(seconds, kept_ids))


def report_release_error(recipient: str, detail: str) -> None:
    log_release_wait(recipient, None, detail, None, summary="Release worker error")
    print(detail, file=sys.stderr)


def batches_without_timers() -> list[BatchRecipientKey]:
    """Read each atomic snapshot. One bad file must not hide the other groups."""
    waiting: list[BatchRecipientKey] = []
    for path in sorted(_batch_directory().glob("*.json")):
        try:
            key = BatchRecipientKey(path.stem)
            state = _read_state(path)
            if not (state.messages or state.reservations or _pause_transfer_needs_recovery(key, state)):
                continue
            for timer in (state.timer, state.open_timer):
                if (isinstance(timer, ScheduledProducerTimer) and matches_producer_timer(key, timer.unit)
                        and not timer.unit.startswith(_timer_prefix(key) + "worker-") and _timer_active(timer.unit)):
                    try:
                        renew_release_timer(key, timer.unit)
                    except DirectorReleaseLockBusy:
                        enqueue_old_timer(key, timer.unit)
            if not _has_release_timer(state):
                waiting.append(key)
        except BATCH_READ_ERRORS as error:
            report_release_error(path.stem, f"release scan: {path}: {error}")
    return waiting


def _launch_timer(unit: str, release: ProducerReleaseTime, invocation: list[str], *,
                  report_failure: bool = True, calendar: bool = False) -> bool:
    if invocation[2:3] == ["release-producer-batch"]:
        invocation = timer_gate(invocation)
    command, environment = _timer_invocation(invocation)
    delay = release.epoch - time()
    if calendar and delay > 0:
        due = datetime.fromtimestamp(release.epoch, timezone.utc)
        start = f"--on-calendar={due:%Y-%m-%d %H:%M:%S.%f} UTC"
    else:
        start = f"--on-active={max(0.001, delay):.6f}s"
    return _run_timer(["systemd-run", "--user", "--collect", f"--unit={unit}",
                       start, f"--on-unit-inactive={batch_retry_seconds()}s",
                       "--timer-property=AccuracySec=1ms", *environment, *command], report_failure=report_failure)


_timer_retry: ContextVar[Callable[[Path, str], None] | None] = ContextVar("timer_retry", default=None)


@contextmanager
def defer_timer_retries(save: Callable[[Path, str], None]) -> Generator[None]:
    """The worker delays its own retries so a failed timer cannot wake it repeatedly."""
    token = _timer_retry.set(save)
    try:
        yield
    finally:
        _timer_retry.reset(token)


def _timer_failure(key: BatchRecipientKey, detail: str, require_timer: bool) -> None:
    log_release_wait(key.value, None, detail, None, summary="Batch timer failure")
    if require_timer:
        raise DirectorTimerUnavailable()
    save = _timer_retry.get()
    if save is None:
        enqueue_old_timer(key, "")
    else:
        save(*release_request([*_release_command(key), ""]))


def _schedule(key: BatchRecipientKey, state: RecipientBatchState, release: ProducerReleaseTime, *,
              replace_active: bool = False, require_timer: bool = False,
              for_open_batch: bool = False) -> RecipientBatchState:
    timer = state.open_timer if for_open_batch else state.timer
    if (not replace_active and isinstance(timer, ScheduledProducerTimer)
            and timer.unit.startswith(_timer_prefix(key) + "worker-")
            and (timer.release == release or (not for_open_batch and (timer.release.epoch <= time()
                 or (state.ready or state.reservations) and timer.release.epoch <= release.epoch)))
            and _timer_active(timer.unit)):
        return state
    unit = _timer_prefix(key) + "worker-" + uuid4().hex
    if not _launch_timer(unit, release, [*_release_command(key), unit], calendar=for_open_batch):
        _timer_failure(key, f"Cannot start timer {unit}.", require_timer)
        return state
    new_timer = ScheduledProducerTimer(unit, release)
    scheduled = replace(state, open_timer=new_timer) if for_open_batch else replace(state, timer=new_timer)
    try:
        _write_state(key.state_path, scheduled)
    except OSError as error:
        print(f"producer batch timer: {error}", file=sys.stderr)
        _ = _stop_timer(unit)
        _timer_failure(key, f"Cannot save timer {unit}. {error}", require_timer)
        return state
    if isinstance(timer, ScheduledProducerTimer):
        _ = _stop_timer(timer.unit)
    return scheduled


def _snapshot_contains_transfer(contents: str, transfer: SavedBatchPauseTransfer) -> bool:
    if _group_marker(transfer.receipt) in "\n" + contents:
        return True
    # Older snapshots have only entry markers.
    return (not transfer.marked and bool(transfer.messages)
            and all(_key_marker(item.receipt) in contents for item in pause_review_entries(transfer.messages)))


def _pause_transfer_was_accepted(transfer: SavedBatchPauseTransfer, keys: object) -> bool:
    files = PauseFiles.for_key(transfer.resume_key)
    if files is None:
        raise ValueError("the group has an invalid continuation key")
    for key, path in ((files.continuation_key, files.sealed_path), (files.followup_key, files.followup_path)):
        if _continuation_accepted(keys, key) and _snapshot_contains_transfer(path.read_text(encoding="utf-8"), transfer):
            return True
    return False


def _director_pause_transfer_is_saved(transfer: SavedBatchPauseTransfer) -> bool:
    files = PauseFiles.for_key(transfer.resume_key)
    if files is None:
        raise ValueError("the director group has an invalid continuation key")
    sealed = files.followup_path if transfer.resume_key == files.followup_key else files.sealed_path
    for path in (files.path, sealed):
        try:
            contents = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        if _snapshot_contains_transfer(contents, transfer):
            return True
    return False


def _pause_transfer_needs_recovery(key: BatchRecipientKey, state: RecipientBatchState) -> bool:
    from scripts.production import staff

    if key.value.startswith(DIRECTOR_BATCH_PREFIX):
        return any(not _director_pause_transfer_is_saved(transfer) for transfer in state.paused)
    if not state.paused:
        return False
    resume_key = state.paused[0].resume_key
    files = PauseFiles.for_key(resume_key) or PauseFiles(staff.StaffId(key.value), resume_key)
    return not files.path.exists()


def _stop_completed_timer(key: BatchRecipientKey, state: RecipientBatchState, *,
                          unit: str | None = None) -> RecipientBatchState | None:
    if state.messages or state.reservations or _pause_transfer_needs_recovery(key, state):
        return None
    original = state
    timer_units = {timer.unit for timer in (state.timer, state.open_timer) if isinstance(timer, ScheduledProducerTimer)}
    if unit is not None and unit not in timer_units:
        _ = _stop_timer(unit)
    if isinstance(state.timer, ScheduledProducerTimer) and _stop_timer(state.timer.unit):
        state = replace(state, timer=NoScheduledProducerTimer.UNSCHEDULED)
    if isinstance(state.open_timer, ScheduledProducerTimer) and _stop_timer(state.open_timer.unit):
        state = replace(state, open_timer=NoScheduledProducerTimer.UNSCHEDULED)
    if state != original:
        _write_state(key.state_path, state)
    return state


def _schedule_pending(key: BatchRecipientKey, state: RecipientBatchState, at: float, *,
                      schedule: bool = True) -> RecipientBatchState:
    completed = _stop_completed_timer(key, state)
    if completed is not None:
        return completed
    if not schedule:
        return state
    if state.reservations:
        retry = at + batch_retry_seconds()
        release = _release_time(state)
        if isinstance(release, ProducerReleaseTime) and release.epoch > at:
            if state.wait is BatchWait.DIRECTOR:
                state = _schedule(key, state, release, for_open_batch=True)
            else:
                retry = min(retry, release.epoch)
        elapsed = (state.wait is not BatchWait.DIRECTOR and isinstance(state.timer, ScheduledProducerTimer)
                   and state.timer.release.epoch <= at)
        return _schedule(key, state, ProducerReleaseTime(retry), replace_active=elapsed)
    if state.ready or _pause_transfer_needs_recovery(key, state):
        return _schedule(key, state, ProducerReleaseTime(at))
    release = _release_time(state)
    if isinstance(release, ProducerReleaseTime):
        if isinstance(state.open_timer, ScheduledProducerTimer):
            return _schedule(key, state, release, for_open_batch=True)
        replace_elapsed = isinstance(state.timer, ScheduledProducerTimer) and state.timer.release.epoch < release.epoch
        return _schedule(key, state, release, replace_active=replace_elapsed)
    return state


def wake_release_owner(folder: Path) -> bool:
    """Only a running release worker reads the pipe."""
    try:
        with os.fdopen(os.open(folder / "wake", os.O_WRONLY | os.O_NONBLOCK), "wb") as wake:
            _ = wake.write(b"x")
        return True
    except OSError:
        return False


def request_notice_delivery(identity: StaffId) -> None:
    """Return only after the inbox owns the delivery request."""
    mark_kept(identity)
    _ = _start_release(kept_command(identity), require_request=True)


def _start_release(command: list[str], *, require_request: bool = False) -> bool:
    # The release runs in its own scope. In the caller's scope, a caller over its memory limit
    # stalls the release while it holds a conversation lock (rca 261215-1).
    from scripts.lib import process_stop

    saved = False
    try:
        with ExitStack() as resources:
            descriptor = subprocess.DEVNULL
            if command[2:3] in (["deliver-kept"], ["release-producer-batch"]):
                path, payload = release_request(command)
                write_text_atomic(path, payload)
                saved = True
                # The directory lock covers launch only. The child inherits the owner lock.
                launching = os.open(path.parent, os.O_RDONLY)
                _ = resources.callback(os.close, launching)
                try:
                    fcntl.flock(launching, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return wake_release_owner(path.parent)
                _ = wake_release_owner(path.parent)
            if command[2:3] in (["deliver-kept"], ["release-producer-batch"], ["check-reply-timers"]):
                lock_name = "reply-timer-check" if command[2] == "check-reply-timers" else "owner"
                owner = resources.enter_context((release_inbox() / lock_name).open("a"))
                try:
                    fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return saved
                descriptor = owner.fileno()
            environment = os.environ.copy()
            if descriptor != subprocess.DEVNULL:
                _ = environment.pop("CLAUDE_CONFIG_DIR", None)
            prefix = process_stop.own_scope_prefix()
            if prefix and command[2:3] in (["deliver-kept"], ["release-producer-batch"]):
                # Other requests can already depend on this lock. Confirm startup before the launcher exits.
                launch = [*command[:2], "release-worker", "start", *command[2:]]
            else:
                launch = [*prefix, *command]
            for attempt in range(2):
                try:
                    _ = subprocess.Popen(launch, stdin=descriptor, close_fds=True, env=environment,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    break
                except OSError as error:
                    if attempt or descriptor == subprocess.DEVNULL:
                        raise
                    report_release_error("release worker", f"Retrying the worker launch. {error}")
    except OSError as error:
        if require_request or command[4:5] == ["--unread"]:
            raise
        report_release_error("release worker", f"producer batch release: {error}")
        return False
    return saved


def director_retry_unit(identity: str = "") -> str:
    """Return the legacy unit that called the handoff."""
    if not identity:
        return f"director-group-scan-{sys.platform}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:24]
    return f"director-group-recovery-{sys.platform}-{digest}"


def retirement_journal_folder() -> Path:
    return Path(os.environ.get("SHUTDOWN_STATE_DIR", str(Path.home() / ".local/state/shutdown"))) / "retire-worktrees"


def recovery_files(folder: Path, pattern: str) -> list[Path]:
    try:
        return [path for path in folder.iterdir() if path.match(pattern)]
    except FileNotFoundError:
        return []


def arm_director_group_scan() -> None:
    scan = scan_director_batches()
    try:
        if not (scan.groups or scan.unreadable or scan.directory_error or recovery_files(retirement_journal_folder(), "*.json")):
            return
    except OSError as error:
        print(f"director group scan: {error}", file=sys.stderr)
    arm_director_group_retry()


def _active_scan_timers(prefix: str) -> set[str]:
    output = _timer_output(["systemctl", "--user", "show", "--property=Id,ActiveState", f"{prefix}*.timer"],
                           report_failure=False)
    if output is None:
        raise OSError("cannot read the director group retry timers")
    units = (dict(line.split("=", 1) for line in unit.splitlines() if "=" in line) for unit in output.split("\n\n"))
    return {unit["Id"].removesuffix(".timer") for unit in units if "Id" in unit and unit.get("ActiveState") == "active"}


def arm_director_group_retry() -> None:
    """Keep one scan timer. Its name changes with its command, so a new timer starts before the old one stops."""
    def start() -> None:
        if (not _run_timer(["systemd-run", "--user", "--collect", f"--unit={unit}", *timer], report_failure=False)
                and unit not in _active_scan_timers(prefix)):
            raise OSError("cannot start the group retry timer for the director scan")

    prefix = f"director-group-retry-{sys.platform}"
    shell = Path(__file__).resolve().parents[1] / "agents/director_group_recovery.sh"
    command, environment = _timer_invocation([str(shell), "--retry"])
    interval = batch_retry_seconds()
    timer = ["--on-active=30.000000s", f"--on-unit-active={interval}s", f"--on-unit-inactive={interval}s",
             f"--property=RuntimeMaxSec={2 * interval}s", "--timer-property=AccuracySec=1ms", *environment, *command]
    unit = f"{prefix}-{hashlib.sha256(json.dumps(timer).encode()).hexdigest()[:24]}"
    try:
        active = _active_scan_timers(prefix)
    except OSError:
        # Start the timer without the read. The unit name protects a timer that runs.
        active = set[str]()
    if unit not in active:
        start()
    others = active - {unit}
    for old in others:
        # An old timer that stays only repeats the scan. The next request tries the stop again.
        _ = _stop_timer(old, known_active=True)
    if others and unit not in _active_scan_timers(prefix):
        # A caller with another command stopped this timer at the same time. The last stop leaves one timer.
        start()


def migrate_director_group_retry(unit: str, identity: str = "") -> int:
    try:
        arm_director_group_retry()
        timer = f"{unit}.timer"
        state = (_timer_output(["systemctl", "--user", "show", "--property=ActiveState", timer],
                               report_failure=False) or "").strip()
        if state not in ("ActiveState=active", "ActiveState=inactive", "ActiveState=failed"):
            raise OSError("cannot check the old group retry timer")
        if state != "ActiveState=inactive" and not _run_timer(["systemctl", "--user", "stop", timer]):
            raise OSError("cannot stop the old group retry timer")
        return 0
    except OSError as error:
        print(f"director group for {identity or unit}: {error}", file=sys.stderr)
        return 1


def start_director_batch_release(identity: StaffId) -> None:
    try:
        arm_director_group_retry()
    finally:
        shutdown = Path(__file__).resolve().parents[1] / "agents/shutdown.py"
        _ = _start_release([sys.executable, str(shutdown), "_release-director-groups", identity])


def start_legacy_review_release(session: str, *, previous_session: str = "") -> None:
    send = Path(__file__).resolve().with_name("send.py")
    command = [sys.executable, str(send), "release-legacy-review", session]
    if previous_session:
        command.extend(("--previous-session", previous_session))
    _ = _start_release(command)


def release_after_unrecorded_clear(row: StaffRow, previous_session: str) -> None:
    """Release the hold with the session ID that the clear proved."""
    if isinstance(batch_wait(row.kind), BatchWait):
        command = _release_command(BatchRecipientKey(row.id))
        _ = _start_release([*command, "--previous-session", previous_session])
    else:
        start_legacy_review_release(row.current_session, previous_session=previous_session)


def record_user_prompt(key: BatchRecipientKey, at: float) -> None:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        ready = _ready(state, at)
        typed = at if isinstance(state.typed_at, NoTypedPrompt) else max(at, state.typed_at)
        state = replace(state, typed_at=typed, ready=ready)
        if state.messages and not ready and state.wait is not BatchWait.DIRECTOR:
            # A human prompt moves the timer. Keep the original promise for the sender's record.
            release = _release_time(state)
            assert isinstance(release, ProducerReleaseTime)
            notice = math.ceil(release.epoch / 60) * 60 + producer_batch_minutes() * 60
            state = replace(state, messages=tuple(
                replace(item, notice_at=notice) if 0 < item.notice_at < notice else item
                for item in state.messages))
        _write_state(path, state)
        if ready or state.reservations or _pause_transfer_needs_recovery(key, state):
            _ = _start_release(_release_command(key))
        else:
            _ = _schedule_pending(key, state, at)


def deliver_at_session_start(key: BatchRecipientKey, *, session: str = "", previous_session: str = "") -> None:
    path = key.state_path
    due = any(has_saved_review(hold) for hold in staff_legacy_review_keys(key.value, session, previous_session))
    try:
        with read_and_format_review(path):
            if path.exists():
                with _locked(path):
                    state = _read_state(path)
                    at = time()
                    _ = _schedule_pending(key, state, at)
                    due |= (_ready(state, at) or bool(state.reservations)
                            or _pause_transfer_needs_recovery(key, state))
    except ReviewFileError as error:
        report_review_error(error)
    if due:
        command = _release_command(key)
        if previous_session:
            command.extend(("--previous-session", previous_session))
        _ = _start_release(command)


def producer_timer_fired(key: BatchRecipientKey, unit: str) -> bool:
    """Check whether this timer still has a batch to release."""
    if not matches_producer_timer(key, unit):
        return False
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        timer = state.timer
        open_timer = state.open_timer
        is_open_timer = isinstance(open_timer, ScheduledProducerTimer) and open_timer.unit == unit
        is_retry_timer = isinstance(timer, ScheduledProducerTimer) and timer.unit == unit
        if not (is_open_timer or is_retry_timer) and any(
                isinstance(saved, ScheduledProducerTimer) and _timer_active(saved.unit) for saved in (timer, open_timer)):
            _ = _stop_timer(unit)
            return False
        if _stop_completed_timer(key, state, unit=unit) is not None:
            return False
        at = time()
        if is_open_timer:
            return True
        director = key.value.startswith(DIRECTOR_BATCH_PREFIX)
        if ((not director or not state.reservations)
                and not _pause_transfer_needs_recovery(key, state)):
            release = _release_time(state)
            if isinstance(release, ProducerReleaseTime) and release.epoch > at and not state.ready:
                if state.reservations:
                    release = ProducerReleaseTime(min(release.epoch, at + batch_retry_seconds()))
                _ = _schedule(key, state, release, replace_active=True)
                return not director
        if not is_retry_timer:
            _write_state(path, replace(state, timer=ScheduledProducerTimer(unit, ProducerReleaseTime(at))))
        return True


def matches_producer_timer(key: BatchRecipientKey, unit: str) -> bool:
    return re.fullmatch(re.escape(_timer_prefix(key)) + r"(?:worker-)?[0-9a-f]{32}", unit) is not None


def stop_producer_timer(unit: str) -> None:
    _ = _stop_timer(unit)


def producer_key_is_saved(key: BatchRecipientKey, message_key: str, text: str | None = None) -> bool:
    path = key.state_path
    if not path.exists():
        return False
    with _locked(path):
        return any(item.key == message_key and (text is None or item.text == text) for item in _read_state(path).saved)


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


def claim_missing_producer_reports(key: BatchRecipientKey) -> tuple[str, ...]:
    """The first message identifies the group before and after reservation."""
    path = key.state_path
    if not path.exists():
        return ()
    with _locked(path):
        record = _read_batch_record(path)
        state = _decode_state(path, record)
        groups = (state.messages, *(batch.messages for batch in state.reservations),
                  *(transfer.messages for transfer in state.paused))
        current = tuple(_identify_review_messages(path, group[:1])[0].message_id for group in groups if group)
        new = tuple(identity for identity in current if identity not in state.missing_producer_reports)
        if new:
            # Preserve the file format for legacy groups.
            record["missing_producer_reports"] = current
            write_text_atomic(path, json.dumps(record), new_file_mode=0o600)
        return new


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


def overdue_messages(key: BatchRecipientKey, at: float
                     ) -> tuple[RecipientBatchState, tuple[ReviewMessage, ...]]:
    """Read the atomic snapshot without waiting for the conversation lock."""
    state = _read_state(key.state_path)
    groups = (state.messages, *(batch.messages for batch in state.reservations))
    return state, tuple(item for group in groups for item in group if 0 < item.notice_at <= at)


def producer_batch_release_time(key: BatchRecipientKey) -> ProducerReleaseTime | NoReservedMessageBatch:
    with _locked(key.state_path):
        return _scheduled_release_time(_read_state(key.state_path))


def _scheduled_release_time(state: RecipientBatchState) -> ProducerReleaseTime | NoReservedMessageBatch:
    if state.ready and state.wait is not BatchWait.DIRECTOR and isinstance(state.timer, ScheduledProducerTimer):
        return state.timer.release
    release = _release_time(state)
    timer = state.open_timer if isinstance(state.open_timer, ScheduledProducerTimer) else state.timer
    if (state.wait is BatchWait.DIRECTOR and isinstance(release, ProducerReleaseTime)
            and isinstance(timer, ScheduledProducerTimer)):
        return ProducerReleaseTime(max(release.epoch, timer.release.epoch))
    return release


def keep_producer_message(key: BatchRecipientKey, message: ReviewMessage, *,
                          urgent: bool, replace_reserved_key: bool = False,
                          wait: BatchWait = BatchWait.GROUP,
                          generation: DirectorBatchGeneration | NoDirectorBatchGeneration = NoDirectorBatchGeneration.UNPROVED,
                          director_owner: StaffId | NoDirectorBatchOwner = NoDirectorBatchOwner.UNSAVED,
                          ) -> AlreadyKeptForReview | ProducerReleaseTime:
    # The guard imports this module.
    from scripts.message import mailbox_guard

    path = key.state_path
    with _locked(path):
        mailbox_guard.require_old_mailbox(key.value, "" if isinstance(director_owner, NoDirectorBatchOwner) else director_owner)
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
        if wait is BatchWait.DIRECTOR and director_batch_notice_bytes((*pending, message)) > director_batch_bytes():
            # Check the size under the same lock as the save, so two senders cannot overflow the group.
            raise DirectorGroupFull()
        updated = replace(state, messages=(*pending, message), ready=state.ready or urgent, wait=wait,
                          generation=generation, director_owner=director_owner)
        release = _release_time(updated)
        assert isinstance(release, ProducerReleaseTime)
        if wait is BatchWait.DIRECTOR:
            at = time()
            for_open_batch = bool(state.reservations) or isinstance(state.open_timer, ScheduledProducerTimer)
            release = ProducerReleaseTime(max(at, release.epoch))
            elapsed = isinstance(state.timer, ScheduledProducerTimer) and state.timer.release.epoch <= at
            scheduled = _schedule(key, state, release, require_timer=True, for_open_batch=for_open_batch,
                                  replace_active=elapsed and not for_open_batch)
        else:
            if urgent or state.reservations:
                retry = ProducerReleaseTime(message.sent + batch_retry_seconds())
                if urgent and isinstance(state.timer, ScheduledProducerTimer) and message.sent < state.timer.release.epoch < retry.epoch:
                    retry = state.timer.release
            elif updated.ready:
                retry = ProducerReleaseTime(message.sent)
            else:
                retry = release
            scheduled = _schedule(key, state, retry)
        updated = replace(updated, timer=scheduled.timer, open_timer=scheduled.open_timer)
        reported = _scheduled_release_time(updated)
        assert isinstance(reported, ProducerReleaseTime)
        release_by = math.ceil(reported.epoch / 60) * 60
        minutes = (conf.read("send").number("session_batch_minutes") if wait is BatchWait.DIRECTOR
                   else producer_batch_minutes())
        promised = replace(message, release_by=release_by, notice_at=release_by + minutes * 60)
        _write_state(path, replace(updated, messages=(*pending, promised)))
        return reported


def reservation_snapshot(key: BatchRecipientKey) -> RecipientBatchState:
    """Read the atomic snapshot without waiting for the busy owner."""
    return _read_state(key.state_path)


def reserved_batch(key: BatchRecipientKey) -> ReservedMessageBatch | NoReservedMessageBatch:
    with _locked(key.state_path):
        reservations = _read_state(key.state_path).reservations
        return reservations[0] if reservations else NoReservedMessageBatch.EMPTY


def reserved_batch_path(group_id: str) -> Path | None:
    """Find the reservation in a batch or a legacy hold."""
    read_error: Exception | None = None
    batches = _batch_directory()
    # Only the batch directory can contain a director reservation.
    for directory in (batches, _legacy_hold_directory()):
        try:
            paths = list(directory.iterdir())
        except FileNotFoundError:
            continue
        except OSError as error:
            if directory == batches:
                read_error = error
            continue
        for path in paths:
            if path.suffix != ".json":
                continue
            try:
                if any(release.get("id") == group_id for release in _reservation_records(_read_batch_record(path))):
                    return path
            except BATCH_READ_ERRORS as error:
                if directory == batches:
                    read_error = error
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


class DirectorBatchScanIncomplete(OSError):
    """The scan cannot prove the order or completion of saved groups."""


@dataclass(frozen=True)
class DirectorBatchScan:
    groups: dict[str, StaffId | NoDirectorBatchOwner]
    unreadable: tuple[Path, ...] = ()
    directory_error: OSError | None = None

    def require_complete(self) -> None:
        if self.directory_error is not None:
            raise DirectorBatchScanIncomplete(str(self.directory_error)) from self.directory_error
        if self.unreadable:
            raise DirectorBatchScanIncomplete(f"cannot read director group {self.unreadable[0]}")

    def conversations_for(self, identity: StaffId, current: str = "") -> tuple[str, ...]:
        return tuple(session for session, owner in self.groups.items()
                     if owner == identity or (session == current and isinstance(owner, NoDirectorBatchOwner)))


def scan_director_batches() -> DirectorBatchScan:
    try:
        paths = sorted(_batch_directory().iterdir())
    except FileNotFoundError:
        return DirectorBatchScan({})
    except OSError as error:
        return DirectorBatchScan({}, directory_error=error)
    groups: list[tuple[float, str, StaffId | NoDirectorBatchOwner]] = []
    unreadable: list[Path] = []
    for path in paths:
        if not path.name.startswith(DIRECTOR_BATCH_PREFIX) or path.suffix != ".json":
            continue
        try:
            state = _read_state(path)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            unreadable.append(path)
            continue
        if state.saved:
            groups.append((min(item.sent for item in state.saved),
                           path.stem.removeprefix(DIRECTOR_BATCH_PREFIX), state.director_owner))
    return DirectorBatchScan({session: owner for _, session, owner in sorted(groups)}, tuple(unreadable))


def director_batch_needs_retry(session: str) -> bool:
    path = BatchRecipientKey.director(session).state_path
    try:
        return bool(_read_state(path).saved)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return True


def first_batch_relays(directory: Path) -> dict[str, dict[str, str]]:
    """Count the earliest relay confirmation for each batch across all timing files."""
    first: dict[str, dict[str, str]] = {}
    for path in (directory / "batch-events.jsonl", *(directory / "batch-events").glob("*.json*")):
        with suppress(FileNotFoundError), path.open("rb") as rows:
            for line in rows:
                try:
                    value = cast(object, json.loads(line))
                except ValueError:
                    continue
                if not isinstance(value, dict):
                    continue
                row = cast(dict[str, object], value)
                if row.get("event") != "relay":
                    continue
                key = row.get("key")
                timestamp = row.get("time")
                if not isinstance(key, str) or not key or not isinstance(timestamp, str):
                    continue
                if key not in first or timestamp < first[key]["time"]:
                    first[key] = cast(dict[str, str], row)
    return first


def batch_event(directory: Path, key: str, event: str, recipient: str, *,
                entry_id: str = "", replaces: str = "") -> None:
    """Save timing evidence independently of the message log and delivery decisions."""
    from scripts.message import postmaster, repeat_guard

    row = {"key": key, "event": event, "time": datetime.fromtimestamp(time(), timezone.utc).isoformat(), "to": recipient}
    if replaces:
        row["replaces"] = replaces
    if entry_id:
        row["entry_id"] = entry_id
    journal = directory / "batch-events.jsonl"
    archive = directory / "batch-events"
    try:
        today = datetime.now(timezone.utc).date()
        with suppress(FileNotFoundError):
            if datetime.fromtimestamp(journal.stat().st_mtime, timezone.utc).date() < today:
                with journal.open("rb") as previous:
                    fcntl.flock(previous, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    info = os.fstat(previous.fileno())
                    if os.path.samestat(info, journal.stat()) and datetime.fromtimestamp(info.st_mtime, timezone.utc).date() < today:
                        archive.mkdir(parents=True, exist_ok=True)
                        _ = journal.rename(archive / (uuid4().hex + ".jsonl"))
                postmaster.prune_batch_events(directory)
        directory.mkdir(parents=True, exist_ok=True)
        with journal.open("a+b", buffering=0) as current:
            # A rotation can move the open file before this writer takes the shared lock.
            fcntl.flock(current, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(current.fileno()), journal.stat()):
                raise OSError("The batch journal changed during rotation")
            repeat_guard.write_jsonl_row(current.fileno(), row)
    except OSError as error:
        path = archive / (uuid4().hex + ".json")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, json.dumps(row), new_file_mode=0o600)
        except OSError as failure:
            repeat_guard.warn(f"batch accounting lost {row!r}: {error}, {failure}")
        else:
            postmaster.prune_batch_events(directory)
            repeat_guard.warn(f"batch accounting saved {key} {event} in {path}: {error}")


def reserve_producer_batch(key: BatchRecipientKey, at: float, *,
                           urgent_id: str = "", force: bool = False, schedule: bool = True,
                           attempted: Collection[str] = (),
                           ) -> ReservedMessageBatch | NoReservedMessageBatch:
    """Reserve a batch while the caller holds the pause lock."""
    path = key.state_path
    if not path.exists():
        return NoReservedMessageBatch.EMPTY
    with _locked(path):
        state = _read_state(path)
        reserved = next((batch for batch in state.reservations if batch.receipt not in attempted), None)
        if reserved is not None:
            if schedule:
                _ = _schedule_pending(key, state, at)
            return reserved
        if not state.messages or not (force or _ready(state, at)):
            if not attempted:
                _ = _schedule_pending(key, state, at, schedule=schedule)
            return NoReservedMessageBatch.EMPTY
        urgent_id = urgent_id or next((item.message_id for item in reversed(state.messages)
                                       if item.text.startswith(URGENT_PREFIX)), "")
        if schedule:
            state = _schedule(key, state, ProducerReleaseTime(at + batch_retry_seconds()))
        batch = ReservedMessageBatch(uuid4().hex, state.messages, urgent_id)
        open_timer = state.open_timer
        _write_state(path, replace(state, messages=(), reservations=(*state.reservations, batch), ready=False,
                                   open_timer=NoScheduledProducerTimer.UNSCHEDULED))
        batch_event(message_state_directory(), batch.receipt, "release", key.value)
        if isinstance(open_timer, ScheduledProducerTimer):
            _ = _stop_timer(open_timer.unit)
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
        if not urgent_id or state.reservations != (batch,):
            return batch
        replaced_keys = {item.key for item in state.messages if item.key}
        remaining = tuple(item for item in batch.messages if item.key not in replaced_keys)
        replacement = ReservedMessageBatch(uuid4().hex, (*remaining, *state.messages), urgent_id)
        _write_state(path, replace(state, messages=(), reservations=(replacement,), ready=False))
        batch_event(message_state_directory(), replacement.receipt, "release", key.value, replaces=batch.receipt)
        return replacement


class BatchSettlement(Enum):
    ACCEPTED = "the batch has an acceptance receipt"
    RETRY = "the batch remains reserved"
    INCOMPLETE = "the receipt check could not finish"
    STALLED = "the relay could not start a receipt check"
    REFUSED = "the group waits for the recipient to accept a delivery"
    PROGRESS = "the relay submitted another copy"
    UNCERTAIN = "the batch may have reached the recipient"
    UNDELIVERABLE = "the batch is saved without a recipient"


def uncertain_batch_log(path: Path) -> Path:
    """Name the audit file of batches that may have reached the recipient."""
    return path.with_name(path.stem + ".uncertain.jsonl")


def _record_uncertain_batch(path: Path, batch: ReservedMessageBatch, at: float) -> None:
    with uncertain_batch_log(path).open("a", encoding="utf-8") as log:
        _ = log.write(json.dumps({"at": at, **asdict(batch)}) + "\n")


def settle_producer_batch(key: BatchRecipientKey, batch: ReservedMessageBatch, at: float,
                          settlement: BatchSettlement, *, schedule: bool = True,
                          after_archive: Callable[[], None] | None = None) -> None:
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if any(transfer.receipt == batch.receipt for transfer in state.paused):
            _ = _schedule_pending(key, state, at, schedule=schedule)
            return
        if batch not in state.reservations:
            raise ValueError("the producer batch reservation changed")
        if settlement is BatchSettlement.UNCERTAIN:
            if not batch.archived:
                _record_uncertain_batch(path, batch, at)
                if after_archive is not None:
                    # A retry must resume notification without another release or archive entry.
                    pending = replace(state, reservations=tuple(
                        replace(item, archived=True) if item == batch else item for item in state.reservations))
                    _write_state(path, pending)
            if after_archive is not None:
                after_archive()
        if settlement in (BatchSettlement.STALLED, BatchSettlement.REFUSED, BatchSettlement.PROGRESS, BatchSettlement.INCOMPLETE):
            stalls = batch.stalls + 1 if settlement is BatchSettlement.STALLED else 0
            started = None
            if settlement is BatchSettlement.INCOMPLETE:
                started = batch.scan_started if batch.scan_started is not None else at
                stalls = batch.stalls
            updated = replace(batch, stalls=stalls, refused=settlement is BatchSettlement.REFUSED, scan_started=started)
            if stalls != batch.stalls or updated.refused != batch.refused or started != batch.scan_started:
                state = replace(state, reservations=tuple(updated if item == batch else item for item in state.reservations))
                _write_state(path, state)
        elif settlement is not BatchSettlement.RETRY:
            state = replace(state, reservations=tuple(item for item in state.reservations if item != batch))
            _write_state(path, state)
        _ = _schedule_pending(key, state, at, schedule=schedule)


def transfer_batch_to_pause(key: BatchRecipientKey, batch: ReservedMessageBatch, hold: DirectorPauseHold, at: float) -> None:
    """Save the transfer before the pause file can expose the messages."""
    path = key.state_path
    with _locked(path):
        state = _read_state(path)
        if not any(transfer.receipt == batch.receipt for transfer in state.paused):
            resume_key = hold.followup_key if hold.sealed_path.exists() else hold.continuation_key
            transfer = SavedBatchPauseTransfer(batch.receipt, resume_key, batch.messages, batch.urgent_id, marked=True)
            _write_state(path, replace(state, paused=(*state.paused, transfer),
                                       reservations=tuple(item for item in state.reservations if item.id != batch.id)))
        hold.keep_review(batch.messages, at, batch_receipt=batch.receipt)


def complete_pause_transfers(files: PauseFiles, resume_key: str, at: float, directory: Path) -> None:
    """Complete saved transfers before the continuation reads the pause file."""
    if resume_key == files.followup_key and files.followup_path.exists():
        return
    hold = DirectorPauseHold(files.identity, files.continuation_key, SealedContinuation())
    keys = read_message_keys(directory, require_readable=True)
    legacy, unreadable = legacy_pause_transfers(files)
    transfers = [transfer for saved in legacy.values() for transfer in saved]
    for key in (BatchRecipientKey(files.identity), *pause_director_batch_keys(files.identity)):
        path = key.state_path
        if path.exists():
            with _locked(path):
                transfers.extend(_read_state(path).paused)
    for transfer in sorted(transfers, key=lambda entry: min(item.sent for item in entry.messages)):
        if (files.owns_transfer(transfer.resume_key)
                and (transfer.resume_key == resume_key or resume_key == files.followup_key)
                and not _pause_transfer_was_accepted(transfer, keys)):
            hold.keep_review(transfer.messages, at, batch_receipt=transfer.receipt)
    if unreadable:
        hold.restore_legacy()
        try:
            report = hold.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            report = ""
        notes = [f"Could not read the legacy review hold {str(path)!r}." for path in unreadable]
        existing = set(report.splitlines())
        missing = [note for note in notes if note not in existing]
        if missing:
            write_text_atomic(hold.path, report + ("\n" if report else "") + "\n".join(missing) + "\n",
                              new_file_mode=0o600)


def legacy_pause_transfers(files: PauseFiles
                           ) -> tuple[dict[LegacyReviewHoldKey, tuple[SavedBatchPauseTransfer, ...]], list[Path]]:
    """Find transfers owned by this pause, including holds named for former sessions."""
    transfers: dict[LegacyReviewHoldKey, tuple[SavedBatchPauseTransfer, ...]] = {}
    unreadable: list[Path] = []
    for path in sorted(_legacy_hold_directory().glob("*.json")):
        if path.stem.startswith("."):
            continue
        try:
            with read_and_format_review(path):
                saved = tuple(transfer for transfer in _read_state(path).paused if files.owns_transfer(transfer.resume_key))
        except ReviewFileError as error:
            report_review_error(error)
            unreadable.append(error.path)
            continue
        if saved:
            transfers[LegacyReviewHoldKey(path.stem)] = saved
    return transfers, unreadable


def pause_director_batch_keys(identity: StaffId) -> tuple[BatchRecipientKey, ...]:
    scan = scan_director_batches()
    scan.require_complete()
    return tuple(BatchRecipientKey.director(session) for session in scan.conversations_for(identity))


def recover_batch_pause_transfer(key: BatchRecipientKey, hold: DirectorPauseHold | NoDirectorPause, at: float,
                                 directory: Path, *, pending_resume: str = "") -> bool:
    """Recover a transfer under the caller's pause lock."""
    path = key.state_path
    if not path.exists():
        return False
    with _locked(path):
        state = _read_state(path)
        if not state.paused:
            return False
        if isinstance(hold, DirectorPauseHold):
            if not _pause_transfer_needs_recovery(key, state):
                return False
            resume_key = hold.followup_key if hold.sealed_path.exists() else hold.continuation_key
            valid_keys = (hold.continuation_key, hold.followup_key)
            transfers = tuple(item if item.resume_key in valid_keys else replace(item, resume_key=resume_key)
                              for item in state.paused)
            if transfers != state.paused:
                _write_state(path, replace(state, paused=transfers))
            for transfer in transfers:
                hold.keep_review(transfer.messages, at, batch_receipt=transfer.receipt)
        elif not state.reservations:
            transfer, *remaining = state.paused
            if key.value.startswith(DIRECTOR_BATCH_PREFIX):
                files = PauseFiles.for_key(transfer.resume_key)
                if (files is not None and files.continuation_key == pending_resume
                        and not continuation_accepted(files.followup_key, directory)
                        and _director_pause_transfer_is_saved(transfer)):
                    return True
            elif not _pause_transfer_needs_recovery(key, state):
                return False
            batch = ReservedMessageBatch(transfer.receipt.removeprefix("producer-batch:"),
                                         transfer.messages, transfer.urgent_id)
            _write_state(path, replace(state, reservations=(batch,), paused=tuple(remaining)))
    return False


def producer_batch_waits_for_resume(key: BatchRecipientKey, batch: ReservedMessageBatch) -> bool:
    with _locked(key.state_path):
        return any(transfer.receipt == batch.receipt for transfer in _read_state(key.state_path).paused)


def _record_resumed_queue(files: PauseFiles, directory: Path) -> None:
    """Count only queue entries present in an accepted snapshot."""
    with lock_message_state(directory):
        keys = cast(MutableMapping[str, _ReleaseKeyState], read_message_keys(directory, require_readable=True))
        state = keys.get(files.continuation_key)
        if not state or not (batches := state.get("paused_batches")):
            return
        remaining = set(batches)
        receipts = state.get("paused_receipts", {})
        for key, path in ((files.continuation_key, files.sealed_path), (files.followup_key, files.followup_path)):
            if remaining and _continuation_accepted(keys, key):
                contents = path.read_text(encoding="utf-8")
                for batch in sorted(remaining):
                    if _key_marker(receipts.get(batch, _pause_once_key(batch))) in contents:
                        batch_event(directory, batch, "resume", f"staff:{files.identity}")
                        remaining.remove(batch)
                        _ = receipts.pop(batch, None)
        if len(remaining) != len(batches):
            state["paused_batches"] = sorted(remaining)
            write_message_keys(directory, keys)


def finish_director_pause_transfers(files: PauseFiles, at: float, directory: Path) -> None:
    """Account for director groups before the caller under the pause lock removes the open file."""
    try:
        _record_resumed_queue(files, directory)
    except (OSError, ValueError) as error:
        print(f"batch accounting for {files.continuation_key}: {error}", file=sys.stderr)
    for key in pause_director_batch_keys(files.identity):
        record_resumed_producer_batches(key, at, directory, schedule=False, completed_pause=files)


def record_resumed_producer_batches(key: BatchRecipientKey, at: float, directory: Path, *, schedule: bool = True,
                                   completed_pause: PauseFiles | None = None, pause: PauseFiles | None = None) -> None:
    path = key.state_path
    if not path.exists():
        return
    with _locked(path):
        state = _read_state(path)
        if not state.paused:
            return
        keys = read_message_keys(directory, require_readable=True)
        pending: list[SavedBatchPauseTransfer] = []
        reservations = state.reservations
        recipient = review_batch_recipient(key) if pause is None else pause.identity
        for transfer in state.paused:
            if pause is not None and not pause.owns_transfer(transfer.resume_key):
                pending.append(transfer)
                continue
            reservations = tuple(batch for batch in reservations if batch.receipt != transfer.receipt)
            if _pause_transfer_was_accepted(transfer, keys):
                record_released_acceptances(transfer.messages, f"staff:{recipient}", at, directory=directory,
                                            require_readable=True)
                batch_event(directory, transfer.receipt, "resume", f"staff:{recipient}")
            else:
                pending.append(transfer)
        if completed_pause is not None and any(completed_pause.owns_transfer(item.resume_key) for item in pending):
            if not _continuation_accepted(keys, completed_pause.continuation_key):
                raise ValueError("the director continuation has no receipt")
            arm_director_group_retry()
            if not reservations and completed_pause.owns_transfer(pending[0].resume_key):
                transfer = pending.pop(0)
                reservations = (ReservedMessageBatch(transfer.receipt.removeprefix("producer-batch:"),
                                                     transfer.messages, transfer.urgent_id),)
        if reservations != state.reservations or len(pending) != len(state.paused):
            state = replace(state, reservations=reservations, paused=tuple(pending))
            _write_state(path, state)
            _ = _schedule_pending(key, state, at, schedule=schedule)
