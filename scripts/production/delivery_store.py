"""The durable store of delivery records (List 2607).

merge_records.py writes the records; change_review.py reads them to make the Changes entries.
This module imports neither, so both can use it.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.lib import stamped_rows, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_stamps import FileStamp, file_stamp
from scripts.production.item_refs import item_commits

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
    repo: NotRequired[str]
    backfilled: NotRequired[bool]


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
    repo: str = ""  # the checkout that made the merge; a record from before Dec 9 has none
    backfilled: bool = False  # List 2649: backfill --write saved it, for a merge from before the merge tools recorded

    def words(self) -> str:
        """The merged commits in plain words, with the merge hash."""
        subjects = "; ".join(subject for _, subject in self.commits) or "no commits"
        return f"{subjects} (merge {self.merge[:10]})"

    def summary(self, messages: Mapping[str, str]) -> str:
        """The Change cell of a row that the merge adds: plain words and the change summaries, no hash.

        messages holds the commit messages by hash. item_commits selects the commits that the cell names.
        """
        own = item_commits(self.item, [(sha, subject, messages.get(sha, "")) for sha, subject in self.commits])
        subjects = "; ".join(subject for _, subject, _ in own) or "no commits"
        return f"{ENTRY_CHANGE}: {subjects}"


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
        "made_at": record.made_at, "repo": record.repo, "backfilled": record.backfilled}
    path = record_path(record.source, record.item)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(saved, indent=1) + "\n")
    except OSError as error:
        raise MergeRecordRefused(f"{path}: the delivery record was not written ({error}); nothing was pushed") from error


def load(path: Path) -> DeliveryRecord:
    return _decoded(path.read_text(encoding="utf-8"))


def _decoded(text: str) -> DeliveryRecord:
    saved = cast(_SavedRecord, json.loads(text))
    hidden = saved["no_visible_change"]
    return DeliveryRecord(saved["source"], saved["item"], DeliveryKind(saved["kind"]), saved["merge"], saved["branch"],
                          tuple((row["sha"], row["subject"]) for row in saved["commits"]), tuple(saved["review_lines"]),
                          None if hidden is None else NoVisibleChange(hidden["reason"], hidden["reviewer"]),
                          saved["made_at"], saved.get("repo", ""), saved.get("backfilled", False))


# A rehearsal reads its planned records as saved ones and writes no file (List 2607).
_planned: tuple[DeliveryRecord, ...] = ()


@contextmanager
def planned(added: Sequence[DeliveryRecord]) -> Generator[None]:
    """Each read in the block also gets the records that a write would save first."""
    global _planned
    before = _planned
    _planned = (*before, *added)
    try:
        yield
    finally:
        _planned = before


@dataclass(frozen=True)
class _ReadFile:
    """One readable record file. The text makes the record again after a restart."""

    stamp: FileStamp
    text: str
    record: DeliveryRecord


@dataclass(frozen=True)
class _ReadFolder:
    """The readable files of one folder, in the order of their names."""

    root: Path
    changed: int  # the time stamp of the folder before the read
    files: Mapping[str, _ReadFile]


_last_read = _ReadFolder(Path(), 0, {})
# Increase this number when the form of the saved rows changes.
_SAVED_HEAD: stamped_rows.RowsHead = {"version": 1}


def _saved_file(root: Path) -> Path:
    """The saved rows are beside the record folder, because each JSON file in that folder is a record."""
    return root.with_name("delivery_records.json")


def records() -> list[DeliveryRecord]:
    """Every readable record. A changed folder (an atomic write renames into it) reads only its new and changed files."""
    global _last_read
    root = folder()
    try:
        changed = root.stat().st_mtime_ns
    except OSError:
        changed = 0
    read = _last_read
    if (read.root, read.changed) != (root, changed):
        known = read.files if read.root == root else _saved_files(root)
        read = _last_read = _ReadFolder(root, changed, _current_files(root, known))
    return [*(file.record for file in read.files.values()), *_planned]


def _current_files(root: Path, known: Mapping[str, _ReadFile]) -> dict[str, _ReadFile]:
    """A bad file is named on stderr and skipped, so one file cannot stop a scan."""
    found: dict[str, _ReadFile] = {}
    for path in sorted(root.glob("*.json")) if root.is_dir() else ():
        try:
            stamp = file_stamp(path)
            file = known.get(path.name)
            if file is None or file.stamp != stamp:
                text = path.read_text(encoding="utf-8")
                file = _ReadFile(stamp, text, _decoded(text))
            found[path.name] = file
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            print(f"delivery record {path}: unreadable ({error}); skipped", file=sys.stderr)
    return found


def _saved_files(root: Path) -> dict[str, _ReadFile]:
    """Give the files that the last server saved. The caller compares the stamp of each one with its file."""
    files: dict[str, _ReadFile] = {}
    for name, row in stamped_rows.read_folder(_saved_file(root), _SAVED_HEAD, root).items():
        try:
            if isinstance(row.value, str):
                files[name] = _ReadFile(row.stamp, row.value, _decoded(row.value))
        except (ValueError, KeyError, TypeError, RecursionError):
            continue
    return files


def save_read_files() -> None:
    """Save the text of each readable record file for the next start of the server."""
    root, read = folder(), _last_read
    if read.root == root and root.is_dir():
        stamped_rows.save(_saved_file(root), _SAVED_HEAD, {
            root: {name: stamped_rows.StampedRow(file.stamp, file.text) for name, file in read.files.items()}})


def discard(source: str, merge: str) -> None:
    """Remove the records of a delivery that did not land."""
    for record in records():
        if record.source == source and record.merge == merge:
            record_path(record.source, record.item).unlink(missing_ok=True)


def records_for_merge(merge: str) -> list[DeliveryRecord]:
    return [record for record in records() if record.merge == merge]


def records_for_hash(short: str) -> list[DeliveryRecord]:
    """The records whose merge starts with a short hash from a Merged cell."""
    return [record for record in records() if short and record.merge.startswith(short)]


# List 2607: nate's plain words for a row that a merge adds when its commits give no check steps.
ENTRY_CHANGE = "A change to this item came with no check steps"
ENTRY_CHECK = "Ask the item's team for check steps"
ENTRY_SEE = "The change in the summary above"
# A row added before Dec 10 carries these check words, and it stays a row that a merge added.
EARLIER_ENTRY_CHECK = "Read the merged commits; the merge gave no check steps"
ENTRY_CHECKS = (ENTRY_CHECK, EARLIER_ENTRY_CHECK)
HIDDEN_CHECK = "Nothing to check"
HIDDEN_SEE = "No change on any page or output"


def entry_words(record: DeliveryRecord) -> tuple[str, str]:
    """The How to check and You see cells of an entry that has no Change-Review line."""
    return (HIDDEN_CHECK, HIDDEN_SEE) if record.no_visible_change is not None else (ENTRY_CHECK, ENTRY_SEE)
