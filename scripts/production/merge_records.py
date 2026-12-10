#!/usr/bin/env python3
"""One record per delivery to main, written before main moves (List 2607).

Every merge, fast-track, join of a production branch and revert writes its record through record_delivery.
The record is keyed by the full source hash and its List item, so a retry replaces it and never makes a second one.
A failed write raises, and the caller stops before the push.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from scripts.lib import conf
from scripts.production import change_review, showrunners, staff
from scripts.production.delivery_store import NO_VISIBLE_CHANGE as NO_VISIBLE_CHANGE
from scripts.production.delivery_store import DeliveryKind as DeliveryKind
from scripts.production.delivery_store import DeliveryRecord as DeliveryRecord
from scripts.production.delivery_store import MergeRecordRefused as MergeRecordRefused
from scripts.production.delivery_store import NoVisibleChange as NoVisibleChange
from scripts.production.delivery_store import load, record_path, records_for_merge, save
from scripts.production.delivery_store import records as records
_PHASE_ITEM = re.compile(r"^(?!l10n)l([1-9][0-9]*)(?![0-9])", re.IGNORECASE)  # l10n is localization, not List 10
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


def _step(*arguments: str) -> subprocess.CompletedProcess[str]:
    """One git step; a step past git_step_timeout_seconds refuses the record, so main does not move."""
    try:
        return change_review.git_step(*arguments)
    except change_review.ChangeReviewError as error:
        raise MergeRecordRefused(str(error)) from error


def _git(repo: Path, *arguments: str) -> str:
    result = _step("-C", str(repo), *arguments)
    if result.returncode:
        raise MergeRecordRefused(f"git {' '.join(arguments)}: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def _resolves(repo: Path, ref: str) -> bool:
    return _step("-C", str(repo), "rev-parse", "--verify", "-q", f"{ref}^{{commit}}").returncode == 0


def _main_inputs(repo: Path, merge: str) -> tuple[str, ...]:
    """The main history that reached main without this merge, read from the commit graph alone.

    Before the merge is on main, that is all of main. After, it is each parent of a commit between the
    merge and main that is not itself on that path: later syncs of main and fast tracks. Both give the
    same cut, so each write of one merge lists the same commits, and no merge subject is read.
    """
    if not _resolves(repo, PUBLISHED):
        return ()
    if not merge or _step("-C", str(repo), "merge-base", "--is-ancestor", merge, PUBLISHED).returncode:
        return (PUBLISHED,)
    lines = _git(repo, "rev-list", "--parents", "--ancestry-path", f"{merge}..{PUBLISHED}", "--").splitlines()
    path = {line.split()[0] for line in lines}
    side = {parent for line in lines for parent in line.split()[1:]} - path - {merge}
    # Main can move to this merge by fast-forward, so a fast track can reach main only through it.
    # Its own record names it, and so does the record of each other merge.
    side.update(record.merge for record in records() if record.merge != merge and _resolves(repo, record.merge))
    return tuple(sorted(side))


def _commits(repo: Path, source: str, base: str, merge: str = "") -> list[tuple[str, str, str]]:
    """The incoming commits as (hash, subject, message), oldest first, without work that main got on its own.

    A unit branch that merged a newer main carries that main's commits; they belong to other deliveries.
    """
    excluded = (f"^{ref}" for ref in _main_inputs(repo, merge))
    log = _git(repo, "log", "--reverse", "--no-merges", "--format=%x1e%H%x1f%s%x1f%B", source, f"^{base}", *excluded, "--")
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


def _require_listed(kind: DeliveryKind, source: str, items: tuple[str, ...]) -> tuple[str, ...]:
    """Refuse before the merge when a named item is not on the List (Opus read round 2, point 3).

    Without this check the change goes to a new separate item, its entry is not on the named item, and each
    rerun stops again with no word about the cause.
    """
    from scripts.production import the_list

    try:
        listed = the_list.change_item_records()
    except (the_list.ListError, OSError) as error:
        raise MergeRecordRefused(f"{kind} {source[:10]}: the List cannot be read ({error}); nothing was pushed") from error
    # Opus read tip 2c, point 8: a host with no List items refuses too; a skipped check made a stray item.
    if missing := [item for item in items if item not in listed]:
        raise MergeRecordRefused(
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
                   subject: str = "") -> tuple[str, ...]:
    """The List items of a delivery; refuse before the merge when it names none."""
    incoming = _incoming(repo, source, base)
    items = resolve_items(phase, [message for _, _, message in incoming], [subject, *(row[1] for row in incoming)])
    if not items:
        raise MergeRecordRefused(refusal(kind, source))
    return _require_listed(kind, source, items)


@dataclass(frozen=True)
class _Planned:
    records: tuple[DeliveryRecord, ...]
    incoming: list[tuple[str, str, str]]
    kept: bool


def _plan_delivery(repo: Path, kind: DeliveryKind, source: str, base: str, merge: str, branch: str, *,
                   phase: str = "", subject: str = "") -> _Planned:
    """The records of one delivery, one per List item, not yet saved. Raise MergeRecordRefused when it names none."""
    source = _git(repo, "rev-parse", "--verify", f"{source}^{{commit}}").strip()
    merge = _git(repo, "rev-parse", "--verify", f"{merge}^{{commit}}").strip()
    if kept := tuple(record for record in records_for_merge(merge) if record.source == source):
        return _Planned(kept, [], True)
    incoming = _incoming(repo, source, base, merge)
    messages = [message for _, _, message in incoming]
    items = resolve_items(phase, messages, [subject, *(row[1] for row in incoming)])
    if not items:
        raise MergeRecordRefused(refusal(kind, source))
    _ = _require_listed(kind, source, items)
    made = datetime.now(UTC).isoformat(timespec="seconds")
    hidden = _no_visible(messages)
    return _Planned(tuple(DeliveryRecord(source, item, kind, merge, branch, tuple((sha, line) for sha, line, _ in incoming),
                                         _review_lines(messages), _confirmed(source, item, hidden), made,
                                         str(repo.resolve()))
                          for item in items), incoming, False)


def record_delivery(repo: Path, kind: DeliveryKind, source: str, base: str, merge: str, branch: str, *,
                    phase: str = "", subject: str = "") -> tuple[DeliveryRecord, ...]:
    """Write one durable record per List item before main moves. Raise MergeRecordRefused to stop the merge.

    Records that already name this merge stay as they are, so a resume never rewrites them.
    """
    planned = _plan_delivery(repo, kind, source, base, merge, branch, phase=phase, subject=subject)
    if not planned.kept:
        for record in planned.records:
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


def _writes_only(repo: Path, sha: str, allowed: Callable[[str], bool]) -> bool:
    """A tune or tool commit changes only the files its tool writes; the subject alone does not make a commit one.

    With no rename detection, a rename names both paths, so a file moved into config/ is no config-only change.
    """
    changed = _git(repo, "show", "--no-renames", "--name-only", "--format=", sha, "--").split()
    return bool(changed) and all(allowed(path) for path in changed)


def _config_file(path: str) -> bool:
    return path.startswith(CONFIG_FOLDER)


def _production_document(path: str) -> bool:
    return path.endswith(MARKDOWN)


def _tool_commit(repo: Path, sha: str, subject: str) -> bool:
    """The tool class follows what the tool writes, not config/ alone (review finding 1)."""
    if _CONFIG_TOOL.match(subject):
        return _writes_only(repo, sha, _config_file)
    return bool(_PRODUCTION_TOOL.match(subject)) and _writes_only(repo, sha, _production_document)


def _deliveries(repo: Path, revisions: Sequence[str]) -> _Found:
    """Each delivery once: every unit merge, and every other commit that no unit merge brought in.

    The walk is not first-parent: fast tracks and tunes reach main as second parents of sync merges.
    A merge with any other subject delivers its commits one by one, so each needs its own record.
    """
    log = _git(repo, "log", "--format=%H%x1f%P%x1f%s", *revisions, "--")
    rows = [line.split("\x1f", 2) for line in log.splitlines()]
    found: dict[str, Delivery] = {}
    brought: set[str] = set()
    for sha, parents, subject in rows:
        parent = parents.split()
        if len(parent) > 1 and _UNIT_MERGE.match(subject):
            found[sha] = Delivery(sha, parent[1], DeliveryKind.MERGE, subject)
            brought.update(_git(repo, "rev-list", parent[1], f"^{parent[0]}", "--").split())
    # A unit branch that merged a newer main brings fast tracks and tunes that main got on its own.
    brought -= {sha for sha, _, subject in rows if _FAST_TRACK.match(subject) or _TUNE.match(subject)}
    tunes = tools = 0
    for sha, parents, subject in rows:
        if len(parents.split()) > 1 or sha in brought:
            continue
        if _TUNE.match(subject) and _writes_only(repo, sha, _config_file):
            tunes += 1
        elif _tool_commit(repo, sha, subject):
            tools += 1
        else:
            kind = (DeliveryKind.REVERT if _REVERT.match(subject) else DeliveryKind.FAST_TRACK
                    if _FAST_TRACK.match(subject) else DeliveryKind.DIRECT)
            found[sha] = Delivery(sha, sha, kind, subject)
    return _Found(list(found.values()), tunes, tools)


def deliveries(repo: Path, since: str, branch: str = "origin/main") -> list[Delivery]:
    """Each delivery to main since a date. Tune commits publish approved config values and are no delivery."""
    return _deliveries(repo, (f"--since={since}", branch)).deliveries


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
    walked = _deliveries(repo, (f"--since={since}", branch))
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
        off_main = [record for record in stored if record.repo and _added(record, published)
                    and datetime.fromisoformat(record.made_at) < cutoff
                    and not change_review.on_main(Path(record.repo), record.merge)]
    return Count(len(found_deliveries) + walked.tunes + walked.tools, entries, no_visible, walked.tunes, walked.tools,
                 tuple(missing), tuple(unresolved), tuple(duplicates), tuple(not_added), tuple(off_main))


MAIN_REF = "refs/heads/main"
_NO_COMMIT = "0" * 40
_REMOTE_URL = re.compile(r"^[^/]+://|^[^/:]+:")


def _main_pushes(url: str, updates: Iterable[str]) -> list[tuple[str, str]]:
    """The (new, old) commits of each update to main. A push to a local path, such as a test origin, is free."""
    if url.startswith("file://") or not _REMOTE_URL.match(url):
        return []
    return [(words[1], words[3]) for words in (update.split() for update in updates)
            if len(words) == 4 and words[2] == MAIN_REF and words[1] != _NO_COMMIT]


def unrecorded_pushes(repo: Path, url: str, updates: Iterable[str],
                      saved: Sequence[DeliveryRecord] | None = None) -> list[Delivery]:
    """The deliveries a push to main carries with no record. A push to a local path, such as a test origin, is free."""
    index: _Index | None = None
    missing: list[Delivery] = []
    for tip, old in _main_pushes(url, updates):
        index = index or _Index(records() if saved is None else saved)
        revisions = (tip,) if old == _NO_COMMIT else (f"{old}..{tip}",)
        missing.extend(delivery for delivery in _deliveries(repo, revisions).deliveries if not index.find(delivery))
    return missing


def _plan_commit(repo: Path, kind: DeliveryKind, commit: str, branch: str, item: str = "") -> _Planned:
    """Plan the records of one delivery commit; a merge records its second parent's commits."""
    parents = _git(repo, "rev-list", "--parents", "-n", "1", commit, "--").split()
    source, base = (parents[2], parents[1]) if len(parents) > 2 else (parents[0], parents[1] if len(parents) > 1 else "")
    return _plan_delivery(repo, kind, source, base, parents[0], branch, phase=item.lower(),
                          subject=_git(repo, "show", "-s", "--format=%B", commit, "--"))


