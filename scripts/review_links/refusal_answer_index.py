"""Find pending Studio answers to refusal questions by source path."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file
from scripts.production import change_routing, delivery_state, issues

FOLDER = ".refusal-answer-deliveries"
SOURCE_PATTERN = "question-*-refusal-*.md"


@dataclass(frozen=True)
class PendingRefusalAnswer:
    row: str
    attempt: str


def _bucket(root: Path, question: Path) -> Path:
    key = hashlib.sha256(str(question.resolve()).encode()).hexdigest()
    return root / FOLDER / key


def _entry(path: Path, question: Path) -> Path:
    return _bucket(path.parent, question) / path.name.removeprefix(change_routing.DELIVERY_PREFIX)


def publish(path: Path, question: Path, answer: PendingRefusalAnswer) -> None:
    """Save the index entry before publishing the delivery file."""
    entry = _entry(path, question)
    if not entry.exists():
        _ = atomic_file.create_text_atomic(entry, json.dumps([answer.row, answer.attempt]) + "\n")
        atomic_file.sync_folder(entry.parent.parent)
        atomic_file.sync_folder(path.parent)


def discard(path: Path, question: Path) -> None:
    _entry(path, question).unlink(missing_ok=True)


def upgrade(root: Path) -> None:
    """Index legacy deliveries before the service accepts requests."""
    complete = root / FOLDER / "complete"
    if complete.is_file():
        return
    # New writes publish their own entries. A concurrent finish can leave an ignored entry.
    for path in root.glob(change_routing.DELIVERY_PREFIX + "*"):
        try:
            fields = delivery_state.read_fields(path)
        except (FileNotFoundError, ValueError):
            continue
        match fields.get("user_answer"):
            case {"kind": "answer", "source": str(source), "studio_delivery_row": str(row)}:
                question = Path(source)
            case _:
                continue
        if not question.match(SOURCE_PATTERN):
            continue
        intent = delivery_state.decode_slot(fields.get("verdict"), "verdict")
        if isinstance(intent, delivery_state.DeliveryIntent):
            publish(path, question, PendingRefusalAnswer(row, intent.attempt))
    _ = atomic_file.create_text_atomic(complete, "")
    atomic_file.sync_folder(root)


def entries(root: Path, question: Path, sources: list[Path]) -> Iterator[Path]:
    """List index entries for one question."""
    for entry in issues.source_paths(_bucket(root, question), "*", sources=sources):
        if re.fullmatch(r"[a-f0-9]{64}", entry.name):
            yield entry


def read_pending(root: Path, entry: Path, sources: list[Path]) -> PendingRefusalAnswer:
    """Read the index entry while its delivery file exists."""
    path = root / (change_routing.DELIVERY_PREFIX + entry.name)
    sources.extend((path, entry))
    _ = path.stat()
    match cast(object, json.loads(entry.read_text(encoding="utf-8"))):
        case [str(row), str(attempt)]:
            return PendingRefusalAnswer(row, attempt)
        case _:
            raise ValueError(f"{entry}: invalid refusal answer entry")
