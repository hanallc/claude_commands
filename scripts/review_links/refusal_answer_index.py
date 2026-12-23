"""Index pending Studio answers to refusal questions by source path."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, file_lock
from scripts.production import change_review, change_routing, delivery_state, issues, record_store

FOLDER = ".refusal-answer-deliveries"
REPAIRS = ".refusal-answer-index-repairs"
SCANNED = ".refusal-answer-index-v5-scanned"
SOURCE_PATTERN = "question-*-refusal-*.md"
CLOSEOUT_PREFIX = ".review-link-closeout-alert-"


class RefusalAnswerState(StrEnum):
    SENDING = "sending"
    FAILED = "failed"


@dataclass(frozen=True)
class RefusalAnswerSending:
    """A saved answer with an active Studio delivery."""


@dataclass(frozen=True)
class RefusalAnswerFailed:
    """A saved answer with an error available for the indexed revision."""

    reference: str


type RefusalAnswerDelivery = RefusalAnswerSending | RefusalAnswerFailed


@dataclass(frozen=True)
class RefusalAnswerIndexEntry:
    path: Path
    revision: str
    closeout_revision: str
    state: RefusalAnswerState

    def failure_reference(self) -> str:
        version = hashlib.sha256(f"{self.revision}/{self.closeout_revision}".encode()).hexdigest()
        return f"{self.path.parent.name}/{self.path.name}/{version}"


@dataclass(frozen=True)
class NoIndexEntryRequired:
    revision: str


type ExaminedDelivery = RefusalAnswerIndexEntry | NoIndexEntryRequired


def _delivery_id(path: Path) -> str:
    return path.name.removeprefix(change_routing.DELIVERY_PREFIX)


def closeout_path(path: Path) -> Path:
    return path.with_name(CLOSEOUT_PREFIX + _delivery_id(path) + ".json")


def delivery_path(closeout: Path) -> Path:
    name = closeout.name.removeprefix(CLOSEOUT_PREFIX).removesuffix(".json")
    return closeout.with_name(change_routing.DELIVERY_PREFIX + name)


def _bucket(root: Path, question: Path) -> Path:
    key = hashlib.sha256(str(question.resolve()).encode()).hexdigest()
    return root / FOLDER / key


def _entry(path: Path, question: Path) -> Path:
    return _bucket(path.parent, question) / _delivery_id(path)


def _revision(path: Path) -> str:
    info = path.stat()
    return f"{info.st_dev:x}:{info.st_ino:x}:{info.st_size:x}:{info.st_mtime_ns:x}:{info.st_ctime_ns:x}"


def _revision_or_absent(path: Path) -> str:
    try:
        return _revision(path)
    except FileNotFoundError:
        return "absent"


def _delivery_state(path: Path, attempt: str, revision: str, question: Path, row: str) -> RefusalAnswerState:
    if revision != "absent":
        failure = delivery_state.decode_delivery_failure(delivery_state.read_fields(path))
        if isinstance(failure, delivery_state.FailedDelivery) and failure.attempt == attempt:
            if failure.row != row or failure.review_list.resolve() != question.resolve():
                raise ValueError("The failure names a different refusal answer.")
            return RefusalAnswerState.FAILED
    return RefusalAnswerState.SENDING


def question_path(path: Path) -> bool:
    return path.match(SOURCE_PATTERN) or (path.parent.name == "list" and re.fullmatch(r"L[1-9][0-9]*[.]md", path.name) is not None)


def _prepare_entry(path: Path) -> ExaminedDelivery:
    try:
        revision = _revision(path)
        fields = delivery_state.read_fields(path)
    except FileNotFoundError:
        return NoIndexEntryRequired("absent")
    match fields.get("user_answer"):
        case {"kind": "answer", "source": str(source), "studio_delivery_row": str(row)}:
            question = Path(source)
        case _:
            return NoIndexEntryRequired(revision)
    if not question_path(question) or change_routing.delivery_path(path.parent, question, row) != path:
        return NoIndexEntryRequired(revision)
    intent = delivery_state.decode_slot(fields.get("verdict"), "verdict", require_attempt=True)
    if not isinstance(intent, delivery_state.DeliveryIntent):
        return NoIndexEntryRequired(revision)
    closeout = closeout_path(path)
    closeout_revision = _revision_or_absent(closeout)
    state = _delivery_state(closeout, intent.attempt, closeout_revision, question, row)
    return RefusalAnswerIndexEntry(_entry(path, question), revision, closeout_revision, state)


def _write_entry(entry: RefusalAnswerIndexEntry) -> None:
    atomic_file.write_text_atomic(
        entry.path, json.dumps([5, entry.revision, entry.closeout_revision, entry.state],
                               separators=(",", ":")) + "\n", new_file_mode=0o600)
    atomic_file.sync_folder(entry.path.parent.parent)
    atomic_file.sync_folder(entry.path.parent.parent.parent)


def _reconcile(path: Path, *, previous_entry: Path | None = None, clear_receipt: bool = False) -> ExaminedDelivery:
    entry = _prepare_entry(path)
    if isinstance(entry, NoIndexEntryRequired) and previous_entry is None and not clear_receipt:
        return entry
    # Read the source files before taking the lock. Check their revisions again before writing.
    with change_review.review_delivery_lock(path.parent, wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            raise OSError("A delivery write is in progress.")
        if entry.revision != _revision_or_absent(path):
            raise ValueError("The refusal answer delivery changed during indexing.")
        if isinstance(entry, RefusalAnswerIndexEntry):
            if entry.closeout_revision != _revision_or_absent(closeout_path(path)):
                raise ValueError("The refusal answer closeout changed during indexing.")
            _write_entry(entry)
            if previous_entry == entry.path:
                previous_entry = None
        if previous_entry is not None:
            previous_entry.unlink(missing_ok=True)
        if clear_receipt:
            _repair_receipt(path).unlink(missing_ok=True)
    return entry


def _repair_receipt(path: Path) -> Path:
    return path.parent / REPAIRS / path.name


def _queue_repair(path: Path) -> bool:
    try:
        _ = atomic_file.create_text_atomic(_repair_receipt(path), "")
        atomic_file.sync_folder(path.parent)
    except OSError as error:
        print(f"review-links refusal answer index repair {path.name}: {error}", file=sys.stderr)
        try:
            (path.parent / SCANNED).unlink(missing_ok=True)
        except OSError as failure:
            print(f"review-links refusal answer index state: {failure}", file=sys.stderr)
        return False
    return True


@contextmanager
def track(path: Path, question: Path) -> Generator[None]:
    """Keep the index repair pending until the canonical write is reflected."""
    _ = _queue_repair(path)
    try:
        yield
    finally:
        try:
            _ = _reconcile(path, previous_entry=_entry(path, question), clear_receipt=True)
        except (OSError, ValueError, RecursionError) as error:
            print(f"review-links refusal answer index {path.name}: {error}", file=sys.stderr)


class RefusalAnswerIndexMaintenance:
    """Reconcile restored files and retry failed index writes outside requests."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self._examined: dict[Path, ExaminedDelivery] = {}

    def upgrade(self) -> None:
        """Reconcile deliveries before the server reports a complete count."""
        (self.root / SCANNED).unlink(missing_ok=True)
        self._refresh("migration")

    def _discover_deliveries(self, operation: str, stopping: Callable[[], bool]) -> bool:
        examined: dict[Path, ExaminedDelivery] = {}
        recorded = True
        for path in issues.source_paths(self.root, change_routing.DELIVERY_PREFIX + "*", sources=[]):
            if stopping():
                return False
            try:
                if _repair_receipt(path).is_file():
                    continue
                revision = _revision_or_absent(path)
                if revision == "absent":
                    continue
                previous = self._examined.get(path)
                if (previous is not None and previous.revision == revision
                        and (isinstance(previous, NoIndexEntryRequired) or previous.path.is_file())):
                    examined[path] = previous
                else:
                    examined[path] = _reconcile(path)
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links refusal answer index {operation} {path.name}: {error}", file=sys.stderr)
                recorded = _queue_repair(path) and recorded
        self._examined = examined
        return recorded

    def _retry_writes(self, stopping: Callable[[], bool]) -> None:
        for receipt in issues.source_paths(self.root / REPAIRS, change_routing.DELIVERY_PREFIX + "*", sources=[]):
            if stopping():
                return
            path = self.root / receipt.name
            try:
                self._examined[path] = _reconcile(path, clear_receipt=True)
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links refusal answer index repair {receipt.name}: {error}", file=sys.stderr)

    def _repair_stale_entries(self, stopping: Callable[[], bool]) -> bool:
        recorded = True
        for entry in (self.root / FOLDER).glob("*/*"):
            if stopping():
                return False
            if not _entry_name(entry):
                continue
            path = self.root / (change_routing.DELIVERY_PREFIX + entry.name)
            try:
                _ = _checked_entry(path, entry)
            except (OSError, ValueError, RecursionError):
                if _repair_receipt(path).is_file():
                    continue
                try:
                    self._examined[path] = _reconcile(path, previous_entry=entry)
                except (OSError, ValueError, RecursionError) as error:
                    print(f"review-links refusal answer index repair {entry.name}: {error}", file=sys.stderr)
                    recorded = _queue_repair(path) and recorded
        return recorded

    def _refresh(self, operation: str, stopping: Callable[[], bool] = lambda: False) -> None:
        if stopping():
            return
        discovered = self._discover_deliveries(operation, stopping)
        if stopping():
            return
        repaired = self._repair_stale_entries(stopping)
        scanned = self.root / SCANNED
        if discovered and repaired and not stopping() and not scanned.is_file():
            _ = atomic_file.create_text_atomic(scanned, "")

    def folder_stamps(self) -> tuple[record_store.FileStamp, ...]:
        """Stamp the folders of the deliveries, the repair receipts and the index."""
        return tuple(record_store.file_stamp(folder) for folder in (self.root, self.root / REPAIRS, self.root / FOLDER))

    def maintain(self, *, stopping: Callable[[], bool] = lambda: False) -> bool:
        """Read only new, changed, or damaged records. Return False while work is left."""
        try:
            if not stopping():
                self._retry_writes(stopping)
                self._refresh("discovery", stopping)
            return not stopping() and complete(self.root, [])
        except OSError as error:
            print(f"review-links refusal answer index maintenance: {error}", file=sys.stderr)
            return False


