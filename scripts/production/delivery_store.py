"""The durable store of delivery records (List 2607).

merge_records.py writes the records; change_review.py reads them to make the Changes entries.
This module imports neither, so both can use it.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import unit_runs
from scripts.lib.atomic_file import write_text_atomic

FOLDER = "merge_records"
NO_VISIBLE_CHANGE = "No visible change"


class DeliveryKind(StrEnum):
    MERGE = "merge"
    FAST_TRACK = "fast-track"
    JOIN = "join"
    REVERT = "revert"
    DIRECT = "direct"


class MergeRecordRefused(Exception):
    """The delivery names no List item, or its record cannot be written; main must not move."""


class _SavedCommit(TypedDict):
    sha: str
    subject: str


class _SavedNoVisible(TypedDict):
    reason: str
    reviewer: str


class _SavedRecord(TypedDict):
    source: str
    item: str
    kind: str
    merge: str
    branch: str
    commits: list[_SavedCommit]
    review_lines: list[str]
    no_visible_change: _SavedNoVisible | None
    made_at: str


@dataclass(frozen=True)
class NoVisibleChange:
    """The one legal state for work nate cannot see; the phase reviewer confirms it and is named."""

    reason: str
    reviewer: str = ""


@dataclass(frozen=True)
class DeliveryRecord:
    source: str
    item: str
    kind: DeliveryKind
    merge: str
    branch: str
    commits: tuple[tuple[str, str], ...]
    review_lines: tuple[str, ...]
    no_visible_change: NoVisibleChange | None
    made_at: str

    def words(self) -> str:
        """The merged commits in plain words, with the merge hash."""
        subjects = "; ".join(subject for _, subject in self.commits) or "no commits"
        return f"{subjects} (merge {self.merge[:10]})"


def folder() -> Path:
    return unit_runs.history_root() / FOLDER


def record_path(source: str, item: str) -> Path:
    return folder() / f"{item}-{source}.json"


def save(record: DeliveryRecord) -> None:
    saved: _SavedRecord = {
        "source": record.source, "item": record.item, "kind": str(record.kind), "merge": record.merge,
        "branch": record.branch, "commits": [{"sha": sha, "subject": subject} for sha, subject in record.commits],
        "review_lines": list(record.review_lines),
        "no_visible_change": (None if record.no_visible_change is None else
                              {"reason": record.no_visible_change.reason, "reviewer": record.no_visible_change.reviewer}),
        "made_at": record.made_at}
    path = record_path(record.source, record.item)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(saved, indent=1) + "\n")
    except OSError as error:
        raise MergeRecordRefused(f"{path}: the delivery record was not written ({error}); nothing was pushed") from error


def load(path: Path) -> DeliveryRecord:
    saved = cast(_SavedRecord, json.loads(path.read_text(encoding="utf-8")))
    hidden = saved["no_visible_change"]
    return DeliveryRecord(saved["source"], saved["item"], DeliveryKind(saved["kind"]), saved["merge"], saved["branch"],
                          tuple((row["sha"], row["subject"]) for row in saved["commits"]), tuple(saved["review_lines"]),
                          None if hidden is None else NoVisibleChange(hidden["reason"], hidden["reviewer"]),
                          saved["made_at"])


def records() -> list[DeliveryRecord]:
    """Every readable record. A bad file is named on stderr and skipped, so one file cannot stop a scan."""
    root = folder()
    found: list[DeliveryRecord] = []
    for path in sorted(root.glob("*.json")) if root.is_dir() else ():
        try:
            found.append(load(path))
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"delivery record {path}: unreadable ({error}); skipped", file=sys.stderr)
    return found


def discard(source: str, merge: str) -> None:
    """Remove the records of a delivery that did not land."""
    for record in records():
        if record.source == source and record.merge == merge:
            record_path(record.source, record.item).unlink(missing_ok=True)


def records_for_merge(merge: str) -> list[DeliveryRecord]:
    return [record for record in records() if record.merge == merge]


ENTRY_CHECK = "Read the merged commits; the merge gave no check steps"
ENTRY_SEE = "The change that the commit subjects describe"
HIDDEN_CHECK = "Nothing to check"
HIDDEN_SEE = "No change on any page or output"


def entry_words(record: DeliveryRecord) -> tuple[str, str]:
    """The How to check and You see cells of an entry that has no Change-Review line."""
    return (HIDDEN_CHECK, HIDDEN_SEE) if record.no_visible_change is not None else (ENTRY_CHECK, ENTRY_SEE)


def record_image(record: DeliveryRecord) -> str:
    """Register a picture of the merged commits as text, so the entry has the image every row needs."""
    from scripts.lib import build_folders
    from scripts.review_links import image_store

    lines = [f"{record.kind} {record.merge[:10]} into {record.branch} for {record.item}", ""]
    lines.extend(f"{sha[:10]}  {subject}" for sha, subject in record.commits)
    with build_folders.tool_folder("merge-record") as directory:
        source = Path(directory) / f"{record.item}-{record.source[:10]}.txt"
        _ = source.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return image_store.register_output(source)


