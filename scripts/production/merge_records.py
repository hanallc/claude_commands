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
import tempfile
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict, cast

from scripts.production import list_records
from scripts.lib import conf, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import change_review, item_changes, staff
from scripts.production.delivery_store import NO_VISIBLE_CHANGE as NO_VISIBLE_CHANGE
from scripts.production.delivery_store import DeliveryKind as DeliveryKind
from scripts.production.delivery_store import DeliveryRecord as DeliveryRecord
from scripts.production.delivery_store import MergeRecordRefused as MergeRecordRefused
from scripts.production.delivery_store import NoVisibleChange as NoVisibleChange
from scripts.production.delivery_store import load, planned as planned_records, record_path, records_for_merge, save
from scripts.production.delivery_store import records as records
from scripts.production.item_refs import phase_item as phase_item
from scripts.production.item_refs import ItemConflict, commit_items, explicit_work_items, item_commits, named_work_items
from scripts.production.item_refs import resolve_items as resolve_items

PUBLISHED = "origin/main"
CONFIG_FOLDER = "config/"
_UNIT_MERGE = re.compile(r"^Merge \S+ (?:phase )?\S+(?: shrink| as-built)? \([0-9a-f]{7,40}\) into \S+$")
_REVERT = re.compile(r"^Revert\b")
_MERGE_PHASE = re.compile(r"^Merge \S+ (?:phase )?(\S+)")
_FAST_TRACK = re.compile(r"^fast-track\(")
# A config tune carries its own approval record from tune.py, so it is no delivery here.
_TUNE = re.compile(r"^tune\(")
# Commits that the zone, account and model tools write for themselves: config files only.
_CONFIG_TOOL = re.compile(r"^(?:zone\(|user zone:|new-account\(|config\(models\):)")
# add_unit.py, production_lifecycle.py and demote_showrunner.py commit production documents only: Markdown files.
_PRODUCTION_TOOL = re.compile(r"^production\(")
MARKDOWN = ".md"


class DeliveryInputRefused(MergeRecordRefused):
    """The checkpoint names no List item or names an item that does not exist."""


def saved_merge_input_refusal(reason: str) -> str:
    """Find the commit prefix in a saved merge input refusal."""
    match = re.fullmatch(r"merge ([0-9a-f]{10}) names (?:no List item|L[0-9]+(?:, L[0-9]+)*, which is not on the List)"
                         + r"; nothing was pushed\. Fix: .+, then send it again", reason)
    return match[1] if match else ""