def complete(root: Path, sources: list[Path]) -> bool:
    scanned, repairs = root / SCANNED, root / REPAIRS
    sources.extend((scanned, repairs))
    if not scanned.is_file():
        return False
    try:
        return not any(path.name.startswith(change_routing.DELIVERY_PREFIX) for path in repairs.iterdir())
    except FileNotFoundError:
        return True


def _entry_name(entry: Path) -> bool:
    return re.fullmatch(r"[a-f0-9]{64}", entry.name) is not None


def entries(root: Path, question: Path, sources: list[Path]) -> Iterator[Path]:
    """List index entries for one question."""
    return (entry for entry in issues.source_paths(_bucket(root, question), "*", sources=sources) if _entry_name(entry))


def _read_entry(entry: Path) -> RefusalAnswerIndexEntry:
    match cast(object, json.loads(entry.read_bytes())):
        case [5, str(revision), str(closeout), str(state)]:
            return RefusalAnswerIndexEntry(entry, revision, closeout, RefusalAnswerState(state))
        case _:
            raise ValueError(f"{entry}: invalid refusal answer entry")


def _checked_entry(path: Path, entry: Path) -> RefusalAnswerIndexEntry:
    indexed = _read_entry(entry)
    _check_revisions(indexed, path)
    return indexed


