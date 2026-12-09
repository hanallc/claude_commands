#!/usr/bin/env python3
"""One record per delivery to main, written before main moves (List 2607).

Every merge, fast-track, join of a production branch and revert writes its record through record_delivery.
The record is keyed by the full source hash and its List item, so a retry replaces it and never makes a second one.
A failed write raises, and the caller stops before the push.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import change_review

FOLDER = "merge_records"
NO_VISIBLE_CHANGE = "No visible change"
_PHASE_ITEM = re.compile(r"^l([1-9][0-9]*)(?![0-9])", re.IGNORECASE)
_HASH = re.compile(r"^[0-9a-f]{40}$")
_UNIT_MERGE = re.compile(r"^Merge \S+ (?:phase )?\S+(?: shrink| as-built)? \([0-9a-f]{7,40}\) into \S+$")
_REVERT = re.compile(r"^Revert\b")
_FAST_TRACK = re.compile(r"^fast-track\(")
# A config tune carries its own approval record from tune.py, so it is no delivery here.
_TUNE = re.compile(r"^tune\(")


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


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, text=True, check=False)
    if result.returncode:
        raise MergeRecordRefused(f"git {' '.join(arguments)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def _commits(repo: Path, source: str, base: str) -> list[tuple[str, str, str]]:
    """The incoming commits as (hash, subject, message), oldest first."""
    log = _git(repo, "log", "--reverse", "--no-merges", "--format=%x1e%H%x1f%s%x1f%B", source, f"^{base}", "--")
    rows: list[tuple[str, str, str]] = []
    for entry in log.split("\x1e")[1:]:
        sha, subject, message = entry.split("\x1f", 2)
        rows.append((sha, subject, message))
    return rows


def phase_item(phase: str) -> str:
    """The List item a phase id names, such as l2607 or L2607p2; empty when it names none."""
    match = _PHASE_ITEM.match(phase.strip())
    return f"L{match[1]}" if match else ""


def resolve_items(phase: str, messages: Sequence[str], subjects: Sequence[str]) -> tuple[str, ...]:
    """The phase record first, then item trailers, then List N in the subjects."""
    if named := phase_item(phase):
        return (named,)
    return tuple(sorted(change_review.named_work_items(messages, subjects)))


def refusal(kind: DeliveryKind, source: str) -> str:
    fix = {DeliveryKind.FAST_TRACK: "start the fast-track reason with its List item, for example \"List 123: ...\"",
           DeliveryKind.REVERT: "name the List item in the revert subject, for example \"Revert ... (List 123)\""}.get(
        kind, f"use a phase id that names the item (l123), or add a {change_review.WORK_ITEM_TRAILER}: L123 line")
    return f"{kind} {source[:10]} names no List item; nothing was pushed. Fix: {fix}, then send it again"


def _review_lines(messages: Iterable[str]) -> tuple[str, ...]:
    return tuple(line for message in messages for entry in change_review.entries(message)
                 if isinstance(entry, change_review.Visible) for line in (entry.change,))


def _no_visible(messages: Sequence[str]) -> NoVisibleChange | None:
    """Every commit says none with a reason: the record starts as No visible change, for the reviewer to confirm."""
    reasons: list[str] = []
    for message in messages:
        found = change_review.entries(message)
        if not found or any(not isinstance(entry, change_review.Invisible) for entry in found):
            return None
        reasons.extend(entry.why for entry in found if isinstance(entry, change_review.Invisible))
    return NoVisibleChange("; ".join(dict.fromkeys(reasons))) if reasons else None


def _incoming(repo: Path, source: str, base: str) -> list[tuple[str, str, str]]:
    incoming = _commits(repo, source, base) if base else []
    if not incoming:
        subject, message = _git(repo, "show", "-s", "--format=%s%x1f%B", source, "--").split("\x1f", 1)
        incoming = [(source, subject, message)]
    return incoming


def delivery_items(repo: Path, kind: DeliveryKind, source: str, base: str, *, phase: str = "",
                   subject: str = "") -> tuple[str, ...]:
    """The List items of a delivery; refuse before the merge when it names none."""
    incoming = _incoming(repo, source, base)
    items = resolve_items(phase, [message for _, _, message in incoming], [subject, *(row[1] for row in incoming)])
    if not items:
        raise MergeRecordRefused(refusal(kind, source))
    return items


def record_delivery(repo: Path, kind: DeliveryKind, source: str, base: str, merge: str, branch: str, *,
                    phase: str = "", subject: str = "") -> tuple[DeliveryRecord, ...]:
    """Write one durable record per List item before main moves. Raise MergeRecordRefused to stop the merge."""
    source = _git(repo, "rev-parse", "--verify", f"{source}^{{commit}}").strip()
    merge = _git(repo, "rev-parse", "--verify", f"{merge}^{{commit}}").strip()
    incoming = _incoming(repo, source, base)
    messages = [message for _, _, message in incoming]
    items = resolve_items(phase, messages, [subject, *(row[1] for row in incoming)])
    if not items:
        raise MergeRecordRefused(refusal(kind, source))
    made = datetime.now(UTC).isoformat(timespec="seconds")
    records = tuple(DeliveryRecord(source, item, kind, merge, branch, tuple((sha, line) for sha, line, _ in incoming),
                                   _review_lines(messages), _no_visible(messages), made) for item in items)
    for record in records:
        save(record)
    return records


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
    root = folder()
    return [load(path) for path in sorted(root.glob("*.json"))] if root.is_dir() else []


def confirm_no_visible_change(source: str, item: str, reason: str, reviewer: str) -> DeliveryRecord:
    """The phase reviewer confirms the No visible change state and is named on the record."""
    if not reason.strip() or not reviewer.strip():
        raise MergeRecordRefused("No visible change needs a reason and the reviewer's name")
    path = record_path(source, item)
    if not path.is_file():
        raise MergeRecordRefused(f"{item} {source[:10]}: no delivery record")
    record = load(path)
    confirmed = DeliveryRecord(record.source, record.item, record.kind, record.merge, record.branch, record.commits,
                               record.review_lines, NoVisibleChange(reason.strip(), reviewer.strip()), record.made_at)
    save(confirmed)
    return confirmed


@dataclass(frozen=True)
class Delivery:
    commit: str
    source: str
    kind: DeliveryKind
    subject: str


def deliveries(repo: Path, since: str, branch: str = "origin/main") -> list[Delivery]:
    """Each delivery to main once: unit merges anywhere in its history, and direct commits on its first-parent line."""
    found: dict[str, Delivery] = {}
    merges = _git(repo, "log", "--merges", f"--since={since}", "--format=%H%x1f%P%x1f%s", branch, "--")
    for line in merges.splitlines():
        sha, parents, subject = line.split("\x1f", 2)
        if _UNIT_MERGE.match(subject):
            found[sha] = Delivery(sha, parents.split()[1], DeliveryKind.MERGE, subject)
    direct = _git(repo, "log", "--first-parent", "--no-merges", f"--since={since}", "--format=%H%x1f%s", branch, "--")
    for line in direct.splitlines():
        sha, subject = line.split("\x1f", 1)
        if _TUNE.match(subject):
            continue
        kind = (DeliveryKind.REVERT if _REVERT.match(subject) else DeliveryKind.FAST_TRACK if _FAST_TRACK.match(subject)
                else DeliveryKind.DIRECT)
        found[sha] = Delivery(sha, sha, kind, subject)
    return list(found.values())


@dataclass(frozen=True)
class Count:
    deliveries: int
    entries: int
    no_visible: int
    missing: tuple[Delivery, ...]
    unresolved: tuple[DeliveryRecord, ...]
    duplicates: tuple[str, ...]

    def bad(self) -> int:
        return len(self.missing) + len(self.unresolved) + len(self.duplicates)


def count(repo: Path, since: str, saved: Sequence[DeliveryRecord] | None = None, *, branch: str = "origin/main") -> Count:
    """Compare every delivery to main since a date with the stored records."""
    saved = records() if saved is None else saved
    by_source: dict[str, list[DeliveryRecord]] = {}
    for record in saved:
        by_source.setdefault(record.source, []).append(record)
    by_merge: dict[str, list[DeliveryRecord]] = {}
    for record in saved:
        by_merge.setdefault(record.merge, []).append(record)
    entries = no_visible = 0
    missing: list[Delivery] = []
    unresolved: list[DeliveryRecord] = []
    duplicates: list[str] = []
    found_deliveries = deliveries(repo, since, branch)
    for delivery in found_deliveries:
        found = by_source.get(delivery.source) or by_merge.get(delivery.commit) or []
        if not found:
            missing.append(delivery)
            continue
        if len({record.merge for record in found}) > 1:
            duplicates.append(delivery.commit)
        waiting = [record for record in found if record.no_visible_change is not None
                   and not record.no_visible_change.reviewer]
        if waiting:
            unresolved.extend(waiting)
        elif all(record.no_visible_change is not None for record in found):
            no_visible += 1
        else:
            entries += 1
    return Count(len(found_deliveries), entries, no_visible, tuple(missing), tuple(unresolved), tuple(duplicates))


def report(result: Count) -> list[str]:
    lines = [f"deliveries {result.deliveries} = entries {result.entries} + {NO_VISIBLE_CHANGE} {result.no_visible}"
             + f"; missing {len(result.missing)}, unresolved {len(result.unresolved)}, duplicates {len(result.duplicates)}"]
    lines.extend(f"missing: {row.kind} {row.commit[:10]} {row.subject}" for row in result.missing)
    lines.extend(f"unresolved: {row.item} {row.source[:10]} {NO_VISIBLE_CHANGE} waits for its reviewer"
                 for row in result.unresolved)
    lines.extend(f"duplicate: {sha[:10]}" for sha in result.duplicates)
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="merge_records.py")
    commands = parser.add_subparsers(dest="command", required=True)
    counting = commands.add_parser("count")
    _ = counting.add_argument("--since", required=True)
    _ = counting.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    recording = commands.add_parser("record", help="record a revert, join or direct commit before its push")
    _ = recording.add_argument("--kind", required=True, choices=[str(kind) for kind in DeliveryKind])
    _ = recording.add_argument("--commit", required=True)
    _ = recording.add_argument("--branch", default="main")
    _ = recording.add_argument("--item", default="", help="the List item when the subject names none, such as L123")
    _ = recording.add_argument("--repo", type=Path, default=Path.cwd())
    hidden = commands.add_parser("no-visible-change")
    _ = hidden.add_argument("--source", required=True)
    _ = hidden.add_argument("--item", required=True)
    _ = hidden.add_argument("--reason", required=True)
    _ = hidden.add_argument("--reviewer", required=True)
    options = parser.parse_args(argv)
    try:
        command = cast(str, options.command)
        if command == "count":
            result = count(cast(Path, options.repo), cast(str, options.since))
            print("\n".join(report(result)))
            return 1 if result.bad() else 0
        if command == "record":
            repo, commit = cast(Path, options.repo), cast(str, options.commit)
            kind = DeliveryKind(cast(str, options.kind))
            parents = _git(repo, "rev-list", "--parents", "-n", "1", commit, "--").split()
            source, base = (parents[2], parents[1]) if len(parents) > 2 else (parents[0], parents[1] if len(parents) > 1 else "")
            item = cast(str, options.item)
            if item and not re.fullmatch(r"L[1-9][0-9]*", item):
                raise MergeRecordRefused("--item needs one List item such as L123")
            saved = record_delivery(repo, kind, source, base, parents[0], cast(str, options.branch),
                                    phase=item.lower(), subject=_git(repo, "show", "-s", "--format=%B", commit, "--"))
            print("\n".join(f"recorded {row.kind} {row.item} {row.source[:10]}: {row.words()}" for row in saved))
            return 0
        record = confirm_no_visible_change(cast(str, options.source), cast(str, options.item),
                                           cast(str, options.reason), cast(str, options.reviewer))
        print(f"{record.item} {record.source[:10]}: {NO_VISIBLE_CHANGE} confirmed by {record.no_visible_change.reviewer if record.no_visible_change else ''}")
        return 0
    except MergeRecordRefused as error:
        print(f"merge_records: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