def _step(*arguments: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    """One git step; a step past git_step_timeout_seconds refuses the record, so main does not move."""
    try:
        return change_review.git_step(*arguments, input_text=input_text)
    except change_review.ChangeReviewError as error:
        raise MergeRecordRefused(str(error)) from error


def _git(repo: Path, *arguments: str, input_text: str | None = None) -> str:
    result = _step("-C", str(repo), *arguments, input_text=input_text)
    if result.returncode:
        raise MergeRecordRefused(f"git {' '.join(arguments)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def _resolved_commits(repo: Path, refs: Iterable[str]) -> list[str]:
    """The commit hash of each ref that resolves, read with one git call. A ref that does not resolve is skipped."""
    lines = _git(repo, "cat-file", "--batch-check", input_text="".join(f"{ref}^{{commit}}\n" for ref in refs)).splitlines()
    return [words[0] for line in lines if len(words := line.split()) == 3 and words[1] == "commit"]


def _main_inputs(repo: Path, merge: str) -> tuple[str, ...]:
    """The main history that reached main without this merge, read from the commit graph alone.

    Before the merge is on main, that is all of main. After, it is each parent of a commit between the
    merge and main that is not itself on that path: later syncs of main and fast tracks. Both give the
    same cut, so each write of one merge lists the same commits, and no merge subject is read.
    """
    if not _resolved_commits(repo, (PUBLISHED,)):
        return ()
    if not merge or _step("-C", str(repo), "merge-base", "--is-ancestor", merge, PUBLISHED).returncode:
        return (PUBLISHED,)
    lines = _git(repo, "rev-list", "--parents", "--ancestry-path", f"{merge}..{PUBLISHED}", "--").splitlines()
    path = {line.split()[0] for line in lines}
    side = {parent for line in lines for parent in line.split()[1:]} - path - {merge}
    # Main can move to this merge by fast-forward, so a fast track can reach main only through it.
    # Its own record names it, and so does the record of each other merge.
    # A later merge on the path holds this merge, so its exclusion would cut every commit.
    side.update(_resolved_commits(repo, {record.merge for record in records()} - path - {merge}))
    return tuple(sorted(side))


def _commits(repo: Path, source: str, base: str, merge: str = "",
             joined: Sequence[str] = ()) -> list[tuple[str, str, str]]:
    """The incoming commits as (hash, subject, message), oldest first, without work that main got on its own.

    A unit branch that merged a newer main carries that main's commits; they belong to other deliveries.
    joined names other commits whose history belongs to other deliveries.
    """
    excluded = (f"^{ref}" for ref in (*_main_inputs(repo, merge), *joined))
    log = _git(repo, "log", "--reverse", "--no-merges", "--format=%x1e%H%x1f%s%x1f%B", source, f"^{base}", *excluded, "--")
    rows: list[tuple[str, str, str]] = []
    for entry in log.split("\x1e")[1:]:
        sha, subject, message = entry.split("\x1f", 2)
        rows.append((sha, subject, message))
    return rows


class DeliveryItemConflict(MergeRecordRefused):
    """The request item disagrees with the delivery metadata."""


def _delivery_resolve(repo: Path, phase: str, incoming: Sequence[tuple[str, str, str]], subjects: Sequence[str], *,
                      list_item: str | None, commit: str, merge_message: str) -> tuple[str, ...]:
    # The incoming list has no merge commits, so the delivered commit's own message comes from Git (astra P1-4).
    own = _git(repo, "show", "-s", "--format=%B", commit, "--")
    try:
        return resolve_items(phase, [message for _, _, message in incoming], subjects, list_item=list_item,
                             commit=commit, merge_message=merge_message, own_message=own)
    except ItemConflict as error:
        raise DeliveryItemConflict(str(error)) from error


def refusal(kind: DeliveryKind, source: str) -> str:
    fix = {DeliveryKind.FAST_TRACK: "start the fast-track reason with its List item, for example \"List 123: ...\"",
           DeliveryKind.REVERT: "name the List item in the revert subject, for example \"Revert ... (List 123)\""}.get(
        kind, f"use a phase id that names the item (l123), or add a {change_review.WORK_ITEM_TRAILER}: L123 line")
    return f"{kind} {source[:10]} names no List item; nothing was pushed. Fix: {fix}, then send it again"


def _require_listed(kind: DeliveryKind, source: str, items: tuple[str, ...]) -> tuple[str, ...]:
    """Refuse before the merge when a named item is not on the List (Opus read round 2, point 3).

    Without this check the change goes to a new separate item, its entry is not on the named item, and each
    rerun stops again with no word about the cause.
    """
    from scripts.production import the_list

    try:
        listed = the_list.change_item_records()
    except (list_records.ListError, OSError) as error:
        raise MergeRecordRefused(f"{kind} {source[:10]}: the List cannot be read ({error}); nothing was pushed") from error
    # Opus read tip 2c, point 8: a host with no List items refuses too; a skipped check made a stray item.
    if not listed:
        # An empty List is a read fault, not a fault of this row: the group stays held.
        raise MergeRecordRefused(f"{kind} {source[:10]}: the List reads as empty; nothing was pushed")
    if missing := [item for item in items if item not in listed]:
        raise DeliveryInputRefused(
            f"{kind} {source[:10]} names {', '.join(missing)}, which is not on the List; nothing was pushed. "
            + "Fix: name an item that is on the List page, or file the item first, then send it again")
    return items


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


def _incoming(repo: Path, source: str, base: str, merge: str = "") -> list[tuple[str, str, str]]:
    incoming = _commits(repo, source, base, merge) if base else []
    if not incoming:
        subject, message = _git(repo, "show", "-s", "--format=%s%x1f%B", source, "--").split("\x1f", 1)
        incoming = [(source, subject, message)]
    return incoming


def _confirmed(source: str, item: str, hidden: NoVisibleChange | None) -> NoVisibleChange | None:
    """A retry keeps the reviewer who confirmed the same No visible change."""
    path = record_path(source, item)
    if hidden is None or not path.is_file():
        return hidden
    try:
        saved = load(path).no_visible_change
    except (OSError, ValueError, KeyError):
        return hidden
    return saved if saved is not None and saved.reviewer and saved.reason == hidden.reason else hidden


def delivery_items(repo: Path, kind: DeliveryKind, source: str, base: str, *, phase: str = "",
                   subject: str = "", list_item: str | None = None) -> tuple[str, ...]:
    """The List items of a delivery; refuse before the merge when it names none."""
    source = _git(repo, "rev-parse", "--verify", f"{source}^{{commit}}").strip()
    incoming = _incoming(repo, source, base)
    items = _delivery_resolve(repo, phase, incoming, [subject, *(row[1] for row in incoming)],
                              list_item=list_item, commit=source, merge_message=subject)
    if not items:
        raise DeliveryInputRefused(refusal(kind, source))
    return _require_listed(kind, source, items)


def own_items(repo: Path, source: str, base: str, items: Sequence[str], *, merge: str = "",
              list_item: str | None = None, merge_message: str = "", queued: Iterable[str] = ()) -> tuple[str, ...]:
    """The saved items of a row that its own work names, for a delivery of source onto base.

    The line saves the items of a row at add, when a joined commit can still be off main. A joined commit that
    base has, or that has its own row in the line (queued), gives its items to its own delivery. A saved
    item always stays when it is list_item (the --list-item of the row) or when merge_message names it. A row with
    only --item has no list_item. All saved items stay only when no saved item is list_item, and neither the own
    work nor merge_message names a saved item.
    """
    if len(items) < 2:
        return tuple(items)
    source = _git(repo, "rev-parse", "--verify", f"{source}^{{commit}}").strip()
    joined = tuple(commit for commit in dict.fromkeys(queued) if commit != source
                   and _step("-C", str(repo), "merge-base", "--is-ancestor", commit, source).returncode == 0)
    named = {item for _, subject, message in _commits(repo, source, base, merge, joined)
             for item in commit_items(subject, message)} | named_work_items((merge_message,), ())
    return tuple(item for item in items if item in named or item == list_item) or tuple(items)


@dataclass(frozen=True)
class _Planned:
    records: tuple[DeliveryRecord, ...]
    incoming: list[tuple[str, str, str]]
    unsaved: tuple[DeliveryRecord, ...]


def _plan_delivery(repo: Path, kind: DeliveryKind, source: str, base: str, merge: str, branch: str, *,
                   phase: str = "", subject: str = "", list_item: str | None = None,
                   items: Sequence[str] = ()) -> _Planned:
    """The records of one delivery, one per List item, not yet saved. Raise MergeRecordRefused when it names none.

    items names the items that the merge group checked for this source. The plan then uses them and does not
    resolve again.
    """
    source = _git(repo, "rev-parse", "--verify", f"{source}^{{commit}}").strip()
    merge = _git(repo, "rev-parse", "--verify", f"{merge}^{{commit}}").strip()
    kept = {record.item: record for record in records_for_merge(merge) if record.source == source}
    incoming = _incoming(repo, source, base, merge)
    messages = [message for _, _, message in incoming]
    if not items:
        items = _delivery_resolve(repo, phase, incoming, [subject, *(row[1] for row in incoming)], list_item=list_item,
                                  commit=source, merge_message=subject)
    if not items and not kept:
        raise MergeRecordRefused(refusal(kind, source))
    missing = tuple(item for item in items if item not in kept)
    if not missing:
        return _Planned(tuple(kept.values()), incoming, ())
    _ = _require_listed(kind, source, missing)
    made = datetime.now(UTC).isoformat(timespec="seconds")
    all_hidden = _no_visible(messages) is not None
    unsaved: list[DeliveryRecord] = []
    for item in missing:
        # The reason on the row of an item comes from the commits of that item.
        own = [message for _, _, message in item_commits(item, incoming)]
        hidden = _no_visible(own) if all_hidden else None
        unsaved.append(DeliveryRecord(source, item, kind, merge, branch, tuple((sha, line) for sha, line, _ in incoming),
                                      _review_lines(messages), _confirmed(source, item, hidden), made, str(repo.resolve())))
    return _Planned((*kept.values(), *unsaved), incoming, tuple(unsaved))


def record_delivery(repo: Path, kind: DeliveryKind, source: str, base: str, merge: str, branch: str, *,
                    phase: str = "", subject: str = "", list_item: str | None = None,
                    items: Sequence[str] = ()) -> tuple[DeliveryRecord, ...]:
    """Write one durable record per List item before main moves. Raise MergeRecordRefused to stop the merge.

    Records that already name this merge stay as they are, so a resume writes only the missing ones.
    """
    planned = _plan_delivery(repo, kind, source, base, merge, branch, phase=phase, subject=subject, list_item=list_item,
                             items=items)
    for record in planned.unsaved:
        save(record)
    return planned.records


def confirm_no_visible_change(source: str, item: str, reason: str, reviewer: str) -> DeliveryRecord:
    """The phase reviewer confirms the No visible change state and is named on the record."""
    if not reason.strip() or not reviewer.strip():
        raise MergeRecordRefused("No visible change needs a reason and the reviewer's name")
    path = record_path(source, item)
    if not path.is_file():
        raise MergeRecordRefused(f"{item} {source[:10]}: no delivery record")
    record = load(path)
    confirmed = DeliveryRecord(record.source, record.item, record.kind, record.merge, record.branch, record.commits,
                               record.review_lines, NoVisibleChange(reason.strip(), reviewer.strip()), record.made_at,
                               record.repo)
    save(confirmed)
    return confirmed


@dataclass(frozen=True)
class Delivery:
    commit: str
    source: str
    kind: DeliveryKind
    subject: str


@dataclass(frozen=True)
class _Found:
    deliveries: list[Delivery]
    tunes: int
    tools: int


# The facts of a commit never change, so the count keeps them and a push reads git only for new commits (List 2607).
WALK_FILE = "delivery_walk.json"


class _SavedWalk(TypedDict):
    brought: dict[str, list[str]]
    files: dict[str, list[str]]
    items: dict[str, dict[str, list[str]]]


class _Walk:
    """What each unit merge brought, the files of each commit and the items of each delivery, kept between counts."""

    def __init__(self, saved: _SavedWalk) -> None:
        self.saved: _SavedWalk = saved
        self.changed: bool = False

    @staticmethod
    def path() -> Path:
        return unit_runs.history_root() / WALK_FILE

    @classmethod
    def read(cls) -> _Walk:
        """One read for each change of the file; a missing or bad file starts empty, and git answers again."""
        path = cls.path()
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = 0
        return _walk_at(path, stamp)

    def save(self) -> None:
        """A failed write loses only time: the next count asks git again."""
        if not self.changed:
            return
        try:
            self.path().parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(self.path(), json.dumps(self.saved) + "\n")
        except OSError as error:
            print(f"merge_records: {self.path()}: not saved ({error})", file=sys.stderr)

    def brought(self, repo: Path, merge: str, parents: Sequence[str]) -> list[str]:
        if (found := self.saved["brought"].get(merge)) is None:
            found = self.saved["brought"][merge] = _git(repo, "rev-list", parents[1], f"^{parents[0]}", "--").split()
            self.changed = True
        return found

    def items(self, repo: Path, commit: str, subject: str, kind: DeliveryKind) -> dict[str, list[str]]:
        if (found := self.saved["items"].get(commit)) is None:
            found = self.saved["items"][commit] = _visible_items(repo, commit, subject, kind)
            self.changed = True
        return found

    def files(self, repo: Path, sha: str) -> list[str]:
        if (found := self.saved["files"].get(sha)) is None:
            found = self.saved["files"][sha] = _git(repo, "show", "--no-renames", "--name-only", "--format=", sha,
                                                    "--").split()
            self.changed = True
        return found


@lru_cache(maxsize=1)
def _walk_at(path: Path, _stamp: int) -> _Walk:
    saved: _SavedWalk = {"brought": {}, "files": {}, "items": {}}
    try:
        loaded = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return _Walk(saved)
    for key in saved:
        if isinstance(value := loaded.get(key), dict):
            saved[key] = cast(dict[str, list[str]], value)
    return _Walk(saved)


def _writes_only(repo: Path, sha: str, allowed: Callable[[str], bool], walk: _Walk | None = None) -> bool:
    """A tune or tool commit changes only the files its tool writes; the subject alone does not make a commit one.

    With no rename detection, a rename names both paths, so a file moved into config/ is no config-only change.
    """
    changed = (walk or _Walk.read()).files(repo, sha)
    return bool(changed) and all(allowed(path) for path in changed)


def _config_file(path: str) -> bool:
    return path.startswith(CONFIG_FOLDER)


def _production_document(path: str) -> bool:
    return path.endswith(MARKDOWN)


def _tool_commit(repo: Path, sha: str, subject: str, walk: _Walk | None = None) -> bool:
    """The tool class follows what the tool writes, not config/ alone (review finding 1)."""
    if _CONFIG_TOOL.match(subject):
        return _writes_only(repo, sha, _config_file, walk)
    return bool(_PRODUCTION_TOOL.match(subject)) and _writes_only(repo, sha, _production_document, walk)


def _deliveries(repo: Path, revisions: Sequence[str]) -> _Found:
    """Each delivery once: every unit merge, and every other commit that no unit merge brought in.

    The walk is not first-parent: fast tracks and tunes reach main as second parents of sync merges.
    A merge with any other subject delivers its commits one by one, so each needs its own record.
    """
    log = _git(repo, "log", "--format=%H%x1f%P%x1f%s", *revisions, "--")
    rows = [line.split("\x1f", 2) for line in log.splitlines()]
    found: dict[str, Delivery] = {}
    brought: set[str] = set()
    walk = _Walk.read()
    for sha, parents, subject in rows:
        parent = parents.split()
        if len(parent) > 1 and _UNIT_MERGE.match(subject):
            found[sha] = Delivery(sha, parent[1], DeliveryKind.MERGE, subject)
            brought.update(walk.brought(repo, sha, parent))
    # A unit branch that merged a newer main brings fast tracks and tunes that main got on its own.
    brought -= {sha for sha, _, subject in rows if _FAST_TRACK.match(subject) or _TUNE.match(subject)}
    tunes = tools = 0
    for sha, parents, subject in rows:
        if len(parents.split()) > 1 or sha in brought:
            continue
        if _TUNE.match(subject) and _writes_only(repo, sha, _config_file, walk):
            tunes += 1
        elif _tool_commit(repo, sha, subject, walk):
            tools += 1
        else:
            kind = (DeliveryKind.REVERT if _REVERT.match(subject) else DeliveryKind.FAST_TRACK
                    if _FAST_TRACK.match(subject) else DeliveryKind.DIRECT)
            found[sha] = Delivery(sha, sha, kind, subject)
    walk.save()
    return _Found(list(found.values()), tunes, tools)


def deliveries(repo: Path, since: str, branch: str = "origin/main") -> list[Delivery]:
    """Each delivery to main since a date. Tune commits publish approved config values and are no delivery."""
    return _deliveries(repo, (_since(since), branch)).deliveries


class _Index:
    """The saved records by source hash and by merge hash."""

    def __init__(self, saved: Sequence[DeliveryRecord]) -> None:
        self.by_source: dict[str, list[DeliveryRecord]] = {}
        self.by_merge: dict[str, list[DeliveryRecord]] = {}
        for record in saved:
            self.by_source.setdefault(record.source, []).append(record)
            self.by_merge.setdefault(record.merge, []).append(record)

    def find(self, delivery: Delivery) -> list[DeliveryRecord]:
        """The records of one delivery. A merge record must name this merge; a retry's old merge hash is no match."""
        found = self.by_source.get(delivery.source, []) + self.by_merge.get(delivery.commit, [])
        if delivery.kind is DeliveryKind.MERGE:
            found = [record for record in found if record.merge == delivery.commit]
        return list({(record.source, record.item): record for record in found}.values())


@dataclass(frozen=True)
class Count:
    deliveries: int
    entries: int
    no_visible: int
    tunes: int
    tools: int
    missing: tuple[Delivery, ...]
    unresolved: tuple[DeliveryRecord, ...]
    duplicates: tuple[str, ...]
    not_added: tuple[DeliveryRecord, ...] = ()
    off_main: tuple[DeliveryRecord, ...] = ()

    def bad(self) -> int:
        return (len(self.missing) + len(self.unresolved) + len(self.duplicates) + len(self.not_added)
                + len(self.off_main))


def _added(record: DeliveryRecord, published: Collection[tuple[str, str]]) -> bool:
    return change_review.entry_added(published, record.item, record.merge)


def count(repo: Path, since: str, saved: Sequence[DeliveryRecord] | None = None, *, branch: str = "origin/main",
          published: Collection[tuple[str, str]] | None = None, wait: timedelta | None = None) -> Count:
    """Compare every delivery to main since a date with the stored records. Tune commits are their own class.

    With published (each item and merge hash on a change list), each record of a change on main must have its
    entry on its item, and an entry whose merge is still not on main after wait is named (List 2607).
    """
    stored = records() if saved is None else list(saved)
    index = _Index(stored)
    not_added: list[DeliveryRecord] = []
    entries = no_visible = 0
    missing: list[Delivery] = []
    unresolved: list[DeliveryRecord] = []
    duplicates: list[str] = []
    walked = _deliveries(repo, (_since(since), branch))
    found_deliveries = walked.deliveries
    for delivery in found_deliveries:
        found = index.find(delivery)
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
        if published is not None:
            not_added.extend(record for record in found if not _added(record, published))
    off_main: list[DeliveryRecord] = []
    if published is not None and wait is not None:
        cutoff = datetime.now(UTC) - wait
        # One walk of main since the date answers most records; git asks only about the rest (List 2607).
        start = datetime.fromisoformat(f"{since}T00:00:00").astimezone(UTC) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", since) else None
        # The walk answers for origin/main only, the branch that change_review.on_main reads.
        on_main = set(_main_since(repo, since, branch)) if branch == "origin/main" else set[str]()
        off_main = [record for record in stored if record.repo and _added(record, published)
                    and (start is None or datetime.fromisoformat(record.made_at) >= start)
                    and datetime.fromisoformat(record.made_at) < cutoff and record.merge not in on_main
                    and not change_review.on_main(Path(record.repo), record.merge)]
    return Count(len(found_deliveries) + walked.tunes + walked.tools, entries, no_visible, walked.tunes, walked.tools,
                 tuple(missing), tuple(unresolved), tuple(duplicates), tuple(not_added), tuple(off_main))


def _plan_commit(repo: Path, kind: DeliveryKind, commit: str, branch: str, item: str = "") -> _Planned:
    """Plan the records of one delivery commit; a merge records its second parent's commits."""
    parents = _git(repo, "rev-list", "--parents", "-n", "1", commit, "--").split()
    source, base = (parents[2], parents[1]) if len(parents) > 2 else (parents[0], parents[1] if len(parents) > 1 else "")
    return _plan_delivery(repo, kind, source, base, parents[0], branch, phase=item.lower(),
                          subject=_git(repo, "show", "-s", "--format=%B", commit, "--"))


def record_commit(repo: Path, kind: DeliveryKind, commit: str, branch: str, item: str = "") -> tuple[DeliveryRecord, ...]:
    """Record one delivery commit; a merge records its second parent's commits."""
    planned = _plan_commit(repo, kind, commit, branch, item)
    for record in planned.unsaved:
        save(record)
    return planned.records


def unchecked(repo: Path, delivery: Delivery, published: Collection[tuple[str, str]]) -> tuple[str, ...]:
    """The List items of a delivery with no record that have a visible change and no entry for it (List 2607).

    A commit with a visible change names its item in its item line, or the merge phase names it (l123).
    A delivery that names no List item, or whose commits have no visible change, needs no entry.
    A commit that reached main inside another merge is covered by the entry of that merge.
    """
    walk = _Walk.read()
    changes = walk.items(repo, delivery.commit, delivery.subject, delivery.kind)
    walk.save()
    return tuple(sorted(item for item, shas in changes.items()
                        if not change_review.entry_added(published, item, delivery.commit)
                        and not all(any(key == item and _contains(repo, merge, sha) for key, merge in published)
                                    for sha in shas)))


def _visible_items(repo: Path, commit: str, subject: str, kind: DeliveryKind) -> dict[str, list[str]]:
    """Each List item of a delivery with the commits whose visible change it names, newest first.

    A commit names its item in its item line, or the merge phase names it (l123).
    """
    parents = _git(repo, "rev-list", "--parents", "-n", "1", commit, "--").split()
    span = [f"{parents[1]}..{parents[2]}"] if len(parents) > 2 else ["-1", commit]
    phase = _MERGE_PHASE.match(subject) if kind is DeliveryKind.MERGE else None
    from_phase = phase_item(phase[1]) if phase else ""
    changes: dict[str, list[str]] = {}
    for row in _git(repo, "log", "--format=%H%x1f%B%x1e", *span, "--").split("\x1e"):
        sha, _, message = row.strip().partition("\x1f")
        if not any(isinstance(entry, change_review.Visible) for entry in change_review.entries(message)):
            continue
        named = {item.identity for item in explicit_work_items([message])} or ({from_phase} if from_phase else set())
        for item in named:
            changes.setdefault(item, []).append(sha)
    return changes


def _fills(repo: Path, wanted: Sequence[DeliveryRecord]) -> tuple[tuple[str, str, str], ...]:
    """(merge, item, commit) for each record on main whose entry takes the unit line of a commit (List 2607).

    The entry of a change with no checkpoint takes the title and steps of the Change-Review line of its commit.
    """
    found: list[tuple[str, str, str]] = []
    for record in wanted:
        if record.no_visible_change is not None:
            continue
        subject = _git(repo, "log", "-1", "--format=%s", record.merge, "--").strip()
        shas = _visible_items(repo, record.merge, subject, record.kind).get(record.item, [])
        found.extend((record.merge, record.item, sha) for sha in shas)
    return tuple(found)


def _contains(repo: Path, merge: str, commit: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, merge], capture_output=True,
                          check=False).returncode == 0


@dataclass(frozen=True)
class Backfill:
    """One delivery on main with no record: the records it gets, or why it gets none.

    foreign names its commits whose own item trailer names another item. fast_tracks names its fast-track commits.
    Read both before a write: such a commit can belong to another delivery.
    """
    delivery: Delivery
    records: tuple[DeliveryRecord, ...] = ()
    foreign: tuple[str, ...] = ()
    fast_tracks: tuple[str, ...] = ()
    refused: str = ""


def _backfill_one(repo: Path, delivery: Delivery) -> Backfill:
    # A merge names its phase, as merge_checkpoint passed it to the record.
    phase = _MERGE_PHASE.match(delivery.subject) if delivery.kind is DeliveryKind.MERGE else None
    try:
        planned = _plan_commit(repo, delivery.kind, delivery.commit, "main", phase[1] if phase else "")
    except MergeRecordRefused as error:
        return Backfill(delivery, refused=str(error))
    items = {record.item for record in planned.records}
    foreign: list[str] = []
    fast_tracks: list[str] = []
    for sha, subject, message in planned.incoming:
        own = commit_items(subject, message)
        if own and not items.intersection(own):
            foreign.append(sha)
        # A fast track is flagged inside another delivery; its own delivery is no surprise.
        if _FAST_TRACK.match(subject) and sha != delivery.commit:
            fast_tracks.append(sha)
    return Backfill(delivery, planned.records, tuple(foreign), tuple(fast_tracks))


def backfill(repo: Path, since: str, *, write: bool, branch: str = "origin/main",
             saved: Sequence[DeliveryRecord] | None = None) -> list[Backfill]:
    """Plan a record for each delivery to main since a date that has none; with write, save the planned records.

    Without write this is the rehearsal: it lists each record and saves nothing.
    """
    index = _Index(records() if saved is None else saved)
    planned = [_backfill_one(repo, delivery) for delivery in deliveries(repo, since, branch)
               if not index.find(delivery)]
    if write:
        for row in planned:
            for record in row.records:
                # List 2649: only a backfilled record's row can close as "before Dec 10, no check".
                save(replace(record, backfilled=True))
    return planned


def backfill_report(rows: Sequence[Backfill], *, write: bool) -> list[str]:
    lines: list[str] = []
    for row in rows:
        head = f"{row.delivery.kind}\t{row.delivery.commit[:10]}\t{row.delivery.subject}"
        if row.refused:
            lines.append(f"{head}\trefused: {row.refused}")
            continue
        items = ",".join(record.item for record in row.records)
        commits = len(row.records[0].commits) if row.records else 0
        notes = [f"foreign: {' '.join(sha[:10] for sha in row.foreign)}"] if row.foreign else []
        notes += [f"fast-track: {' '.join(sha[:10] for sha in row.fast_tracks)}"] if row.fast_tracks else []
        lines.append("\t".join([head, items, f"{commits} commit(s)", *notes]))
    saved = sum(len(row.records) for row in rows)
    refused = sum(1 for row in rows if row.refused)
    flagged = sum(1 for row in rows if row.foreign or row.fast_tracks)
    verb = "saved" if write else "would save"
    lines.append(f"{len(rows)} delivery(s) with no record: {verb} {saved} record(s); {refused} refused; "
                 + f"{flagged} with foreign or fast-track commits")
    return lines


# List 2649 form (b): nate's verdict for a backfilled entry whose merge gave no Visible line.
EARLIER_VERDICT = "before Dec 10, no check"


@dataclass(frozen=True)
class EntryAdd:
    """One saved record with no entry on its item. open: its row stays in To review.

    Only a backfilled record with no Visible line gets a closed row; a record of a merge tool keeps its row open.
    """

    record: DeliveryRecord
    open: bool


def entries_to_add(repo: Path, since: str, *, branch: str = "origin/main",
                   saved: Sequence[DeliveryRecord] | None = None) -> list[EntryAdd]:
    """List 2649: each record of a delivery to main since a date whose item has no entry for that merge."""
    # The rows go on the list oldest first, as add_changes adds them.
    order = {sha: place for place, sha in enumerate(_main_since(repo, since, branch))}
    have = change_review.entry_keys()
    found = [record for record in (records() if saved is None else saved)
             if record.merge in order and not _added(record, have)]
    return [EntryAdd(record, bool(record.review_lines) or not record.backfilled) for record in sorted(found, key=lambda record: order[record.merge])]


@dataclass(frozen=True)
class AddedEntries:
    """List 2649: the add-entries report. missing names each record whose entry is not on its item."""
    lines: list[str]
    missing: tuple[str, ...]


def _unrecorded(repo: Path, since: str, branch: str) -> list[DeliveryRecord]:
    """The records that the changes of count's rule need: each delivery with no record that unchecked names.

    count and add-entries use one rule, so a change that count names gets its entry here (List 2607).
    """
    index = _Index(records())
    published = change_review.entry_keys()
    planned: list[DeliveryRecord] = []
    for delivery in deliveries(repo, since, branch):
        if index.find(delivery) or not (items := unchecked(repo, delivery, published)):
            continue
        for item in items:
            planned.extend(record for record in _plan_commit(repo, delivery.kind, delivery.commit, "main", item).unsaved
                           if record.item == item)
    return planned


@item_changes.session
def add_entries(repo: Path, production: Path, since: str, *, write: bool,
                branch: str = "origin/main") -> AddedEntries:
    """List 2649: add the entry of each record with none; without write this is the rehearsal and changes nothing.

    The rehearsal runs the same write on copies of the lists and reports each row it writes there.
    A record with Visible lines gets an open row. The backfill tool closes the row of each backfilled record with
    no Visible line as EARLIER_VERDICT, with no verdict exchange. A merge tool's record keeps its row open.
    Each row goes to the list of its merge's producer, as at a main push; production is the list for a merge
    with no known producer. A rerun closes rows that a stop left open.
    The report names only rows that were written, and each record whose entry is still not on its item.
    """
    planned = _unrecorded(repo, since, branch)
    if write:
        for record in planned:
            save(record)
    pending = entries_to_add(repo, since, branch=branch, saved=None if write else [*records(), *planned])
    main_order = _main_since(repo, since, branch)
    on_main = set(main_order)
    # An entry with no check steps takes them from the unit line of its commit: new entries and entries already added.
    unfilled = change_review.unfilled_entries()
    blank = [record for record in (records() if write else [*records(), *planned]) if record.merge in on_main
             and (record.item, record.merge[:change_review.SHORT]) in unfilled]
    fills = _fills(repo, [*(row.record for row in pending), *blank])
    place = {sha: index for index, sha in enumerate(main_order)}
    merges = tuple(sorted(dict.fromkeys([*(row.record.merge for row in pending), *(merge for merge, _, _ in fills)]),
                          key=lambda merge: place.get(merge, -1)))
    backfilled = {(record.item, record.merge[:change_review.SHORT]) for record in records()
                  if record.backfilled and record.merge in on_main and not record.review_lines}
    day = change_review.now().date()
    selection = change_review.AddBeforePush(merges, fills)
    before = _row_ids()
    if not write:
        with tempfile.TemporaryDirectory() as folder, planned_records(planned):
            rehearsal = change_review.ListRehearsal.of(Path(folder))
            written = (change_review.list_ready_rows(repo, production, "main", selection=selection, rehearsal=rehearsal)
                       if merges else [])
            closed = change_review.close_backfilled_entries(backfilled, EARLIER_VERDICT, production, day, write=False,
                                                            folder=rehearsal.folder)
            rows = _written_rows(written, rehearsal.copy)
            missing = _missing(pending, change_review.entry_keys(rehearsal.paths()))
        return AddedEntries(_entry_report(len(pending), rows, before, closed, missing, write=False), missing)
    written = change_review.list_ready_rows(repo, production, "main", selection=selection) if merges else []
    closed = change_review.close_backfilled_entries(backfilled, EARLIER_VERDICT, production, day)
    missing = _missing(pending, change_review.entry_keys())
    return AddedEntries(_entry_report(len(pending), _written_rows(written, lambda path: path), before, closed,
                                      missing, write=True), missing)


def _written_rows(written: Sequence[change_review.WrittenReviewRow],
                  saved: Callable[[Path], Path]) -> list[tuple[str, dict[str, str]]]:
    """Each written row as its list and its saved cells. saved gives the file that holds a list's rows."""
    numbers: dict[Path, set[str]] = {}
    for row in written:
        numbers.setdefault(row.list_path, set()).add(change_review.row_id(row.markdown))
    found: list[tuple[str, dict[str, str]]] = []
    for path, ids in numbers.items():
        owner = path.stem.removeprefix(change_review.PREFIX)
        found.extend((owner, row) for row in change_review.review_rows(saved(path)) if row.get("#") in ids)
    return found


def _row_ids() -> set[str]:
    """Each row on a change list as owner/number: a written row with one of these numbers was filled, not added."""
    folder = change_review.lists_directory()
    return {item_changes.qualified(path.stem.removeprefix(change_review.PREFIX), row["#"])
            for path in {*folder.glob(change_review.PREFIX + "*.md"), *item_changes.paths(folder)}
            for row in change_review.review_rows(path) if row.get("#")}


def _missing(pending: Sequence[EntryAdd], keys: Collection[tuple[str, str]]) -> tuple[str, ...]:
    return tuple(f"{row.record.item} {row.record.merge[:10]}" for row in pending if not _added(row.record, keys))


def _entry_report(wanted: int, rows: Sequence[tuple[str, dict[str, str]]], before: Collection[str],
                  closed: Sequence[str], missing: Sequence[str], *, write: bool) -> list[str]:
    """One line for each written row, then the totals and the missing entries.

    A row is filled when its number was on the list before the run, else added; Reviewed when the close moves it.
    """
    shut = set(closed)
    lines: list[str] = []
    filled = 0
    for owner, row in rows:
        key = item_changes.qualified(owner, row["#"])
        state = "Reviewed" if key in shut or row.get("Verdict") else "open"
        kind = "filled" if key in before else "added"
        filled += kind == "filled"
        lines.append(f"{kind}\t{state}\t{key}\t{row.get(change_review.ITEM, '')}\t{row.get('Merged', '')}\t"
                     + row.get('Change', ''))
    verb, fill_verb = ("added", "filled") if write else ("would add", "would fill")
    lines.append(f"{wanted} entry(s) not added: {verb} {len(rows) - filled} row(s); {fill_verb} {filled} row(s); "
                 + f"{'closed' if write else 'a write would close'} {len(closed)} row(s) as {EARLIER_VERDICT}: "
                 + (", ".join(closed) or "none"))
    lines.append(f"{len(missing)} entry(s) still not on their item: " + (", ".join(missing) or "none"))
    return lines


def _main_since(repo: Path, since: str, branch: str) -> list[str]:
    """Each commit on the branch since a date, oldest first: a record's merge is one of them when it is on main."""
    return _git(repo, "rev-list", "--reverse", _since(since), branch, "--").split()


def _since(since: str) -> str:
    """The git date limit from the start of the day. git reads a bare date at the present time of day (List 2649)."""
    return f"--since={since} 00:00:00" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", since) else f"--since={since}"


def report(result: Count) -> list[str]:
    lines = [f"deliveries {result.deliveries} = entries {result.entries} + {NO_VISIBLE_CHANGE} {result.no_visible}"
             + f" + tune {result.tunes} + tool {result.tools}; missing {len(result.missing)}, unresolved {len(result.unresolved)}, duplicates {len(result.duplicates)}"]
    lines.extend(f"missing: {row.kind} {row.commit[:10]} {row.subject}" for row in result.missing)
    lines.extend(f"unresolved: {row.item} {row.source[:10]} {NO_VISIBLE_CHANGE} waits for its reviewer"
                 for row in result.unresolved)
    lines.extend(f"duplicate: {sha[:10]}" for sha in result.duplicates)
    lines.extend(f"a change is not added to its item: {row.item} {row.merge[:10]} {row.words()}" for row in result.not_added)
    lines.extend(f"a change is on its item but not on main: {row.item} {row.merge[:10]} {row.words()}"
                 for row in result.off_main)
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
    filling = commands.add_parser("backfill", help="plan, or with --write save, a record for each delivery with none")
    _ = filling.add_argument("--since", required=True)
    _ = filling.add_argument("--write", action="store_true")
    _ = filling.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    entering = commands.add_parser("add-entries", help="List 2649: rehearse, or with --write add, each missing entry")
    _ = entering.add_argument("--since", required=True)
    _ = entering.add_argument("--production", required=True, help="the showrunner whose list gets the rows")
    _ = entering.add_argument("--write", action="store_true")
    _ = entering.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    hidden = commands.add_parser("no-visible-change")
    _ = hidden.add_argument("--source", required=True)
    _ = hidden.add_argument("--item", required=True)
    _ = hidden.add_argument("--reason", required=True)
    _ = hidden.add_argument("--reviewer", required=True)
    options = parser.parse_args(argv)
    try:
        command = cast(str, options.command)
        if command == "count":
            # The count reads origin/main, so it fetches main first (review nit 9).
            _ = _git(cast(Path, options.repo), "fetch", "-q", "origin", "main")
            minutes = conf.read("change_review").whole("entry_main_wait_minutes")
            result = count(cast(Path, options.repo), cast(str, options.since), published=change_review.entry_keys(),
                           wait=timedelta(minutes=minutes))
            print("\n".join(report(result)))
            return 1 if result.bad() else 0
        if command == "backfill":
            # The plan reads origin/main, so it fetches main first, as the count does.
            _ = _git(cast(Path, options.repo), "fetch", "-q", "origin", "main")
            writing = cast(bool, options.write)
            print("\n".join(backfill_report(backfill(cast(Path, options.repo), cast(str, options.since), write=writing),
                                             write=writing)))
            return 0
        if command == "add-entries":
            _ = _git(cast(Path, options.repo), "fetch", "-q", "origin", "main")
            added = add_entries(cast(Path, options.repo), change_review.production_doc(cast(str, options.production)),
                                cast(str, options.since), write=cast(bool, options.write))
            print("\n".join(added.lines))
            return 1 if added.missing else 0
        if command == "record":
            item = cast(str, options.item)
            if item and not re.fullmatch(r"L[1-9][0-9]*", item):
                raise MergeRecordRefused("--item needs one List item such as L123")
            saved = record_commit(cast(Path, options.repo), DeliveryKind(cast(str, options.kind)), cast(str, options.commit),
                                  cast(str, options.branch), item)
            print("\n".join(f"recorded {row.kind} {row.item} {row.source[:10]}: {row.words()}" for row in saved))
            return 0
        record = confirm_no_visible_change(cast(str, options.source), cast(str, options.item),
                                           cast(str, options.reason), cast(str, options.reviewer))
        print(f"{record.item} {record.source[:10]}: {NO_VISIBLE_CHANGE} confirmed by {record.no_visible_change.reviewer if record.no_visible_change else ''}")
        return 0
    except (MergeRecordRefused, change_review.ChangeReviewError) as error:
        print(f"merge_records: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
