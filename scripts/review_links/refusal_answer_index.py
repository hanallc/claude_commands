"""Index pending Studio answers to refusal questions by source path."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, file_lock
from scripts.production import change_review, change_routing, delivery_state, issues

FOLDER = ".refusal-answer-deliveries"
REPAIRS = ".refusal-answer-index-repairs"
SCANNED = ".refusal-answer-index-v2-scanned"
SOURCE_PATTERN = "question-*-refusal-*.md"
CLOSEOUT_PREFIX = ".review-link-closeout-alert-"


@dataclass(frozen=True)
class RefusalAnswerSending:
    """A saved answer with an active Studio delivery."""


@dataclass(frozen=True)
class RefusalAnswerFailed:
    """A saved answer with a delivery error for its active attempt."""

    error: str


type RefusalAnswerDelivery = RefusalAnswerSending | RefusalAnswerFailed


@dataclass(frozen=True)
class IndexedAttempt:
    attempt: str
    revision: str
    closeout_revision: str
    delivery: RefusalAnswerDelivery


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


def _closeout_revision(path: Path) -> str:
    try:
        return _revision(path)
    except FileNotFoundError:
        return "absent"


def _failure(path: Path, attempt: str, revision: str) -> RefusalAnswerDelivery:
    if revision != "absent":
        fields = delivery_state.read_fields(path)
        match fields.get("failed_delivery"):
            case {"attempt": str(failed), "last_error": str(error)} if failed == attempt:
                return RefusalAnswerFailed(error)
            case _:
                pass
    return RefusalAnswerSending()


def _reconcile(path: Path, *, previous_entry: Path | None = None) -> None:
    try:
        revision = _revision(path)
        fields = delivery_state.read_fields(path)
    except FileNotFoundError:
        fields = {}
        revision = "absent"
    match fields.get("user_answer"):
        case {"kind": "answer", "source": str(source), "studio_delivery_row": str(row)}:
            question = Path(source)
            intent = (delivery_state.decode_slot(fields.get("verdict"), "verdict", require_attempt=True)
                      if question.match(SOURCE_PATTERN) else delivery_state.NoDelivery())
        case _:
            question = Path()
            row = ""
            intent = delivery_state.NoDelivery()
    if (not isinstance(intent, delivery_state.DeliveryIntent)
            or change_routing.delivery_path(path.parent, question, row) != path):
        if previous_entry is not None:
            previous_entry.unlink(missing_ok=True)
        return
    closeout = closeout_path(path)
    closeout_revision = _closeout_revision(closeout)
    delivery = _failure(closeout, intent.attempt, closeout_revision)
    if revision != _revision(path) or closeout_revision != _closeout_revision(closeout):
        raise ValueError("The refusal answer delivery changed during indexing.")
    state = ["failed", delivery.error] if isinstance(delivery, RefusalAnswerFailed) else ["sending"]
    entry = _entry(path, question)
    atomic_file.write_text_atomic(
        entry, json.dumps([intent.attempt, revision, closeout_revision, state], separators=(",", ":")) + "\n",
        new_file_mode=0o600)
    atomic_file.sync_folder(entry.parent.parent)
    atomic_file.sync_folder(path.parent)
    if previous_entry is not None and previous_entry != entry:
        previous_entry.unlink(missing_ok=True)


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
            _reconcile(path, previous_entry=_entry(path, question))
            _repair_receipt(path).unlink(missing_ok=True)
        except (OSError, ValueError) as error:
            print(f"review-links refusal answer index {path.name}: {error}", file=sys.stderr)


def _reconcile_outside_request(path: Path, *, previous_entry: Path | None = None) -> None:
    # Use the write lock for one entry. Skip it if an answer uses the lock.
    with change_review.review_delivery_lock(path.parent, wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            raise OSError("A delivery write is in progress.")
        _reconcile(path, previous_entry=previous_entry)
        _repair_receipt(path).unlink(missing_ok=True)


def upgrade(root: Path) -> None:
    """Index legacy deliveries and record each file that needs another attempt."""
    scanned = root / SCANNED
    if scanned.is_file():
        return
    recorded = True
    for path in issues.source_paths(root, change_routing.DELIVERY_PREFIX + "*", sources=[]):
        try:
            # Read without the write lock. The revisions protect readers from concurrent changes.
            _reconcile(path)
        except (OSError, ValueError) as error:
            print(f"review-links refusal answer index migration {path.name}: {error}", file=sys.stderr)
            recorded = _queue_repair(path) and recorded
    if recorded:
        _ = atomic_file.create_text_atomic(scanned, "")


def maintain(root: Path) -> None:
    """Repair pending writes and find stale entries outside the GET routes."""
    try:
        upgrade(root)
        for receipt in issues.source_paths(root / REPAIRS, change_routing.DELIVERY_PREFIX + "*", sources=[]):
            try:
                _reconcile_outside_request(root / receipt.name)
            except (OSError, ValueError) as error:
                print(f"review-links refusal answer index repair {receipt.name}: {error}", file=sys.stderr)
        for entry in (root / FOLDER).glob("*/*"):
            if not _entry_name(entry):
                continue
            try:
                _ = read_pending(root, entry, [])
            except (OSError, ValueError):
                try:
                    _reconcile_outside_request(root / (change_routing.DELIVERY_PREFIX + entry.name),
                                               previous_entry=entry)
                except (OSError, ValueError) as error:
                    print(f"review-links refusal answer index repair {entry.name}: {error}", file=sys.stderr)
    except OSError as error:
        print(f"review-links refusal answer index maintenance: {error}", file=sys.stderr)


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


def _read_entry(entry: Path) -> IndexedAttempt:
    match cast(object, json.loads(entry.read_text(encoding="utf-8"))):
        case [str(attempt), str(revision), str(closeout), ["sending"]]:
            return IndexedAttempt(attempt, revision, closeout, RefusalAnswerSending())
        case [str(attempt), str(revision), str(closeout), ["failed", str(error)]]:
            return IndexedAttempt(attempt, revision, closeout, RefusalAnswerFailed(error))
        case _:
            raise ValueError(f"{entry}: invalid refusal answer entry")


def read_pending(root: Path, entry: Path, sources: list[Path]) -> RefusalAnswerDelivery:
    """Check the delivery and closeout revisions without reading either record."""
    path = root / (change_routing.DELIVERY_PREFIX + entry.name)
    closeout = closeout_path(path)
    sources.extend((path, closeout, entry))
    revision = _revision(path)
    attempt = _read_entry(entry)
    if attempt.revision != revision or attempt.closeout_revision != _closeout_revision(closeout):
        raise ValueError(f"{entry}: refusal answer index needs repair")
    return attempt.delivery