def record_commit(repo: Path, kind: DeliveryKind, commit: str, branch: str, item: str = "") -> tuple[DeliveryRecord, ...]:
    """Record one delivery commit; a merge records its second parent's commits."""
    planned = _plan_commit(repo, kind, commit, branch, item)
    if not planned.kept:
        for record in planned.records:
            save(record)
    return planned.records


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
        own = resolve_items("", [message], [subject])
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
                save(record)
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
    """One saved record with no entry on its item. open: it has Visible lines, so its row stays in To review."""

    record: DeliveryRecord
    open: bool


def entries_to_add(repo: Path, since: str, *, branch: str = "origin/main",
                   saved: Sequence[DeliveryRecord] | None = None) -> list[EntryAdd]:
    """List 2649: each record of a delivery to main since a date whose item has no entry for that merge."""
    on_main = [delivery.commit for delivery in deliveries(repo, since, branch)]
    # deliveries reads main newest first; the rows go on the list oldest first, as add_changes adds them.
    order = {sha: place for place, sha in enumerate(reversed(on_main))}
    have = change_review.entry_keys()
    found = [record for record in (records() if saved is None else saved)
             if record.merge in order and not _added(record, have)]
    return [EntryAdd(record, bool(record.review_lines)) for record in sorted(found, key=lambda record: order[record.merge])]