def _check_revisions(indexed: RefusalAnswerIndexEntry, path: Path) -> None:
    if indexed.revision != _revision(path) or indexed.closeout_revision != _revision_or_absent(closeout_path(path)):
        raise ValueError(f"{indexed.path}: refusal answer index needs repair")


def read_pending(root: Path, entry: Path, sources: list[Path]) -> RefusalAnswerDelivery:
    """Check the delivery and closeout revisions without reading either record."""
    path = root / (change_routing.DELIVERY_PREFIX + entry.name)
    closeout = closeout_path(path)
    sources.extend((path, closeout, entry))
    indexed = _checked_entry(path, entry)
    if indexed.state is RefusalAnswerState.FAILED:
        return RefusalAnswerFailed(indexed.failure_reference())
    return RefusalAnswerSending()


def failure_detail(root: Path, reference: str) -> str:
    """Read the error for one failed answer at the requested revision."""
    if not re.fullmatch(r"[a-f0-9]{64}/[a-f0-9]{64}/[a-f0-9]{64}", reference):
        raise FileNotFoundError("Invalid refusal answer reference.")
    bucket, delivery_id, _ = reference.split("/")
    path = root / (change_routing.DELIVERY_PREFIX + delivery_id)
    indexed = _checked_entry(path, root / FOLDER / bucket / delivery_id)
    if indexed.state is not RefusalAnswerState.FAILED or indexed.failure_reference() != reference:
        raise FileNotFoundError("The refusal answer failure changed.")
    failure = delivery_state.decode_delivery_failure(delivery_state.read_fields(closeout_path(path)))
    _check_revisions(indexed, path)
    if not isinstance(failure, delivery_state.FailedDelivery):
        raise ValueError("The indexed refusal answer has no error.")
    return failure.last_error