def add_entries(repo: Path, production: Path, since: str, *, write: bool,
                branch: str = "origin/main") -> list[str]:
    """List 2649: add the entry of each record with none; without write this is the rehearsal and changes nothing.

    A record with Visible lines gets an open row. Each other row goes to Reviewed with EARLIER_VERDICT.
    """
    pending = entries_to_add(repo, since, branch=branch)
    lines = [f"{'open' if row.open else 'reviewed'}\t{row.record.item}\t{row.record.merge[:10]}\t{row.record.summary()}"
             for row in pending]
    opened = sum(1 for row in pending if row.open)
    if write and pending:
        merges = tuple(dict.fromkeys(row.record.merge for row in pending))
        written = change_review.list_ready_rows(repo, production, "main",
                                                selection=change_review.AddBeforePush(merges))
        closed = [row.record for row in pending if not row.open]
        day = change_review.now().date()
        for row in written:
            if any(f"item {record.item}" in row.markdown and record.merge[:change_review.SHORT] in row.markdown
                   for record in closed):
                _ = change_review.record_verdict(row.list_path, change_review.row_id(row.markdown), EARLIER_VERDICT, day, production)
    verb = "added" if write else "would add"
    lines.append(f"{len(pending)} entry(s) not added: {verb} {opened} open row(s) and {len(pending) - opened} "
                 + f"Reviewed row(s) ({EARLIER_VERDICT})")
    return lines


def record_missing(repo: Path, missing: Sequence[Delivery]) -> list[Delivery]:
    """The pre-push writer: record each delivery that names its List item; return the ones that name none.

    A revert or direct commit then needs no hand step (review finding 5). The record is on disk before main moves.
    """
    left: list[Delivery] = []
    for delivery in missing:
        try:
            _ = record_commit(repo, delivery.kind, delivery.commit, "main")
        except MergeRecordRefused as error:
            print(f"pre-push: {delivery.commit[:10]}: {error}", file=sys.stderr)
            left.append(delivery)
    return left


def add_pushed_changes(repo: Path, url: str, updates: Iterable[str]) -> list[str]:
    """List 2607 (Opus read point 9): a main push adds the entries that its recorded merges do not have yet.

    The calling showrunner's production gets the rows. With no calling showrunner, the push is refused with the
    command that adds the rows. Return the refusal lines; none when main may move.
    """
    for tip, _old in _main_pushes(url, updates):
        try:
            # A push with no recorded merge reads no production and fetches nothing.
            if not change_review.recorded_merges(repo, tip):
                continue
            # Opus read tip 2c, point 4: only a Claude session proved by its registry pid names the production.
            # An exported Codex thread id is no proof, so that caller runs add-changes with --production.
            identity = staff.runtime_id(proved=True)
            production = showrunners.production_of(identity) if identity else None
            if production is None:
                # Opus read tip 2c, point 5: one fetch of origin main for each push, in add_changes or here.
                if not (pending := change_review.unadded_merges(repo, tip)):
                    continue
                return [f"pre-push: main refused; {len(pending)} merge(s) have a record but no entry on their item (List 2607):",
                        *(f"  {sha[:10]}" for sha in pending),
                        f"Fix: run change_review.py add-changes --repo {repo} --production <name> --merged {tip}, "
                        + "then push again."]
            _ = change_review.add_changes(repo, production, "main", tip)
        except (change_review.ChangeReviewError, OSError, UnicodeError) as error:
            # A hung git step stops at git_step_timeout_seconds, so the push stops and the main push lock is freed.
            return [f"pre-push: main refused: {error}"]
    return []


def push_refusal(missing: Sequence[Delivery]) -> list[str]:
    lines = [f"pre-push: main refused; {len(missing)} delivery(s) have no record (List 2607):"]
    lines.extend(f"  {row.kind} {row.commit[:10]} {row.subject}" for row in missing)
    lines.append("Fix: merge with merge_checkpoint, gate.py or fast_track, or run "
                 + "merge_records.py record --kind <kind> --commit <sha> before the push.")
    return lines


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
    pushing = commands.add_parser("pre-push", help="the git pre-push hook: refuse a main push with no record")
    _ = pushing.add_argument("remote")
    _ = pushing.add_argument("url")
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
            print("\n".join(add_entries(cast(Path, options.repo), change_review.production_doc(cast(str, options.production)),
                                         cast(str, options.since), write=cast(bool, options.write))))
            return 0
        if command == "pre-push":
            updates = sys.stdin.read().splitlines()
            missing = record_missing(Path.cwd(), unrecorded_pushes(Path.cwd(), cast(str, options.url), updates))
            refused = push_refusal(missing) if missing else add_pushed_changes(Path.cwd(), cast(str, options.url), updates)
            if refused:
                print("\n".join(refused), file=sys.stderr)
                return 1
            return 0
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
    raise SystemExit(main(sys.argv[1:]))
