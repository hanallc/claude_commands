#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Read unit commit trailers and write change review rows.

A visible trailer requires three fields and a final image <id>, with optional after <step> before the image.
An invisible change uses Change-Review: none — <reason>.
Every supplied review line must parse, whatever the commit subject.
Each incoming non-merge commit requires a review line unless every changed file is Markdown or matches a test path.
See commands/change_review.md for actions, list selection, urgency, verdicts, and scratch folders.

An open Production cell holds its unit's fixed staff id or its showrunner's fixed staff id.
Readers resolve current names and the unit's current parent.
Reviewed rows retain the production name recorded at the verdict.
Unknown owner names remain unresolved.

Run backfill-production [--list PATH] [--write] to resolve empty cells from recorded merge history.
Run backfill-items --dry-run [--list PATH] [--repo PATH] [--owner LIST=NAME] [--matches TSV] [--unsure TSV] for the open change plan.
Run backfill-items --plan TSV --backup DIR with the same planning options to save the approved rows.
Add --write to apply the approved rows. Use --restore DIR to undo their links.
Run backfill-items --trial DIR --slices N for a historical match report.
Run clear-item --list PATH --row C3 --item L42 to clear a wrong Item cell.
The command checks the expected List number and changes only the Review table.
Run producer-move --from ID --to SHOWRUNNER to preview Producer changes. Add --write to save them.
Run move-item --row OWNER/C123 --from L456 --item L789 to move a published change.
List writes hold the directory lock. Normal writes update metadata and commit only the list.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import base64
import csv
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from bisect import bisect_left, bisect_right
from collections import Counter, deque
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from enum import Enum, StrEnum
from functools import cache, cached_property, partial
from hashlib import sha256
from importlib import import_module
from itertools import accumulate, combinations
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, NamedTuple, NotRequired, Protocol, TypedDict, TypeVar, cast, final
from uuid import uuid4
from zoneinfo import ZoneInfo

from scripts.list_stop.admission import admitted
from scripts.production import list_destination
from scripts.console_text import check as console_text
from scripts.notify.review import ConsoleDraft

from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, prepared_replacement, sync_folder, write_bytes_atomic, write_text_atomic  # noqa: E402
from scripts.lib import after_locks, build_folders, conf, main_push_lock, unit_runs  # noqa: E402
from scripts.lib import urgency, file_lock  # noqa: E402
from scripts.lib.user_zone import user_zone  # noqa: E402

from scripts.production import investigation, issues, record_store  # noqa: E402
from scripts.production.proposals_folder import owner_docs, scope_docs  # noqa: E402

from scripts.production import change_routing, delivery_state, session_staff, showrunner_tree, showrunners, staff, unit_config, unit_lookup
from scripts.production.production_doc import (
    EnrolledPaths, LegacyProduction, ProductionDocument, ProductionPathsError, Refusal, production_field,
    resolve_production_paths,
)
from scripts.production import item_changes, list_exchange, list_records, new_records
from scripts.production.item_refs import (
    LIST_ITEM as _LIST_ITEM,
    LIST_NUMBER as _LIST_NUMBER,
    LIST_SEPARATOR as _LIST_SEPARATOR,
    RECORD_CELL as RECORD_CELL,
    REVIEW_LINE as _LINE,
    SEPARATOR as SEPARATOR,
    TRAILER as TRAILER,
    WORK_ITEM_LINE as _WORK_ITEM_LINE,
    WORK_ITEM_TRAILER as WORK_ITEM_TRAILER,
    AfterStep as AfterStep,
    CheckpointWorkItem as CheckpointWorkItem,
    ConflictingCheckpoints as ConflictingCheckpoints,
    Entry as Entry,
    FastTrackReferences as FastTrackReferences,
    InvalidFastTrackRange as InvalidFastTrackRange,
    Invisible as Invisible,
    Malformed as Malformed,
    NoWorkListItem as NoWorkListItem,
    ReadyNow as ReadyNow,
    Visible as Visible,
    WorkListItem as WorkListItem,
    entries as entries,
    explicit_work_items,
    named_list_items,
    named_work_items as named_work_items,
    parse as parse,
)
from scripts.review_links import image_store, question_path, review_events, review_keys, review_later
from scripts.review_links.review_keys import CHANGE_ROW as _NUMBER
from scripts.review_links.review_keys import split_row_key as split_row_key
from scripts.agents import remote

if TYPE_CHECKING:
    from scripts.notify import review

COVERS = f"{TRAILER}-Covers"
HELD_NEXT_STEP = (f"Make a plain commit with {TRAILER} lines that describe the change. "
                  + f"Add a `{COVERS}: <hash>` line for each listed commit. Push the commit and send its hash")
LIST_HEADER = "- **Change review:**"
SECTION = "## To review"
REVIEWED = "## Reviewed"
WITHDRAWN = "withdrawn"
WITHDRAWAL_PREFIX = "Withdrawn: "
TAKE_BACK_REASON = "The change did not reach main, so it is taken off its item"
CHECK = "How to check"
URGENCY = "Urgency"
SAVED_BLANKS = "Saved blank fields"
# Open and withdrawn rows keep the owner's staff ID. Other closed rows keep the production name.
PRODUCTION = "Production"
PRODUCER = change_routing.PRODUCER
IMAGE = "Image"
KIND = "Kind"
ITEM = "Item"
BEFORE_LIST = "before the List"
ADD_REQUEST = "Add request"
REVIEW_KINDS = ("See in action", "Read only")
NOT_YET = "not yet"
FORM = ("<what changed for you> | <how to try it: where and what to type> | <what you see> "
        + "[| after <step>] [| item L123] | image <id>")
SHORT = 8
# Commits made before the rule landed carry no line and are not read: 2026-10-15 00:00 EDT.
CHECKED_FROM = 1792036800
# Commits made before the image rule landed need no image: 2026-11-16 00:00 EST.
IMAGES_CHECKED_FROM = 1794805200
LANDED = "2026-10-15"
# Scan only merges made after the readiness rule starts.
READY_FROM = "2026-11-06"
_CURRENT_REPO = Path(".")
_FAST_TRACK_SUBJECT = re.compile(r"^fast-track\(([^)]+)\): ([^\n]*)")
_COVERS = re.compile(rf"^{COVERS}:\s*(?P<sha>[0-9a-f]{{7,40}})\s*$", re.MULTILINE)
_BODY_TRAILER = re.compile(r"(?m)^[\w.-]+[ \t]*:[^\n]*(?:\n[ \t]+[^\n]*)*")
_ROW = re.compile(r"^[A-Z]\d+$")
_LANDS = re.compile(r"^\s*(?:(?:okay|ok)\s+)?(?:c\d+\s+)?(?:works|fine)\b", re.IGNORECASE)
# A cell boundary is a `|` that _cell did not escape.
_BOUNDARY = re.compile(r"(?<!\\)\|")
_BREAK_TAG = re.compile(r"<(\\*)br>")
_CHECKPOINT = re.compile(r"^checkpoint\((?P<branch>[^)]+)\):")
_HASH = re.compile(r"\b[0-9a-f]{7,40}\b")
_FAST_TRACK_DIGITS = r"[1-9][0-9]*\b"
_FAST_TRACK_RANGE_END = rf"(?:[-–—]L?{_FAST_TRACK_DIGITS})?"
_FAST_TRACK_RANGE = rf"L?{_FAST_TRACK_DIGITS}{_FAST_TRACK_RANGE_END}"
_FAST_TRACK_LABEL = r"(?i:List(?: items?)?|Items?)[ \t]+"
_FAST_TRACK_FIRST = re.compile(rf"\b{_FAST_TRACK_LABEL}({_FAST_TRACK_RANGE})")
_FAST_TRACK_EXPLICIT = re.compile(rf"\b(?:{_FAST_TRACK_LABEL}|(?=L))({_FAST_TRACK_RANGE})")
_FAST_TRACK_MORE = re.compile(rf"{_LIST_SEPARATOR}({_FAST_TRACK_DIGITS}{_FAST_TRACK_RANGE_END})")
_FAST_TRACK_SEPARATOR = re.compile(_LIST_SEPARATOR)
_FAST_TRACK_PUNCTUATION = re.compile(r"[()]")
_FAST_TRACK_PART = re.compile(r"[ \t]+part[ \t]+[0-9]+\b", re.IGNORECASE)
_ITEM_DIGITS = re.compile(r"[0-9]+")
# The columns an older row keeps its merge hash in, in the order they are read.
HASH_COLUMNS = ("Merged", "On the Mac build")
SCRATCH_NOT_REMOVED = "scratch not removed:"
TRY_FOLDER_NOT_CHECKED = "try folder not checked:"
# A verdict intent stays for a retry while a line starts with one of these.
RETRY_PREFIXES = (SCRATCH_NOT_REMOVED, TRY_FOLDER_NOT_CHECKED)
lists_directory = change_routing.lists_directory
PREFIX = review_keys.CHANGE_LIST_PREFIX
FENCE = "---"
PRODUCTIONS = "productions"
JOINED_ROWS = "joined_rows"
_KEY = re.compile(r"^([A-Za-z_][\w-]*):(.*)$")
_ITEM = re.compile(r"^\s+-\s*(.*)$")
# The tables every list holds; a new list puts its frontmatter and title above them.
BODY = """Ask for "change review" any time to walk it one change at a time. A reviewed row moves to Reviewed with your verdict.

## To review

| # | Change | Merged | How to check |
| --- | --- | --- | --- |

## Reviewed

| # | Change | Verdict | Date |
| --- | --- | --- | --- |
"""
Result = TypeVar("Result")


@dataclass(frozen=True)
class Commit:
    """A unit commit with the shared parent graph, including connecting merges."""

    sha: str
    subject: str
    message: str
    files: tuple[str, ...]
    timestamp: int
    ancestry: Mapping[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]], repr=False, compare=False)
    generated_entry: int = 0


class ChangeReviewError(Exception):
    """A list that cannot take rows, or a git read that failed."""


class RowNotListed(ChangeReviewError):
    """A row ID that no review list holds."""


def checkpoint_changes(message: str) -> tuple[str, ...]:
    """The visible change names in a unit commit message."""
    return tuple(item.change for item in entries(message) if isinstance(item, Visible))


def _test_path(name: str) -> bool:
    *folders, filename = name.split("/")
    return ((filename.startswith("test_") and filename.endswith(".py"))
            or filename.endswith(("_test_support.py", ".fixture"))
            or (filename.endswith(".rs") and "tests" in folders)
            or any(folder in ("fixtures", "test_fixtures", "testdata") for folder in folders))


def needs_trailer(_subject: str, files: tuple[str, ...]) -> bool:
    """Require a line unless every changed file is Markdown or matches a test path."""
    return not files or any(not name.endswith(".md") and not _test_path(name) for name in files)


def refusal_summary(refused: list[str]) -> str:
    return f"commits without a {TRAILER} line: " + "; ".join(refused)


def _work_item(value: str, field: str) -> WorkListItem:
    if _LIST_ITEM.fullmatch(value) is None:
        raise ChangeReviewError(f"{field} needs one List item such as L123")
    return WorkListItem(value)


def fast_track_work_item(reason: str) -> WorkListItem | NoWorkListItem:
    """Read a single item at the start of a fast-track reason."""
    items = _fast_track_reason_items(reason)
    if isinstance(items, tuple) and len(items) == 1 and _LIST_ITEM.fullmatch(items[0]):
        return WorkListItem(items[0])
    return NoWorkListItem.UNNAMED


def _fast_track_reason_items(reason: str) -> FastTrackReferences:
    first = _FAST_TRACK_FIRST.match(reason)
    if first is None:
        return ()
    open_notes: list[int] = []
    note_end: dict[int, int] = {}
    for mark in _FAST_TRACK_PUNCTUATION.finditer(reason):
        if mark[0] == "(":
            open_notes.append(mark.start())
        elif open_notes:
            note_end[open_notes.pop()] = mark.end()
    references = [first[1]]
    offset = first.end()
    while offset < len(reason):
        start = len(reason) - len(reason[offset:].lstrip(" \t"))
        divider = _FAST_TRACK_SEPARATOR.match(reason, offset)
        if end := note_end.get(start):
            references.extend(ref[1] for ref in _FAST_TRACK_EXPLICIT.finditer(reason, start + 1, end - 1))
            offset = end
        elif qualifier := _FAST_TRACK_PART.match(reason, offset):
            offset = qualifier.end()
        elif named := _FAST_TRACK_EXPLICIT.match(reason, divider.end() if divider else start):
            references.append(named[1])
            offset = named.end()
        elif divider:
            bare_items: list[str] = []
            while more := _FAST_TRACK_MORE.match(reason, offset):
                bare_items.append(more[1])
                offset = more.end()
            if not bare_items:
                break
            tail = reason[offset:].lstrip(" \t")
            separator = _FAST_TRACK_SEPARATOR.match(reason, offset)
            next_reference = separator is not None and _FAST_TRACK_EXPLICIT.match(reason, separator.end()) is not None
            if (tail and not tail.startswith(("(", ":", "-", "–", "—"))
                    and not _FAST_TRACK_PART.match(reason, offset) and not next_reference):
                break
            references.extend(bare_items)
        else:
            break
    items: dict[str, None] = {}
    for reference in references:
        numbers = [number[0] for number in _ITEM_DIGITS.finditer(reference)]
        if len(numbers) == 2 and int(numbers[0]) >= int(numbers[1]):
            return InvalidFastTrackRange(reference)
        items["–".join(f"L{number}" for number in numbers)] = None
    return tuple(items)


def _commit_fast_track_items(message: str) -> FastTrackReferences:
    fast_track = _FAST_TRACK_SUBJECT.match(message)
    if fast_track and f"Fast-Track: {fast_track[1]}" in message.splitlines():
        return _fast_track_reason_items(fast_track[2])
    return ()


def _commit_work_item(message: str) -> WorkListItem | NoWorkListItem:
    named = [match[1] for match in _WORK_ITEM_LINE.finditer(message)]
    if named:
        if len(named) != 1:
            raise ChangeReviewError(f"Use one {WORK_ITEM_TRAILER} line per commit")
        return _work_item(named[0].strip(), WORK_ITEM_TRAILER)
    fast_track = _FAST_TRACK_SUBJECT.match(message)
    if fast_track and f"Fast-Track: {fast_track[1]}" in message.splitlines():
        return fast_track_work_item(fast_track[2])
    return NoWorkListItem.UNNAMED


def _with_work_defaults(item: Visible, message: str, phase: CheckpointWorkItem) -> Visible:
    reason_items = _commit_fast_track_items(message)
    ambiguous = (isinstance(reason_items, InvalidFastTrackRange) or len(reason_items) > 1
                 or any("–" in entry for entry in reason_items))
    scope = re.match(r"[A-Za-z][A-Za-z0-9_-]*\(0*([1-9][0-9]*)\): ", message)
    scoped_item = WorkListItem(f"L{scope[1]}") if scope else NoWorkListItem.UNNAMED
    defaults = () if ambiguous else tuple(dict.fromkeys(
        candidate for candidate in (_commit_work_item(message), scoped_item, phase)
        if not isinstance(candidate, NoWorkListItem)))
    return replace(item, fallback_items=defaults, reason_items=reason_items if ambiguous else ())


def problem(subject: str, message: str, files: tuple[str, ...], *, timestamp: int = IMAGES_CHECKED_FROM) -> str:
    """Why a commit's message fails the rule, or the empty string."""
    found = entries(message)
    if not found and needs_trailer(subject, files):
        return f"no {TRAILER} line: add `{TRAILER}: {FORM}` or `{TRAILER}: none — <why nothing visible changes>`"
    bad = [item.text for item in found if isinstance(item, Malformed)]
    if bad:
        for value in bad:
            cells = [part.removeprefix("item ").strip() for part in value.split(SEPARATOR)[3:]
                     if part.startswith("item ")]
            if len(cells) > 1:
                title = value.split(SEPARATOR, 1)[0]
                return (f"{TRAILER} {title!r} names {', '.join(cells)} on one row. "
                        + "Use git commit --amend to keep one item cell per row.")
        return (f"{TRAILER} line {bad[0]!r} needs three parts split by {SEPARATOR.strip()!r}, optional ` | after <step>` "
                + "and ` | item L123`, and required ` | image <12-hex id>`: "
                + f"`{TRAILER}: {FORM}`, or `{TRAILER}: none — <why nothing visible changes>`")
    for line, item in zip(_LINE.finditer(message), found):
        if isinstance(item, Visible) and item.from_record:
            return f"{TRAILER} line {line.group(0)!r} ends with | {RECORD_CELL}; only a delivery record writes that cell"
        if timestamp >= IMAGES_CHECKED_FROM and isinstance(item, Visible) and not item.image:
            return (f"{TRAILER} line {line.group(0)!r} has no image: register one with change_review.py image --image <png> "
                    + "(or --output <text file> for terminal output), then end the line with | image <id>")
    try:
        _ = _commit_work_item(message)
    except ChangeReviewError as error:
        return str(error)
    return ""


def merge_review_problem(message: str, *, is_merge: bool) -> str:
    """Merge messages allow only review lines that parse as Invisible."""
    if is_merge and (any(not isinstance(item, Invisible) for item in entries(message))
                     or re.search(rf"^{COVERS}:", message, re.MULTILINE)):
        return (f"Merge commits cannot carry visible {TRAILER} or {COVERS} lines. "
                + "Put the lines on a plain commit after the merge")
    return ""


@cache
def git_step_timeout() -> float:
    """List 2607: the time limit of one git step of the change add; a hung step stops and frees the main push lock."""
    return float(conf.read("change_review").whole("git_step_timeout_seconds"))


def git_step(*arguments: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    """List 2607: one git step of the change add. A step past git_step_timeout_seconds raises ChangeReviewError.

    Each caller then stops with its own refusal, such as the merge Stop, and never with a traceback.
    """
    try:
        return subprocess.run(["git", *arguments], capture_output=True, text=True, check=False, timeout=git_step_timeout(),
                              input=input_text)
    except subprocess.TimeoutExpired as error:
        raise ChangeReviewError(f"git {' '.join(arguments)}: no answer after {git_step_timeout():g} s") from error


def _git(repo: Path, *arguments: str) -> str:
    result = git_step("-C", str(repo), *arguments)
    if result.returncode:
        raise ChangeReviewError(f"git {' '.join(arguments)}: {result.stderr.strip()}")
    return result.stdout


def on_main(repo: Path, merged: str) -> bool:
    """Return whether origin/main contains the requested commit."""
    return git_step("-C", str(repo), "merge-base", "--is-ancestor", merged, "origin/main").returncode == 0


def merged_on_main(merged_cell: str) -> bool:
    """List 2607: a change row is on main when main has its own merge. One call reads as one page render."""
    return MainReader().on_main(merged_cell)


class MainReader:
    """List 2607: read "on main" from main for the row's own merge, never True by default (Opus read points 3, 6).

    The delivery record of a merge names its repo and its full hash. The reader looks for the full hash in that
    repo first, then in the main checkouts of this host, so one stale or unreadable repo never decides.
    A merge with no record is a row from before the records, or a row whose record a re-merge replaced.
    Its short hash is looked for in each main checkout of this host.
    A main tip is read again only when its ref files change (_main_tip); one reader reads each repo once.
    """

    def __init__(self) -> None:
        from scripts.production import delivery_store

        self._merges: list[tuple[str, str]] = sorted({(saved.merge, saved.repo) for saved in delivery_store.records()
                                                      if saved.repo})
        self._checkouts: tuple[str, ...] = ()
        self._commits: dict[str, tuple[str, ...]] = {}

    def on_main(self, merged_cell: str) -> bool:
        found = _HASH.search(merged_cell)
        if found is None:
            return False
        short = found[0]
        recorded: list[tuple[str, str]] = []
        for merge, repo in self._merges[bisect_left(self._merges, (short, "")):]:
            if not merge.startswith(short):
                break
            recorded.append((merge, repo))
        if not recorded:
            # A row from before the records has only its short hash, so the host checkouts are read by prefix.
            return any(self._has(repo, short) for repo in self._all_checkouts())
        # Opus read tip 2c, point 6: a recorded row compares the full merge hash, so no other commit matches.
        # A stale or unreadable record repo does not decide alone (round 2, point 5): the host checkouts answer.
        repos = list(dict.fromkeys(repo for _, repo in recorded))
        return any(self._has(repo, merge) for repo in [*repos, *(checkout for checkout in _host_main_checkouts()
                                                                  if checkout not in repos)]
                   for merge, _ in recorded)

    def _all_checkouts(self) -> tuple[str, ...]:
        if not self._checkouts:
            # The repos of the records come first, because most rows come from them.
            self._checkouts = tuple(dict.fromkeys([*(repo for _, repo in self._merges), *_host_main_checkouts()]))
        return self._checkouts

    def _has(self, repo: str, prefix: str) -> bool:
        if repo not in self._commits:
            tip = _main_tip(repo)
            self._commits[repo] = _main_commits(repo, tip) if tip else ()
        return _holds(self._commits[repo], prefix)


def _holds(commits: tuple[str, ...], short: str) -> bool:
    index = bisect_left(commits, short)
    return index < len(commits) and commits[index].startswith(short)


@cache
def _host_main_checkouts() -> tuple[str, ...]:
    """The main checkouts of this host, read once for each process; a new repo needs a page restart."""
    from scripts.lib import build_folders

    return tuple(str(path) for path in build_folders.verified_main_checkouts().values())


_COMMON_DIRS: dict[str, Path] = {}
_MAIN_TIPS: dict[str, tuple[tuple[int, ...], str]] = {}
_MAIN_COMMITS: dict[str, tuple[str, tuple[str, ...]]] = {}


def _main_tip(repo: str) -> str:
    """The origin/main tip of a repo. A stat of the ref files tells when git must read the tip again."""
    if repo not in _COMMON_DIRS:
        try:
            result = git_step("-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        except ChangeReviewError:
            # A hung read keeps the page up: the merge reads as not on main until the next call.
            return ""
        if result.returncode != 0:
            # A failed read is not kept, so a repo that comes back is read at the next call.
            return ""
        _COMMON_DIRS[repo] = Path(result.stdout.strip())
    common = _COMMON_DIRS[repo]
    stamp: list[int] = []
    for name in ("refs/remotes/origin/main", "packed-refs"):
        try:
            found = (common / name).stat()
            stamp.extend((found.st_mtime_ns, found.st_size, found.st_ino))
        except OSError:
            stamp.extend((0, 0, 0))
    saved = _MAIN_TIPS.get(repo)
    if saved is None or saved[0] != tuple(stamp):
        try:
            result = git_step("-C", repo, "rev-parse", "--verify", "-q", "refs/remotes/origin/main")
        except ChangeReviewError:
            return ""
        saved = _MAIN_TIPS[repo] = (tuple(stamp), result.stdout.strip())
    return saved[1]


def _main_commits(repo: str, tip: str) -> tuple[str, ...]:
    """Each commit that main holds, sorted, kept for the last main tip of each repo only."""
    saved = _MAIN_COMMITS.get(repo)
    if saved is None or saved[0] != tip:
        try:
            result = git_step("-C", repo, "rev-list", tip, "--")
        except ChangeReviewError:
            return ()
        saved = _MAIN_COMMITS[repo] = (tip, tuple(sorted(result.stdout.split())) if result.returncode == 0 else ())
    return saved[1]


def _require_main(repo: Path, merged: str) -> None:
    if not on_main(repo, merged):
        raise ChangeReviewError(
            f"{merged} is not on origin/main; no row added. "
            + "A change goes on the list only when the user can check it now. "
            + "If it just landed, run git fetch and retry.")


def registered_productions() -> Iterable[Path]:
    """Production docs named by the registered update timers."""

    return showrunners.timer_docs().values()


def common_git_directory(repo: Path) -> Path:
    """The repository directory shared by all its worktrees."""
    directory = Path(_git(repo, "rev-parse", "--git-common-dir").strip())
    return (repo / directory).resolve()


def reviewed_merge_refs(repo: Path, productions: Callable[[], Iterable[Path]], *,
                        record: staff.StaffSnapshot | None = None) -> list[str]:
    """Origin branches whose readable productions in this repository already write review rows."""
    return list(dict.fromkeys(_reviewed_merge_refs_by_doc(repo, productions, record=record).values()))


def _reviewed_merge_refs_by_doc(repo: Path, productions: Callable[[], Iterable[Path]], *,
                                record: staff.StaffSnapshot | None = None) -> dict[Path, str]:
    """Keep each production document with its origin merge ref."""
    try:
        available = set(_git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/").splitlines())
        docs = tuple(productions())
    except (OSError, UnicodeError, ValueError, Refusal, ChangeReviewError):
        return {}
    # Only compare repositories for branches that the fresh ref list contains.
    directory = cache(common_git_directory)
    refs: dict[Path, str] = {}
    for doc in docs:
        try:
            if list_path(doc, record=record) is None:
                continue
            lines = doc.read_text(encoding="utf-8").splitlines()
            location = session_staff.production_merge_git(doc, lines)
            branch = location.branch
            if f"refs/remotes/origin/{branch}" in available and directory(repo) == directory(location.repository):
                refs[doc] = f"origin/{branch}"
        except (OSError, UnicodeError, ValueError, Refusal, ChangeReviewError):
            continue
    return refs


class MergeLinesRefused(ChangeReviewError):
    """A merge commit of the unit carries review lines. The unit makes the merge again; no machine fault."""


def unit_commits(repo: Path, checkpoint: str, previous: str, merge_branch: str,
                 checked_from: int = CHECKED_FROM, *,
                 productions: Callable[[], Iterable[Path]] = registered_productions) -> list[Commit]:
    """The unit's commits, excluding origin merge branches that already write review rows."""
    excluded = list(dict.fromkeys([f"origin/{merge_branch}", *reviewed_merge_refs(repo, productions)]))
    # A leading NUL and the previous record's final NUL separate commits. Git prefixes the first path with LF.
    records = _git(repo, "log", "--topo-order", "-z", "--format=%x00%H %ct %P%n%B",
                   "--name-only", "--no-renames", "--no-diff-merges", checkpoint, f"^{previous}",
                   *(f"^{ref}" for ref in excluded), "--")
    commits: list[Commit] = []
    ancestry: dict[str, tuple[str, ...]] = {}
    for record in records.removeprefix("\0").removesuffix("\0").split("\0\0"):
        if not record:
            continue
        body, _, paths = record.partition("\0")
        header, message = body.split("\n", 1)
        sha, stamp, *parents = header.split()
        ancestry[sha] = tuple(parents)
        if int(stamp) < checked_from:
            continue
        if len(parents) < 2:
            # As with diff-tree without --root, a root commit has no paths.
            files = tuple(paths.removeprefix("\n").split("\0")) if parents and paths else ()
            commits.append(Commit(sha, message.partition("\n")[0], message, files, int(stamp), ancestry))
        elif reason := merge_review_problem(message, is_merge=True):
            raise MergeLinesRefused(f"{sha[:SHORT]}: {reason}. Make the merge again without the lines")
    return commits


def _uncovered_problems(commits: list[Commit]) -> Iterable[tuple[Commit, str]]:
    """Find invalid commits that no passing commit covers."""
    covered = [found.group("sha") for commit in commits if entries(commit.message)
               and not problem(commit.subject, commit.message, commit.files, timestamp=commit.timestamp)
               for found in _COVERS.finditer(commit.message)]
    for commit in commits:
        reason = problem(commit.subject, commit.message, commit.files, timestamp=commit.timestamp)
        if reason and not any(commit.sha.startswith(sha) for sha in covered):
            yield commit, reason


def missing(commits: list[Commit]) -> list[str]:
    """Name each invalid commit that no passing commit covers."""
    return [f"{commit.sha[:SHORT]} {commit.subject}: {reason}" for commit, reason in _uncovered_problems(commits)]


@dataclass
class _Replacement:
    """The descendant checkpoints of an ancestor: their List items, their change titles and their hashes."""

    items: set[str] = field(default_factory=set[str])
    titles: set[str] = field(default_factory=set[str])
    checkpoints: list[str] = field(default_factory=list[str])


def _replacements(commits: list[Commit]) -> dict[str, _Replacement]:
    """For each ancestor of a checkpoint: what its descendant checkpoints replace."""
    replaced_by: dict[str, _Replacement] = {}
    for commit in commits:
        if not commit.subject.startswith("checkpoint("):
            continue
        items = named_work_items((commit.message,), ())
        titles = {entry.change for entry in entries(commit.message) if isinstance(entry, Visible)}
        seen: set[str] = set()
        pending = list(commit.ancestry.get(commit.sha, ()))
        while pending:
            ancestor = pending.pop()
            if ancestor in seen:
                continue
            seen.add(ancestor)
            replacement = replaced_by.setdefault(ancestor, _Replacement())
            replacement.items.update(items)
            replacement.titles.update(titles)
            replacement.checkpoints.append(commit.sha)
            pending.extend(commit.ancestry.get(ancestor, ()))
    return replaced_by


def _carried_items(commit: Commit, replaced: _Replacement) -> frozenset[str]:
    """The items of an ancestor that its descendant checkpoints do not replace (List 2467, astra P1-1 and P1-3).

    A trailer or an item cell names the items. A checkpoint line with the same change title restates the
    ancestor line with a corrected item, so the checkpoint replaces that ancestor.
    """
    lines = [entry for entry in entries(commit.message) if isinstance(entry, Visible)]
    if any(entry.from_record for entry in lines):
        # A delivery record entry is not unit work: the record decides its item, so a checkpoint replaces it.
        return frozenset()
    own = _named_items(commit.message)
    changes = {entry.change for entry in lines}
    if changes and changes <= replaced.titles:
        return frozenset()
    return own - replaced.items


def review_commits(commits: list[Commit]) -> list[Commit]:
    """Keep all checkpoints and commits without a descendant checkpoint in this set.

    A checkpoint replaces only the work of its own List items. An ancestor that names other items is carried
    work, so it stays.
    """
    replaced_by = _replacements(commits)
    return [commit for commit in commits if commit.subject.startswith("checkpoint(")
            or commit.sha not in replaced_by or _carried_items(commit, replaced_by[commit.sha])]


def _named_items(message: str) -> frozenset[str]:
    """Each List item that a commit names: its trailers and the item cell of each unit review line."""
    named = {match[1].strip() for match in _WORK_ITEM_LINE.finditer(message) if _LIST_ITEM.fullmatch(match[1].strip())}
    named.update(entry.work_item.identity for entry in entries(message)
                 if isinstance(entry, Visible) and not entry.from_record and isinstance(entry.work_item, WorkListItem))
    return frozenset(named)


def _entry_cells(source: Commit, item: str) -> tuple[str, str, str]:
    """The change, check and see words of a text entry for one item of one commit."""
    from scripts.production import delivery_store

    lines = entries(source.message)
    visible = next((entry for entry in lines if isinstance(entry, Visible)
                    and (not isinstance(entry.work_item, WorkListItem) or entry.work_item.identity == item)), None)
    hidden = next((entry for entry in lines if isinstance(entry, Invisible)), None)
    if visible is not None:
        step = visible.readiness.step if isinstance(visible.readiness, AfterStep) else ""
        return visible.change, f"After {step}: {visible.check}" if step else visible.check, visible.see
    if hidden is not None:
        return f"{delivery_store.NO_VISIBLE_CHANGE}: {hidden.why}", delivery_store.HIDDEN_CHECK, delivery_store.HIDDEN_SEE
    return (f"A change to this item came with no check steps: {source.subject}",
            delivery_store.ENTRY_CHECK, delivery_store.ENTRY_SEE)


def _text_entry(carrier: Commit, item: str, source: Commit) -> Commit:
    """A text entry for one item, made from the review lines of the commit that names it."""
    line = SEPARATOR.join((*(_record_cell(cell) for cell in _entry_cells(source, item)), f"item {item}", RECORD_CELL))
    number = 0
    if item_changes.moved():
        targets = sorted(_named_items(source.message) | {item})
        number = len(entries(source.message)) + targets.index(item) + 1
    return replace(carrier, message=f"{carrier.subject}\n\n{TRAILER}: {line}\n", generated_entry=number)


@dataclass(frozen=True)
class RequiredPair:
    """List 2467 rule 1: one (source commit, List item) pair that needs an entry in the run of its merge.

    A saved row item of the merge has the merge itself as its source.
    """

    source: str
    item: str


def _inner_merges(repo: Path, commits: Sequence[Commit]) -> list[Commit]:
    """The merge commits that joined work of this merge. Their trailers name items too (astra P1-4).

    A merge commit that joined only work of the destination, such as main, is no work of the merge.
    """
    ancestry: Mapping[str, tuple[str, ...]] = commits[0].ancestry if commits else {}
    shas = [sha for sha, parents in ancestry.items() if any(parent in ancestry for parent in parents[1:])]
    if not shas:
        return []
    found: list[Commit] = []
    for record in _git(repo, "log", "--no-walk=unsorted", "--format=%x1e%H %ct%x1f%B", *shas, "--").split("\x1e")[1:]:
        header, message = record.split("\x1f", 1)
        sha, stamp = header.split()
        found.append(Commit(sha, message.split("\n", 1)[0], message, (), int(stamp), ancestry))
    return found


def required_pairs(repo: Path, merge: str, commits: Sequence[Commit],
                   saved_items: Collection[str]) -> tuple[list[RequiredPair], dict[str, Commit]]:
    """Every (commit, item) pair of a merge, from Git and the saved row items, before any review line filter.

    The items of a commit are its trailers and the item cells of its own review lines.
    A merge commit counts when it joined work of this merge.
    A descendant checkpoint replaces only the items that the checkpoint names itself (astra P1-3).
    Return the pairs and each source commit by hash.
    """
    sources = [*commits, *_inner_merges(repo, commits)]
    replaced_by = _replacements(list(commits))
    pairs: list[RequiredPair] = []
    for commit in sources:
        items = set(_named_items(commit.message))
        if commit.sha in replaced_by:
            items -= replaced_by[commit.sha].items
        pairs.extend(RequiredPair(commit.sha, item) for item in sorted(items))
    pairs.extend(RequiredPair(merge, item) for item in sorted(set(saved_items)))
    return pairs, {commit.sha: commit for commit in sources}


def merge_required_pairs(repo: Path, merge: str) -> list[RequiredPair]:
    """The required pairs of one merge, read from Git and its delivery records alone."""
    from scripts.production import delivery_store

    return required_pairs(repo, merge, merge_commits(repo, merge),
                          {saved.item for saved in delivery_store.records_for_merge(merge)})[0]


def _line_items(commit: Commit) -> frozenset[str]:
    """The items that the visible lines of a commit name: the item cell, else the commit trailers."""
    trailers = {match[1].strip() for match in _WORK_ITEM_LINE.finditer(commit.message)}
    named: set[str] = set()
    for entry in entries(commit.message):
        if isinstance(entry, Visible) and not entry.from_record:
            named.update({entry.work_item.identity} if isinstance(entry.work_item, WorkListItem) else trailers)
    return frozenset(named)


def _change_identity(change: PublicationChange, listed: Collection[str]) -> str:
    """The List item that a change goes on: its listed item cell, else its first listed fallback item.

    The writer binds the same way: an item cell that names no List item falls back.
    """
    work_item = change.item.work_item
    if isinstance(work_item, WorkListItem) and work_item.identity in listed:
        return work_item.identity
    return next((fallback.identity for fallback in change.item.fallback_items
                 if isinstance(fallback, WorkListItem) and fallback.identity in listed), "")


def missing_pairs(pairs: Sequence[RequiredPair], sources: Mapping[str, Commit],
                  settled: Iterable[PublicationChange], listed: Collection[str]) -> list[RequiredPair]:
    """The pairs that no settled change answers (List 2467 rule 1, astra P1-2).

    A unit line answers the pair of its own commit and item, and the pairs on that item of the commits its
    checkpoint replaces. A pair text entry answers its own pair. A delivery record entry answers the pairs of
    its item whose commit has no visible line on that item. A saved row item needs one settled change on the
    item. A pair whose item is not on the List needs no entry: no row can go on it.
    """
    answered: set[tuple[str, str]] = set()
    record_items: set[str] = set()
    items: set[str] = set()
    replaced_by = _replacements(list(sources.values()))
    for change in settled:
        identity = _change_identity(change, listed)
        items.add(identity)
        if change.pair_source:
            answered.add((change.pair_source, identity))
        elif change.item.from_record:
            record_items.add(identity)
        else:
            answered.add((change.checkpoint, identity))
    found: list[RequiredPair] = []
    for pair in pairs:
        if pair.item not in listed:
            continue
        if pair.source in replaced_by and any((checkpoint, pair.item) in answered
                                              for checkpoint in replaced_by[pair.source].checkpoints):
            continue
        source = sources.get(pair.source)
        if source is None:
            if pair.item not in items:
                found.append(pair)
        elif (pair.source, pair.item) not in answered and (pair.item in _line_items(source)
                                                           or pair.item not in record_items):
            found.append(pair)
    return found


def pair_entries(pairs: Sequence[RequiredPair], sources: Mapping[str, Commit]) -> list[tuple[RequiredPair, Commit]]:
    """A text entry for each pair, on its own source commit."""
    return [(pair, _text_entry(sources[pair.source], pair.item, sources[pair.source]))
            for pair in pairs if pair.source in sources]


def _checkpoint_entries(commits: list[Commit]) -> Iterable[tuple[Commit, int, Visible]]:
    """Read checkpoint lines and lines without a descendant checkpoint."""
    for commit in reversed(review_commits(commits)):
        for number, item in enumerate(entries(commit.message), 1):
            if isinstance(item, Visible):
                yield commit, commit.generated_entry or number, item


def visible(commits: list[Commit]) -> list[Visible]:
    """Read checkpoint changes and changes without a descendant checkpoint."""
    return [item for _, _, item in _checkpoint_entries(commits)]


def _line_value(doc: Path, *, sources: list[Path] | None = None,
                lines: Iterable[str] | None = None) -> str | None:
    """The path the doc's Change review line names: its first `quoted` part, else the words before
    any ` — ` note. None when the doc has no line."""
    if sources is not None:
        sources.append(doc)
    with doc.open(encoding='utf-8') if lines is None else nullcontext(lines) as source:
        for line in source:
            if line.startswith(LIST_HEADER):
                value = line.removeprefix(LIST_HEADER).strip()
                quoted = re.match(r"`([^`]+)`", value)
                return quoted.group(1).strip() if quoted else value.split(" — ")[0].strip()
    return None


class ResolvedPublicationList(NamedTuple):
    path: Path


class NoPublicationList(NamedTuple):
    pass


def list_path(doc: Path, *,
              record: staff.StaffSnapshot | None = None, sources: list[Path] | None = None) -> Path | None:
    """Read the document and resolve its review list."""
    result = list_path_from_lines(doc, None, record=record, sources=sources)
    return result.path if isinstance(result, ResolvedPublicationList) else None


def list_path_from_lines(doc: Path, lines: Iterable[str] | None, *,
                         record: staff.StaffSnapshot | None = None,
                         sources: list[Path] | None = None) -> ResolvedPublicationList | NoPublicationList:
    """Resolve the root showrunner's review list from the document lines.

    Use the path in the Change review field if the lookup fails.
    Warn if the field and the resolved list name different paths.
    """
    value = _line_value(doc, sources=sources, lines=lines)
    if value is None:
        return NoPublicationList()
    named = Path(value).expanduser() if value else None
    try:
        derived = list_file(showrunner_of(doc, record=record), sources=sources)
    except (OSError, ChangeReviewError) as error:
        if isinstance(error, OSError) and sources is not None:
            raise
        return ResolvedPublicationList(named) if named is not None else NoPublicationList()
    if named is not None and named.absolute() != derived.absolute():
        print(f"change review: {doc} names {named} in its Change review line; the list is {derived}",
              file=sys.stderr)
    return ResolvedPublicationList(derived)


def next_number(text: str) -> int:
    """One past the highest C number anywhere in the list: numbers only go up."""
    return max((int(found.group(1)) for found in _NUMBER.finditer(text)), default=0) + 1


def now() -> datetime:
    """The current time in the user's zone."""
    return datetime.now(user_zone())


def today() -> date:
    return now().date()


def _cell(text: str) -> str:
    """Encode a cell as one table line.

    A final line separator can drop because callers strip cell text.
    """
    escaped = _BREAK_TAG.sub(lambda match: "<\\" + match[1] + "br>", text.replace("|", "\\|"))
    return "<br>".join(escaped.splitlines())


def _plain(cell: str) -> str:
    """Decode line breaks and remove one backslash from each typed break tag."""
    return _BREAK_TAG.sub(lambda match: "<" + match[1][1:] + "br>" if match[1] else "\n",
                          cell.replace("\\|", "|"))


def _cells(line: str) -> list[str]:
    """A table row's cells, still escaped as written."""
    return [cell.strip() for cell in _BOUNDARY.split(line.strip())[1:-1]]


def _omitted_table_cells(columns: Sequence[str], count: int) -> int:
    missing = columns[count:]
    return len(missing) if all(column in (ITEM, "Review log") for column in missing) else 0


def _table_cells(line: str, columns: Sequence[str]) -> list[str]:
    """Read a row. Trailing Item and Review log cells can be empty and omitted."""
    cells = _cells(line)
    cells.extend([""] * _omitted_table_cells(columns, len(cells)))
    return cells


def row_id(row: str) -> str:
    """A written row's id, such as C24."""
    return _cells(row)[0]


def read(path: Path) -> str:
    """The list's text; a list not yet written reads as the skeleton's tables."""
    return path.read_text(encoding="utf-8") if path.exists() else BODY


def review_list_source(path: Path) -> Path:
    """Resolve a review list path and reject existing paths that are not files."""
    source = path.resolve()
    try:
        mode = source.stat().st_mode
    except FileNotFoundError:
        return source
    if not stat.S_ISREG(mode):
        raise ChangeReviewError(f"{source}: the review list must be a regular file")
    return source


def list_file(showrunner: str, *, sources: list[Path] | None = None) -> Path:
    """The list of the top-level showrunner called `showrunner`."""
    folder = lists_directory() if sources is None else lists_directory(sources=sources)
    return folder / f"{PREFIX}{showrunner}.md"


def _owner(path: Path) -> str:
    """The showrunner a list is named for."""
    return path.stem.removeprefix(PREFIX)


def display_id(row: dict[str, str], showrunner: str) -> str:
    """Show the current responsible showrunner beside the local row number."""
    if item_changes.native(row["#"]):
        return row["#"]
    return f"{showrunner}/{row['#'].rpartition('/')[2]}"


def review_routing(paths: Iterable[Path]) -> change_routing.StaffRouting:
    """Prepare the shared staff resolver for the requested lists."""
    return _routing_from_snapshots(_review_snapshots(paths))


def _routing_from_snapshots(snapshots: Mapping[Path, ReviewListSnapshot]) -> change_routing.StaffRouting:
    """Resolve ownership from the same list reads used for row lookup."""
    record = staff.snapshot()
    documents = {member.name: member.doc.path for member in record.find(kind="showrunner")
                 if isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc))}
    documents = change_routing.production_documents(documents,
        ((_owner(path), snapshot.text) for path, snapshot in snapshots.items()))
    return change_routing.StaffRouting(record, documents)


def row_display_id(path: Path, row: str) -> str:
    """Resolve the displayed identity without changing the stored list identity."""
    if item_changes.native(row):
        return row
    local = row.rpartition("/")[2]
    found = next((item for item in review_rows(path) if item["#"] == local), None)
    if found is None:
        raise ChangeReviewError(f"{row} is not on the list to review")
    return display_id(found, review_routing((path,)).owner(found, path).tab)


def _shown(doc: Path) -> str:
    """The doc's absolute path, under `~` when it is in the home directory."""
    text, home = str(doc.expanduser().absolute()), str(Path.home())
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


def _vault_date(day: date) -> str:
    """A date as the vault writes it: a quoted link to the day's note."""
    return f'"[[{day.isoformat()}]]"'


def skeleton(path: Path, production: Path, day: date) -> str:
    """A new list: frontmatter in key order, the showrunner's title, then the empty tables."""
    owner = _owner(path)
    return "\n".join([FENCE, f"date_created: {_vault_date(day)}", f"date_modified: {_vault_date(day)}",
                      f"{PRODUCTIONS}:", f'  - "{_shown(production)}"', f"showrunner: {owner}", FENCE, "",
                      f"# {owner} showrunner: changes to review", "", BODY])


def _key_span(lines: list[str], end: int, key: str) -> tuple[int, int] | None:
    """The key's line and the lines continuing it, as a slice of the frontmatter, or None."""
    for start in range(1, end):
        found = _KEY.match(lines[start])
        if found is None or found.group(1) != key:
            continue
        stop = start + 1
        while stop < end and _KEY.match(lines[stop]) is None:
            stop += 1
        return start, stop
    return None


def _set_key(lines: list[str], end: int, key: str, value: list[str]) -> None:
    """Replace the key's lines with `value`, or insert them before the first later key."""
    span = _key_span(lines, end, key)
    if span is None:
        at = next((index for index in range(1, end) if (found := _KEY.match(lines[index])) is not None
                   and found.group(1) > key), end)
        lines[at:at] = value
    else:
        lines[span[0]:span[1]] = value


def _stamp(path: Path, lines: list[str], production: Path, day: date) -> None:
    """Set date_modified and add `production` to productions; a list without frontmatter gains one."""
    if not lines or lines[0].rstrip("\r\n") != FENCE:
        lines[0:0] = [f"{FENCE}\n", f"date_created: {_vault_date(day)}\n", f"showrunner: {_owner(path)}\n",
                      f"{FENCE}\n", "\n"]
    end = next((index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == FENCE), None)
    if end is None:
        raise ChangeReviewError(f"{path} has no closing --- for its frontmatter")
    _set_key(lines, end, "date_modified", [f"date_modified: {_vault_date(day)}\n"])
    end = next(index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == FENCE)
    span = _key_span(lines, end, PRODUCTIONS)
    listed: list[str] = []
    if span is not None:
        inline = cast(re.Match[str], _KEY.match(lines[span[0]])).group(2)
        listed = [*issues.values(inline), *(issues.plain(item.group(1)) for line in lines[span[0] + 1:span[1]]
                                            if (item := _ITEM.match(line)) is not None)]
    target = production.expanduser().absolute()
    if any(Path(item).expanduser().absolute() == target for item in listed):
        return
    _set_key(lines, end, PRODUCTIONS, [f"{PRODUCTIONS}:\n", *(f'  - "{item}"\n' for item in [*listed, _shown(production)])])


class ListCommitDeferred(str):
    """Git did not commit the saved list."""


def _print_warning(message: str) -> None:
    print(message, file=sys.stderr)


@dataclass
class _ReadinessCommits:
    live: dict[Path, set[str]] = field(default_factory=dict)
    pending: dict[Path, tuple[str, int]] = field(default_factory=dict)
    failures: dict[Path, str] = field(default_factory=dict)
    # Retry the scan for lists where an item link or a step write failed.
    unbound: set[Path] = field(default_factory=set)

    def add(self, path: Path, subject: str, rows: list[str]) -> None:
        previous, count = self.pending.get(path, (subject, 0))
        self.pending[path] = (subject if rows else previous, count + len(rows))

    def commit(self) -> None:
        """Commit each pending list. A committed list leaves pending, so a later commit of this scan skips it."""
        if item_changes.moved():
            self.pending.clear()
        for path, (subject, _) in list(self.pending.items()):
            # _commit records its own failure in self.failures; a path with no new failure is committed.
            _ = self.failures.pop(path, None)
            try:
                with _list_lock(path):
                    _commit([path], subject, readiness=self)
            except OSError as error:
                self.failures[path] = next(iter(str(error).splitlines()), type(error).__name__)
            if path not in self.failures:
                del self.pending[path]
        if self.live:
            # Load the step writer after the List and Review modules initialize.
            proving = cast(Callable[[Mapping[Path, set[str]], Callable[[Path], list[dict[str, str]]]], set[Path]],
                           import_module("scripts.direct.item_steps").proving)
            self.unbound.update(proving(self.live, review_rows))
            self.live.clear()

    def report(self) -> None:
        for path, reason in self.failures.items():
            count = self.pending[path][1]
            label = "row" if count == 1 else "rows"
            _print_warning(f"change review: {path}: {count} new {label} saved. The commit attempt failed ({reason})."
                           + " The next successful write commits the list.")


def _write_review_table(path: Path, text: str) -> None:
    write_text_atomic(path, text)
    _refresh_reviewed_ranges(path)


def _refresh_reviewed_ranges(path: Path) -> None:
    # Prepare the offsets on the writer path so the next Review rebuild can skip history.
    try:
        with path.open("rb") as source:
            stamp = record_store.stat_stamp(os.fstat(source.fileno()))
            _ = _index_reviewed_ranges(path, source.read(), stamp)
    except (OSError, UnicodeError, ChangeReviewError):
        pass


def _review_path_record(path: Path) -> Path:
    name = sha256(os.fsencode(path.resolve())).hexdigest()
    return change_routing.review_root() / ".change-review-paths" / f"{name}.path"


def _register_review_path(path: Path) -> None:
    path = path.resolve()
    folder = change_routing.lists_directory_if_configured()
    if folder is not None and path.match(PREFIX + "*.md") and path.parent == folder.resolve():
        return
    saved = _review_path_record(path)
    if not record_store.saved_path_exists(saved):
        saved.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(saved, os.fsencode(path), mode=0o600)


def _item_lines(cells: dict[str, str]) -> list[str]:
    """Give the existing row callback one change in its current section."""
    lines: list[str] = []
    for section in (SECTION, REVIEWED):
        columns = [name for name in cells if name not in ("Verdict", "Date")]
        if section == REVIEWED:
            columns.extend(("Verdict", "Date"))
        lines.extend((section + "\n", _join_cells(columns) + "\n", _join_cells("---" for _ in columns) + "\n"))
        if bool(cells.get("Verdict")) == (section == REVIEWED):
            lines.append(_join_cells(_cell(cells.get(name, "")) for name in columns) + "\n")
        lines.append("\n")
    return lines


def _item_write(path: Path, key: str, item: list_records.ListItem, write: Callable[[list[str]], Result],
                feedback: str = "") -> tuple[list_records.ListItem, Result]:
    lines = _item_lines(item_changes.cells(item, key))
    result = write(lines)
    row, = (*_review_table(path, lines, SECTION), *_review_table(path, lines, REVIEWED))
    changed = item_changes.changed_cells(item, key, row)
    if feedback:
        details = dict(changed.record_details[key])
        ids = cast(list[str], details.get("feedback_ids", []))
        if feedback not in ids:
            details["feedback_ids"] = [*ids, feedback]
            changed = replace(changed, record_details={**changed.record_details, key: details})
    return changed, result


def _edit(path: Path, production: Path, day: date, write: Callable[[list[str]], Result],
          what: Callable[[Result], str], *, report_warning: Callable[[str], None] = _print_warning,
          publish: Callable[[Path, str], None] | None = None,
          defer_commit: Callable[[Path, str, Result], None] | None = None, row: str = "", feedback: str = "",
          validation: tuple[str, str] = ("", "")) -> Result:
    """Change the list's lines under the lock, then write and commit them.

    A change that raises an error writes nothing. The lock is the list's directory.
    Concurrent writers never lose a row. No lock file appears beside the list.
    A missing list starts from the skeleton. Each write stamps the frontmatter for `production` on `day`.
    `what` names the write in the commit subject.
    """
    if row and item_changes.moved():
        results: list[Result] = []

        def edit(item: list_records.ListItem, key: str) -> list_records.ListItem:
            changed, result = _item_write(path, key, item, write, feedback)
            results.append(result)
            if validation[0] and not isinstance(result, VerdictConflict):
                return item_changes.finish_validation(changed, key, *validation)
            return changed

        with image_reference_lock():
            item_changes.edit_change(path, row, edit)
        return results[0]
    if item_changes.native(row):
        raise ChangeReviewError(f"{row} is a List change. The table command cannot change it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _list_lock(path):
        with image_reference_lock():
            text = path.read_text(encoding="utf-8") if path.exists() else skeleton(path, production, day)
            lines = text.splitlines(keepends=True)
            result = write(lines)
            if lines != text.splitlines(keepends=True):
                _sort(path, lines)
                _stamp(path, lines, production, day)
                _register_review_path(path)
                (publish or _write_review_table)(path, "".join(lines))
        subject = f"{_owner(path)} {what(result)}"
        if defer_commit is None:
            _commit([path], subject, report_warning=report_warning)
        else:
            defer_commit(path, subject, result)
        return result


def _commit(paths: Sequence[Path], what: str, *, report_warning: Callable[[str], None] = _print_warning,
            readiness: _ReadinessCommits | None = None,
            move: _ReviewItemMove | None = None) -> None:
    """Commit only the lists through Git plumbing, without refreshing the index."""
    folder = paths[0].parent

    def git(*arguments: str, env: dict[str, str] | None = None,
            data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        command = ["git", "-C", str(folder), "--literal-pathspecs", *arguments]
        pass_fds = ((build_folders.build_folder_lock_fd(Path(env["GIT_INDEX_FILE"]).parent),)
                    if env is not None and "GIT_INDEX_FILE" in env else ())
        if data is not None:
            return subprocess.run(command, capture_output=True, check=False, env=env, pass_fds=pass_fds, input=data)
        return subprocess.run(command, capture_output=True, check=False, env=env, pass_fds=pass_fds)

    def checked(*arguments: str, env: dict[str, str] | None = None, data: bytes | None = None) -> str:
        result = git(*arguments, env=env, data=data)
        if result.returncode:
            reason = next(iter(os.fsdecode(result.stderr or result.stdout).strip().splitlines()),
                          f"git {arguments[0]} failed")
            raise ChangeReviewError(reason)
        return os.fsdecode(result.stdout).strip()

    try:
        probe = git("rev-parse", "--is-inside-work-tree")
        if probe.stdout.strip() != b"true":
            reason = os.fsdecode(probe.stderr).strip()
            if probe.returncode and "not a git repository" not in reason:
                raise ChangeReviewError(reason or "git could not read the list directory")
            return
        root = Path(checked("rev-parse", "--show-toplevel"))
        folder = root
        with main_push_lock.main_push_lock(root, "change-review", wait=False):
            names = [str(path.resolve().relative_to(root)) for path in paths]
            blobs = ([(name, checked("hash-object", "-w", "--path", name, "--", str(path.resolve())))
                      for path, name in zip(paths, names)] if move is None else [])
            subject = f"change-review: {what}"
            with build_folders.tool_folder("change-review-index") as temporary:
                index = temporary / "index"
                environment = {**os.environ, "GIT_INDEX_FILE": str(index)}
                for attempt in range(5):
                    head = os.fsdecode(git("rev-parse", "--verify", "-q", "HEAD").stdout).strip()
                    if move is not None:
                        name, = names
                        previous = git("show", f"{head}:{name}")
                        if previous.returncode:
                            raise ChangeReviewError("Git does not contain the previous Review row")
                        data = move.apply(paths[0], previous.stdout.decode()).encode()
                        if data == previous.stdout:
                            return
                        blob = checked("hash-object", "-w", "--stdin", data=data)
                        if (git("diff", "--cached", "--quiet", head, "--", name).returncode
                                and git("rev-parse", f":{name}").stdout.strip() != blob.encode()):
                            raise ChangeReviewError("the Review table has staged edits")
                        blobs = [(name, blob)]
                    _ = checked("read-tree", head if head else "--empty", env=environment)
                    for name, blob in blobs:
                        _ = checked("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}", env=environment)
                    tree = checked("write-tree", env=environment)
                    if head and tree == checked("rev-parse", head + "^{tree}"):
                        return
                    for name, blob in blobs:
                        _ = checked("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
                    commit = checked("commit-tree", tree, *(["-p", head] if head else []), "-m", subject)
                    updated = git("update-ref", "-m", subject, "HEAD", commit, head or "0" * len(commit))
                    if not updated.returncode:
                        return
                    if attempt == 4 or git("rev-parse", "--verify", "-q", "HEAD").stdout.strip() == head.encode():
                        raise ChangeReviewError(os.fsdecode(updated.stderr).strip() or "git update-ref failed")
    except (ChangeReviewError, OSError, UnicodeError) as error:
        reason = next(iter(str(error).splitlines()), type(error).__name__)
        if readiness is None:
            report_warning(ListCommitDeferred(
                f"change review: {paths[0]} written but not committed: {reason}; the next write commits it"))
        else:
            readiness.failures[paths[0]] = reason


def _table(path: Path, lines: list[str], section: str) -> tuple[list[str], int, int]:
    """The column names of the table under `section`, the index of its first row and one past its last."""
    try:
        start = next(index for index, line in enumerate(lines) if line.strip() == section)
    except StopIteration:
        raise ChangeReviewError(f"{path} has no `{section}` section") from None
    header = next((index for index in range(start + 1, len(lines))
                   if lines[index].startswith("| # |") or lines[index].startswith("## ")), None)
    if header is None or not lines[header].startswith("| # |"):
        raise ChangeReviewError(f"{path}: `{section}` has no `| # |` table")
    end = header + 1
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    return _cells(lines[header]), min(header + 2, end), end


def _join_cells(cells: Iterable[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _row(path: Path, columns: list[str], values: dict[str, str]) -> str:
    """A row with each column's value, in the table's own column order."""
    if unknown := [column for column in columns if column not in values]:
        raise ChangeReviewError(f"{path}: no value for the `{unknown[0]}` column")
    return _join_cells(values[column] for column in columns)


def _insert(lines: list[str], at: int, rows: list[str]) -> None:
    if at and not lines[at - 1].endswith("\n"):
        lines[at - 1] += "\n"
    lines[at:at] = [row + "\n" for row in rows]


@dataclass(frozen=True)
class JoinedLists:
    text: str
    names: change_routing.ListRowRemap
    renumbered: frozenset[str]
    dropped: frozenset[str]
    held: int


def _join_frontmatter(path: Path, lines: list[str], incoming: list[str]) -> None:
    def productions(text: list[str]) -> list[str]:
        if not text or text[0].strip() != FENCE:
            return []
        end = next((index for index, line in enumerate(text[1:], 1) if line.strip() == FENCE), None)
        if end is None:
            raise ChangeReviewError(f"{path}: unclosed frontmatter")
        return issues.header_fields(text[1:end], frozenset({PRODUCTIONS})).get(PRODUCTIONS, [])

    listed: dict[Path, str] = {}
    for value in (*productions(lines), *productions(incoming)):
        _ = listed.setdefault(Path(value).expanduser().absolute(), value)
    if not lines or lines[0].strip() != FENCE:
        lines[:0] = [f"{FENCE}\n", f"{FENCE}\n", "\n"]
    end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == FENCE)
    if listed:
        _set_key(lines, end, PRODUCTIONS, [f"{PRODUCTIONS}:\n", *(f'  - "{value}"\n' for value in listed.values())])
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == FENCE)
    name = _owner(path)
    _set_key(lines, end, "showrunner", [f"showrunner: {name}\n"])
    end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == FENCE)
    title = f"# {name} showrunner: changes to review\n"
    at = next((index for index in range(end + 1, len(lines))
               if lines[index].startswith(("# ", "## "))), end + 1)
    if at < len(lines) and lines[at].startswith("# "):
        lines[at] = title
    else:
        lines[at:at] = [title, "\n"]


def _joined_row_history(lines: list[str]) -> Iterable[tuple[str, str, bool]]:
    """Read old row keys, current row numbers, and List remap markers."""
    if not lines or lines[0].strip() != FENCE:
        return
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == FENCE), len(lines))
    for entry in issues.header_fields(lines[1:end], frozenset({JOINED_ROWS})).get(JOINED_ROWS, []):
        if match := re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9_.-]*/C[1-9]\d*) (C[1-9]\d*)( list-keys-moved)?", entry):
            yield match[1], match[2], bool(match[3])


def joined_key(key: str, *, folder: Path | None = None) -> str | None:
    """Read the current key that join records give a key whose row is gone."""
    lists = (lists_directory() if folder is None else folder).glob(PREFIX + "*.md")
    targets = {f"{_owner(path)}/{number}" for path in lists
               for old, number, _ in _joined_row_history(read(path).splitlines()) if old == key}
    return targets.pop() if len(targets) == 1 else None


def _record_joined_rows(source: Path, lines: list[str], incoming: list[str], names: change_routing.ListRowRemap) -> None:
    """Carry the recorded row keys through this join."""
    history: dict[tuple[str, str], bool] = {}
    for path, text in ((source, lines), (names.destination, incoming)):
        rows = names.rows[path]
        latest = ((f"{_owner(path)}/{row}", row, True) for row in rows)
        for key, row, remapped in (*_joined_row_history(text), *latest):
            if (moved := rows.get(row)) and key != names.destination_key + moved:
                history[key, moved] = remapped or history.get((key, moved), False)
    if history:
        end = next(i for i, line in enumerate(lines[1:], 1) if line.strip() == FENCE)
        entries = [f'  - "{key} {row}{" list-keys-moved" if remapped else ""}"\n'
                   for (key, row), remapped in sorted(history.items())]
        _set_key(lines, end, JOINED_ROWS, [f"{JOINED_ROWS}:\n", *entries])


def _join_rows(path: Path, lines: list[str]) -> dict[str, list[dict[str, str]]]:
    sections: dict[str, list[dict[str, str]]] = {}
    seen: set[str] = set()
    for section in (SECTION, REVIEWED):
        columns, first, end = _table(path, lines, section)
        if not {"#", "Change"} <= set(columns) or len(set(columns)) != len(columns):
            raise ChangeReviewError(f"{path}: invalid {section} columns")
        rows: list[dict[str, str]] = []
        for line in lines[first:end]:
            cells = _table_cells(line, columns)
            if len(cells) != len(columns) or not cells or not _number(cells[0]) or cells[0] in seen:
                raise ChangeReviewError(f"{path}: invalid or repeated row {line.strip()}")
            seen.add(cells[0])
            rows.append(dict(zip(columns, cells)))
        sections[section] = rows
    return sections


def _remap_prerequisite(row: dict[str, str], names: change_routing.ListRowRemap,
                        source: Path, destination: Path) -> None:
    value = row.get(URGENCY, "")
    if "after " not in value:
        return
    parts = value.split(",")
    for index, part in enumerate(parts):
        if match := re.fullmatch(r"(\s*after )(\S+)(\s*)", part):
            after = match[2]
            remapped = names.key(after, local=source)
            if destination == names.destination and remapped.startswith(names.destination_key):
                remapped = remapped.removeprefix(names.destination_key)
            parts[index] = match[1] + remapped + match[3]
    row[URGENCY] = ",".join(parts)


def _joined_lists(source: Path, destination: Path, old: str, new: str | None, report: list[str],
                  reported: Callable[[Collection[str]], frozenset[str]]) -> JoinedLists:
    lines = old.splitlines(keepends=True)
    incoming = new.splitlines(keepends=True) if new is not None else []
    base = _join_rows(source, lines)
    added: dict[str, list[dict[str, str]]] = (
        _join_rows(destination, incoming) if new is not None else {SECTION: [], REVIEWED: []})
    producers = {path: {row["#"]: _plain(producer) for rows in tables.values() for row in rows
                        if (producer := row.get(PRODUCER) or row.get(PRODUCTION))}
                 for path, tables in ((source, base), (destination, added))}
    by_change: dict[str, dict[str, str]] = {}
    for rows in base.values():
        for row in rows:
            _ = by_change.setdefault(_plain(row["Change"]), row)
    held = 0
    incoming_ids: dict[str, str] = {}
    renumbered: set[str] = set()
    additions: dict[str, list[dict[str, str]]] = {SECTION: [], REVIEWED: []}
    dropped: list[tuple[dict[str, str], dict[str, str]]] = []
    source_name, destination_name = _owner(source), _owner(destination)
    # A destination key keeps its change: destination rows keep their numbers, and a
    # source row takes a new number unless it is above every number the destination used.
    first_free = next_number(new or "")
    number = max(next_number(old), first_free)
    merged_numbers: dict[str, str] = {}
    numbered = sorted(((section, row) for section, rows in added.items() for row in rows),
                      key=lambda entry: _number(entry[1]["#"]))
    # A List report keeps its own reply and check only while its row stays its own.
    pairs = [(f"{source_name}/{duplicate['#']}", f"{destination_name}/{row['#']}") for _, row in numbered
             if (duplicate := by_change.get(_plain(row["Change"]))) is not None and not _plain(row.get("Verdict", ""))]
    reported_keys = reported({key for pair in pairs for key in pair}) if pairs else frozenset[str]()
    for section, row in numbered:
        previous = row["#"]
        duplicate = by_change.get(_plain(row["Change"]))
        verdict = _plain(row.get("Verdict", ""))
        if (duplicate is not None and not verdict
                and not reported_keys & {f"{source_name}/{duplicate['#']}", f"{destination_name}/{previous}"}):
            incoming_ids[previous] = merged_numbers.setdefault(duplicate["#"], previous)
            dropped.append((duplicate, row))
        else:
            incoming_ids[previous] = previous
            additions[section].append(row)
            if duplicate is not None:
                saved = json.dumps(_plain(duplicate.get("Verdict", "")), ensure_ascii=False)
                incoming_verdict = json.dumps(verdict, ensure_ascii=False)
                report.append(f"held {source_name}/{duplicate['#']} ({saved}) and "
                              + f"{destination_name}/{previous} ({incoming_verdict})")
                held += 1
    old_ids: dict[str, str] = {}
    for rows in base.values():
        for row in rows:
            previous = row["#"]
            if previous in merged_numbers:
                row["#"] = merged_numbers[previous]
            elif _number(previous) < first_free:
                row["#"] = f"C{number}"
                renumbered.add(row["#"])
                number += 1
            old_ids[previous] = row["#"]
    names = change_routing.ListRowRemap(destination, {source: old_ids, destination: incoming_ids}, producers)
    for rows in base.values():
        for row in rows:
            _remap_prerequisite(row, names, source, destination)
    for kept, row in dropped:
        _remap_prerequisite(row, names, destination, destination)
        for column, value in row.items():
            if not value or column == ITEM:
                continue
            if not kept.get(column):
                kept[column] = value
                report.append(f"carry {column.lower()} {destination_name}/{row['#']} -> {destination_name}/{kept['#']}")
            elif column == ADD_REQUEST:
                kept[column] = ", ".join(dict.fromkeys((*kept[column].split(", "), *value.split(", "))))
            elif column == "Review log":
                before = review_events.decode(_plain(kept[column]))
                events = dict.fromkeys((*before, *review_events.decode(_plain(value))))
                kept[column] = _cell(review_events.encode(tuple(sorted(events, key=lambda event: event.time.timestamp()))))
    for section in (SECTION, REVIEWED):
        joined = base[section]
        for row in additions[section]:
            _remap_prerequisite(row, names, destination, destination)
            joined.append(row)
        columns, _, _ = _table(source, lines, section)
        if incoming:
            extra, _, _ = _table(destination, incoming, section)
            columns.extend(column for column in extra if column not in columns)
        columns = list(dict.fromkeys((*columns, *(column for row in joined for column in row))))
        _, first, end = _table(source, lines, section)
        lines[first - 2:first] = [_join_cells(columns) + "\n", _join_cells("---" for _ in columns) + "\n"]
        lines[first:end] = [_join_cells(row.get(column, "") for column in columns) + "\n" for row in joined]
    _join_frontmatter(destination, lines, incoming)
    _record_joined_rows(source, lines, incoming, names)
    return JoinedLists("".join(lines), names, frozenset(renumbered), frozenset(row["#"] for _, row in dropped), held)


def _joined_queue_files(names: change_routing.ListRowRemap, report: list[str]) -> dict[Path, bytes | None]:
    updates: dict[Path, bytes | None] = {}
    previous = next(iter(names.rows))
    # A list name can be a prefix of another list name.
    lists = {*names.rows, *names.destination.parent.glob(PREFIX + "*.md")}
    queues = sorted(((queue(path), path) for path in lists), key=lambda entry: -len(entry[0]))

    def source_for(value: str, *, filename: bool = False) -> tuple[str, Path | None]:
        for name, path in queues:
            prefix = urgency.queue_state_path(name).stem if filename else name
            if value == prefix or value.startswith(prefix + "-"):
                target = queue(names.destination) if path in names.rows else name
                target = urgency.queue_state_path(target).stem if filename else target
                return target + value[len(prefix):], path
        return value, None

    def remap(key: str, source: Path | None) -> str:
        mapped = names.key(key, local=source)
        return mapped.removeprefix(names.destination_key) if "/" not in key else mapped

    files = [(path, *source_for(path.stem, filename=True)) for path in sorted(urgency.state_dir().glob("*.json"))]
    states: dict[Path, dict[str, object]] = {}
    originals: dict[Path, dict[str, object]] = {}
    for path, new_name, listing in sorted(files, key=lambda entry: entry[2] != previous):
        fields = delivery_state.read_fields(path)
        originals[path] = fields
        changed = dict(fields)
        source = fields.get("source")
        if isinstance(source, str):
            moved_source, source_list = source_for(source)
            if source_list is not None:
                changed["source"] = moved_source
                listing = source_list
                if moved_source != source:
                    report.append(f"remap {path} source {source} -> {moved_source}")
        current = fields.get("current")
        if isinstance(current, str):
            changed["current"] = remap(current, listing)
            if changed["current"] != current:
                report.append(f"remap {path} current {current} -> {changed['current']}")
        ended = fields.get("ended")
        if isinstance(ended, dict):
            mapped: dict[str, object] = {}
            for key, value in cast(dict[str, object], ended).items():
                destination_key = remap(key, listing)
                if destination_key != key:
                    report.append(f"remap {path} ended {key} -> {destination_key}")
                mapped[destination_key] = value
            changed["ended"] = mapped
        target = path.with_name(new_name + ".json")
        if path != target:
            updates[path] = None
            report.append(f"remap {path} -> {target}")
        if target in states:
            base = states[target]
            for key in ("current", "source"):
                if not base.get(key) and key in changed:
                    base[key] = changed[key]
            departed = {**cast(dict[str, object], changed.get("ended", {})),
                        **cast(dict[str, object], base.get("ended", {}))}
            if departed:
                base["ended"] = departed
        else:
            states[target] = changed
    for path, fields in states.items():
        if path in updates or fields != originals.get(path):
            updates[path] = (json.dumps(fields) + "\n").encode()
    return updates


def _joined_row_files(names: change_routing.ListRowRemap, report: list[str]) -> dict[Path, bytes | None]:
    from scripts.lib import scratch

    updates = _joined_queue_files(names, report)
    later = review_later.path()
    before = review_later.stored_times(later)
    keys = {f"{_owner(path)}/{row}": None for path, rows in names.rows.items() for row in rows}
    after = {key: value for key, value in before.items() if key not in keys}
    for key in keys:
        if key in before:
            moved = names.key(key)
            _ = after.setdefault(moved, before[key])
            if moved != key:
                report.append(f"remap {later} {key} -> {moved}")
    if after != before:
        updates[later] = (json.dumps(after) + "\n").encode()

    holds = scratch.holds_file()
    if holds.is_file():
        tasks = {f"row:{_owner(path)}-{row}": f"row:{_owner(names.destination)}-{moved}"
                 for path, rows in names.rows.items() for row, moved in rows.items()}
        fields = delivery_state.read_fields(holds)
        changed = False
        for value in fields.values():
            if isinstance(value, dict):
                hold = cast(dict[str, object], value)
                task = hold.get("task")
                if isinstance(task, str) and task in tasks and task != tasks[task]:
                    hold["task"] = tasks[task]
                    report.append(f"remap {holds} {task} -> {tasks[task]}")
                    changed = True
        if changed:
            updates[holds] = (json.dumps(fields) + "\n").encode()

    prefixes = tuple(f"after {_owner(path)}/" for path in names.rows)
    for path in sorted(names.destination.parent.glob(PREFIX + "*.md")):
        if path in names.rows:
            continue
        text = path.read_text(encoding="utf-8")
        if not any(prefix in text for prefix in prefixes):
            continue
        lines = text.splitlines(keepends=True)
        for section in (SECTION, REVIEWED):
            columns, first, end = _table(path, lines, section)
            if URGENCY not in columns:
                continue
            for index in range(first, end):
                row = dict(zip(columns, _table_cells(lines[index], columns)))
                if not any(prefix in row.get(URGENCY, "") for prefix in prefixes):
                    continue
                before_rank = row[URGENCY]
                _remap_prerequisite(row, names, path, path)
                if row[URGENCY] != before_rank:
                    lines[index] = _row(path, columns, row) + "\n"
                    report.append(f"remap {path} {row['#']} {before_rank} -> {row[URGENCY]}")
        if (updated := "".join(lines)) != text:
            updates[path] = updated.encode()
    return updates


@contextmanager
def _join_list_locks(path: Path, root: Path) -> Generator[None]:
    from scripts.lib import scratch

    with ExitStack() as locks:
        if root.is_dir():
            _ = locks.enter_context(review_delivery_lock(root))
        _ = locks.enter_context(_list_lock(path))
        if path.is_file():
            if root.is_dir():
                _ = locks.enter_context(image_reference_lock())
            console_folder = root / change_routing.CONSOLE_FOLDER
            if console_folder.is_dir():
                _ = locks.enter_context(file_lock.exclusive(console_folder / change_routing.SEEN_LOCK))
            alerts = root / change_routing.UNROUTED_FOLDER
            for receipt in sorted(alerts.glob("*.json")):
                _ = locks.enter_context(file_lock.exclusive(receipt.with_suffix(".lock")))
            if review_later.path().parent.is_dir():
                _ = locks.enter_context(review_later.locked())
            if urgency.state_dir().is_dir():
                _ = locks.enter_context(urgency.locked())
            holds = scratch.holds_file()
            if holds.parent.is_dir():
                _ = locks.enter_context(file_lock.exclusive(holds.with_name(holds.name + ".lock")))
        yield


def _join_list_changes(source: Path, destination: Path, root: Path, *, backup: bool, locks: ExitStack | None = None
                       ) -> tuple[JoinedLists, dict[Path, bytes | None], list[str]]:
    for path in (source, destination):
        if path.is_symlink():
            raise ChangeReviewError(f"{path}: expected a regular review list")
    old = source.read_bytes()
    try:
        new = destination.read_text(encoding="utf-8")
    except FileNotFoundError:
        new = None
    report: list[str] = []
    joined = _joined_lists(source, destination, old.decode(), new, report, _list_items_api().reported_change_keys)
    updates = change_routing.remap_review_link_files(root, joined.names, report)
    updates.update(_joined_row_files(joined.names, report))
    retained = joined.names.rows[source]
    incoming = joined.names.rows[destination]
    prefix = joined.names.destination_key
    original_keys = {prefix + current: prefix + previous for previous, current in incoming.items() if previous != current}
    original_keys.update({prefix + current: f"{_owner(source)}/{previous}" for previous, current in retained.items()})
    updates.update(_list_items_api().remap_change_item_keys(joined.names, original_keys, locks))
    updates[destination] = joined.text.encode()
    if backup or new is not None:
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
        saved = source.with_name(source.name + ".backup-" + stamp)
        if saved.exists():
            raise ChangeReviewError(f"{saved}: backup already exists")
        updates[saved] = old
    updates[source] = None
    return joined, updates, report


class ReviewStateRestoreFailed(ChangeReviewError):
    """Publication failed and the previous files could not be restored."""


@contextmanager
def _publish_review_files(updates: Mapping[Path, bytes | None], source: Path) -> Generator[None]:
    """Restore the original files if publication or its follow-up fails."""
    before: dict[Path, tuple[bytes, int]] = {}
    for path in updates:
        if path.is_symlink():
            raise ChangeReviewError(f"{path}: expected a regular file")
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ChangeReviewError(f"{path}: expected a regular file")
        before[path] = path.read_bytes(), stat.S_IMODE(mode)
    changed: list[Path] = []
    with ExitStack() as preparations:
        replacements: dict[Path, Path] = {}
        for path, value in updates.items():
            if value is not None:
                mode = before[path][1] if path in before else before[source][1] if path.name.startswith(PREFIX) else 0o600
                replacements[path] = preparations.enter_context(prepared_replacement(path, value, mode=mode))
        try:
            for path in updates:
                if path in replacements:
                    os.replace(replacements[path], path)
                else:
                    path.unlink()
                changed.append(path)
            for parent in dict.fromkeys(path.parent for path in changed):
                sync_folder(parent)
            yield
            for path in replacements:
                if path.name.startswith(PREFIX) and path.suffix == '.md':
                    _refresh_reviewed_ranges(path)
        except BaseException as error:
            failures: list[str] = []
            for path in reversed(changed):
                try:
                    if path in before:
                        previous, mode = before[path]
                        write_bytes_atomic(path, previous, mode=mode)
                    else:
                        path.unlink()
                        sync_folder(path.parent)
                except OSError as failure:
                    failures.append(str(failure))
            if failures:
                raise ReviewStateRestoreFailed(
                    f"{error}. Could not restore the review state. " + " ".join(failures)) from error
            raise

        finally:
            if list_writes := tuple(path for path in changed if path.parent.name == "list" and path.suffix == ".md"):
                _list_items_api().publish_list_replacements(list_writes)


def _join_paths(folder: Path, old: str, new: str) -> tuple[Path, Path]:
    try:
        staff.validate_name("showrunner", old)
        staff.validate_name("showrunner", new)
    except staff.StaffRefused as error:
        raise ChangeReviewError(str(error)) from error
    if old == new:
        raise ChangeReviewError("Use different showrunner names for --from and --to.")
    folder = folder.resolve()
    return folder / f"{PREFIX}{old}.md", folder / f"{PREFIX}{new}.md"


CHANGES_ON_LIST = "Changes are on the List now"


@admitted
@item_changes.session
def rename_list(old: str, new: str, rename: Callable[[], Result]) -> Result:
    """Carry a showrunner's list in the same operation as its staff rename."""
    if item_changes.moved():
        # The original list name identifies the delivery files for retries.
        print(f"{CHANGES_ON_LIST}, so the rename changed no change list.")
        return rename()
    folder = change_routing.lists_directory_if_configured()
    if folder is None or not folder.is_dir():
        return rename()
    source, destination = _join_paths(folder, old, new)
    root = change_routing.review_root()
    with _join_list_locks(source, root), ExitStack() as locks:
        if not source.exists() and not source.is_symlink():
            return rename()
        _, updates, _ = _join_list_changes(source, destination, root, backup=False, locks=locks)
        with _publish_review_files(updates, source):
            return rename()


@item_changes.session
def join_lists(old: str, new: str, *, dry_run: bool = False) -> list[str]:
    source, destination = _join_paths(lists_directory(), old, new)
    if item_changes.moved():
        return [f"{CHANGES_ON_LIST}, so join-lists wrote nothing."]
    root = change_routing.review_root()
    if dry_run:
        joined, updates, report = _join_list_changes(source, destination, root, backup=True)
    else:
        with _join_list_locks(source, root), ExitStack() as locks:
            joined, updates, report = _join_list_changes(source, destination, root, backup=True, locks=locks)
            with _publish_review_files(updates, source):
                pass
    retained = joined.names.rows[source]
    incoming = joined.names.rows[destination]
    renumbered = joined.renumbered
    joined_rows = {incoming[row] for row in joined.dropped}
    lines = [f"{'renumber' if moved in renumbered else 'join' if moved in joined_rows else 'keep'} {old}/{row} -> {new}/{moved}"
             for row, moved in retained.items()]
    lines.extend(f"drop {new}/{row} -> {new}/{incoming[row]}" for row in sorted(joined.dropped, key=_number))
    lines.extend(report)
    lines.extend(f"{'remove' if value is None else 'write'} {path}" for path, value in updates.items())
    lines.append(f"Rows kept: {len(retained)}. Dropped: {len(joined.dropped)}. "
                 + f"Renumbered: {len(renumbered)}. Held: {joined.held}.")
    return lines


def queue(path: Path) -> str:
    """The name urgency.py pins this list's current row under."""
    return urgency.CHANGE_QUEUE_PREFIX + _owner(path)


def _add_column(path: Path, lines: list[str], section: str, name: str, *, pad_rows: bool = True) -> None:
    """Give the table under `section` an empty last column `name`, unless it has one."""
    columns, first, end = _table(path, lines, section)
    if name in columns:
        return
    header = first - 2
    for index in range(header, end if pad_rows else first):
        cell = f" {name} |" if index == header else " --- |" if index == header + 1 else " |"
        if index >= first:
            cell = " |" * _omitted_table_cells(columns, len(_cells(lines[index]))) + cell
        content = lines[index].rstrip("\r\n")
        lines[index] = content + cell + (lines[index][len(content):] or "\n")


def _rank(row: dict[str, str]) -> tuple[urgency.Urgency, str]:
    """A row's urgency and prerequisite, from its Urgency cell."""
    try:
        return urgency.parse_cell(row.get(URGENCY, ""))
    except urgency.UrgencyError as error:
        raise ChangeReviewError(f"{row.get('#', '')}: {error}") from None


def _number(row_text: str) -> int:
    found = re.match(r"C(\d+)$", row_text)
    return int(found.group(1)) if found else 0


def _row_day(row: dict[str, str], *, sources: list[Path] | None = None) -> datetime | None:
    """The day the row's Merged cell starts with, or the day of its verdict: the row's age."""
    merged = row.get("Merged", "")
    try:
        return datetime.fromisoformat(merged.split(" ", 1)[0])
    except ValueError:
        with suppress(ValueError):
            return datetime.fromisoformat(row.get("Date", ""))
        if sources is not None and merged not in ("", NOT_YET, "—"):
            raise
        return None


def row_entries(rows: list[dict[str, str]], *, sources: list[Path] | None = None) -> list[urgency.Entry[dict[str, str]]]:
    """The rows as urgency.py entries, by C number: each with its level, day and prerequisite."""
    entries: list[urgency.Entry[dict[str, str]]] = []
    for row in sorted(rows, key=lambda row: _number(row.get("#", ""))):
        level, after = _rank(row)
        entries.append(urgency.Entry(row.get("#", ""), row, level, _row_day(row, sources=sources), after=after))
    return entries


def prerequisite_key(after: str, source: Path, current: Path) -> str:
    """Map a stored prerequisite to its key in the current list's queue."""
    if after and "/" not in after and source.absolute() != current.absolute():
        after = f"{_owner(source)}/{after}"
    return after.removeprefix(f"{_owner(current)}/")


def ordered(rows: list[dict[str, str]], path: Path) -> list[dict[str, str]]:
    """The rows in urgency.py's order: the pinned row first while it waits, then by urgency, then by C
    number; a row the user moved to the end last."""
    entries = [replace(entry, after=prerequisite_key(entry.after, path, path)) for entry in row_entries(rows)]
    return [entry.item for entry in urgency.queue_order(entries, queue(path))]


def _sort(path: Path, lines: list[str]) -> None:
    """Write the To review rows in the order `show` takes them."""
    columns, first, end = _table(path, lines, SECTION)
    rows = {_cells(line)[0]: line for line in lines[first:end]}
    named = [dict(zip(columns, (_plain(cell) for cell in _table_cells(line, columns)))) for line in lines[first:end]]
    lines[first:end] = [rows[row["#"]] for row in ordered(named, path)]


def _refuse_image_problem(change: PublicationChange, reason: str) -> None:
    """Refuse an image failure when the caller has no scan diagnostic handler."""
    raise ChangeReviewError(f"{change.checkpoint[:SHORT]}: {reason}")


def _retired_unit_parent(producer: staff.StaffId, record: staff.StaffSnapshot) -> str | None:
    """Return None without retirement evidence. Return an empty string if the evidence has no parent."""
    member = record.rows_by_id.get(producer)
    if member is not None and member.kind == "unit" and isinstance(member.worktree, staff.RemovedWorktree):
        return str(member.parent.id) if isinstance(member.parent, staff.ReportsTo) else ""
    receipt = record.retirement_cleanup.get(producer)
    if isinstance(receipt, staff.RetiredUnitCopyCleanup):
        return str(receipt.parent)
    if isinstance(receipt, staff.RetirementCheckoutClaim):
        return ""
    return None


class _PendingItemBinding(TypedDict):
    row: str
    entry: int
    merged: str
    request: str
    image: NotRequired[str]


class _PublicationJournal(TypedDict):
    complete: NotRequired[bool]
    bindings: list[_PendingItemBinding]
    reported_warnings: list[str]
    requester: NotRequired[staff.StaffId | list_exchange.Nate]


class RoutedChangeRequester(Enum):
    OWNER = "the owner of the routed change"


@dataclass(frozen=True)
class _PendingPublication:
    rows: list[str]
    items: dict[str, Visible]
    journal: _PublicationJournal


@dataclass(frozen=True)
class _ItemPublicationIntent:
    listing: Path
    files: tuple[Path, ...]
    path: Path
    request_id: str


def publication_intent(path: Path, production: Path, merged: str, items: Sequence[Visible], request_id: str, *,
                        automatic_image: str, requested_item: WorkListItem | NoWorkListItem) -> _ItemPublicationIntent:
    destination = (str(path.resolve()), str(production.resolve()), merged)
    changes = tuple(replace(item, image="") for item in items)
    request = tuple(replace(item, fallback_items=(), reason_items=(),
                            work_item=requested_item if request_id else item.work_item) for item in changes)
    digest = sha256(repr((*destination, request)).encode()).hexdigest()
    legacy = sha256(repr((*destination, changes)).encode()).hexdigest()
    digests = tuple(dict.fromkeys((digest, legacy)))
    folder = change_routing.review_root() / ".change-publication"
    files = tuple(folder.glob("*.json")) if item_changes.moved() else ()

    def matches_for(pattern: str) -> Iterable[Path]:
        if item_changes.moved():
            return (saved for saved in files if saved.match(pattern))
        return folder.glob(pattern)

    if automatic_image:
        image_digest = sha256(automatic_image.encode()).hexdigest()
        matches = [saved for key in digests for saved in matches_for(f"{key}.{image_digest}.*.auto.json")]
        if matches:
            if len(matches) != 1:
                raise ChangeReviewError("Several automatic add requests are pending. Repeat with --request-id.")
            saved, = matches
            return _ItemPublicationIntent(path, files, saved, saved.name.split(".")[-3])
        return _ItemPublicationIntent(path, files, folder / f"{digest}.{image_digest}.{request_id}.auto.json", request_id)
    if request_id:
        matches = [saved for key in digests for saved in matches_for(f"{key}.*.{request_id}.auto.json")]
        if len(matches) > 1:
            raise ChangeReviewError(f"Several automatic adds use request ID {request_id}.")
        if matches:
            return _ItemPublicationIntent(path, files, matches[0], request_id)
        suffix = f".{request_id}.json"
        names = [f"{key}.{request_id}.auto.json" for key in digests]
    else:
        suffix = ".json"
        names = []
    names.extend(f"{key}{suffix}" for key in digests)
    saved = next((folder / name for name in names if record_store.saved_path_exists(folder / name)),
                 folder / f"{digest}{suffix}")
    return _ItemPublicationIntent(path, files, saved, request_id)


@final
class _ItemPublication:
    """Track the entries of one request across stops and edits to the saved words."""

    def __init__(self, intent: _ItemPublicationIntent, changes: Sequence[Visible | PublicationChange],
                 merge: str, journal: _PublicationJournal, preview: bool) -> None:
        self.path = intent.path
        self.preview = preview
        self.manual = any(isinstance(change, Visible) for change in changes)
        self.journals: dict[Path, _PublicationJournal] = {}
        for path in intent.files:
            stored = cast(_PublicationJournal | list[_PendingItemBinding], json.loads(path.read_text(encoding="utf-8")))
            if isinstance(stored, list):
                self.journals[path] = {"bindings": stored, "reported_warnings": []}
            elif path == self.path or not stored.get("complete"):
                self.journals[path] = stored
        self.retry = self.path in self.journals
        self.journal: _PublicationJournal = self.journals.get(self.path, journal)
        prior = self.journal["bindings"]
        request = intent.request_id
        if not request and self.manual:
            request = prior[0]["request"] if prior else uuid4().hex
        self.requests = [(request or change.pair_source or change.checkpoint, change.entry or i)
                         if isinstance(change, PublicationChange) else (request, i)
                         for i, change in enumerate(changes, 1)]
        self.bindings: dict[int, _PendingItemBinding] = {}
        self.saved: dict[int, dict[str, str]] = {}
        wanted = {identity: i for i, identity in enumerate(self.requests)}
        index = item_changes.index()
        self.merge = merge
        self.reserved: set[str] = set()
        self.sources: dict[int, Path] = {}
        self.recovered: set[Path] = set()
        self.legacy: dict[tuple[Path, str], str] = {}
        entries = index.entries.get(intent.listing.name, {})
        def other_item(position: int, key: str, row: Mapping[str, str]) -> bool:
            """A new record can take the number of a withdrawn entry. The key keeps the first item of the entry after a move."""
            item = change.item if isinstance(change := changes[position], PublicationChange) else change
            return (_withdrawn(row) and item.from_record and isinstance(item.work_item, WorkListItem)
                    and item.work_item.identity in index.items and item_changes.native(key)
                    and key.split("/")[2] != item.work_item.identity)
        for path, saved in self.journals.items():
            for binding in saved["bindings"]:
                key = binding["row"]
                if not binding["request"] and re.fullmatch(r"C[0-9]+", key):
                    full = item_changes.row_key(intent.listing, key)
                    row = entries.get(full)
                    if not row or row["Merged"] != binding["merged"] or not _of_merge(row["Merged"], merge):
                        continue
                    for i, change in enumerate(changes):
                        item = change.item if isinstance(change, PublicationChange) else change
                        if item.change == row["Change"] and i not in self.saved:
                            self.saved[i] = row
                            self.legacy[path, key] = full
                            self.recovered.add(path)
                            break
                    continue
                if key:
                    self.reserved.add(key)
                position = wanted.get((binding["request"], binding["entry"]))
                if position is None or binding["merged"] != merge:
                    continue
                self.recovered.add(path)
                self.bindings[position] = binding
                self.sources[position] = path
                if key in entries and not other_item(position, key, entries[key]):
                    self.saved[position] = entries[key]
        self.retry |= bool(self.recovered)
        for key, holder in index.holders.items():
            details = cast(new_records.ChangeDetails, index.items[holder].item.record_details[key])
            if "entry" in details and details["merge"] == merge:
                position = wanted.get((details["request"], details["entry"]))
                if position is not None:
                    row = index.entries[details["listing"]][key]
                    # A person who withdrew the row answered the change. A live row of the same change goes first.
                    if (not _unlinked(row) and not other_item(position, key, row)
                            and (position not in self.saved or _withdrawn(self.saved[position]))):
                        self.saved[position] = row
        if intent.request_id and not self.retry and len(self.saved) == len(changes):
            raise ChangeReviewError(f"{self.saved[0]['#']}: the add request is already saved")

    def prepare(self, images: dict[int, str]) -> None:
        for i, image in images.items():
            request, entry = self.requests[i]
            if i in self.bindings:
                continue
            binding: _PendingItemBinding = {"request": request, "entry": entry, "merged": self.merge,
                                             "row": "", "image": image}
            self.bindings[i] = binding
            self.sources[i] = self.path
            self.journal["bindings"].append(binding)
            self.journals[self.path] = self.journal
        if self.path in self.sources.values():
            self.persist(self.path)

    def persist(self, path: Path) -> None:
        if not self.preview:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(path, json.dumps(self.journals[path]).encode(), mode=0o600)

    def assign(self, position: int, key: str) -> str:
        binding = self.bindings[position]
        previous = binding["row"]
        holders = item_changes.index().holders
        if previous and previous.split("/")[2:3] == key.split("/")[2:3] and previous not in holders:
            return previous
        prefix, _, suffix = key.rpartition("/")
        base = f"{prefix}/{suffix.split('-')[0]}"
        count = 1
        while key in self.reserved or key in holders:
            count += 1
            key = f"{base}-{count}"
        binding["row"] = key
        self.reserved.add(key)
        self.persist(self.sources[position])
        return key

    def live_rows(self, changes: Sequence[Visible | PublicationChange], settled: Iterable[int]) -> dict[str, Visible]:
        """Name the row of each settled change that had its entry before this write."""
        found: dict[str, Visible] = {}
        for i in settled:
            if isinstance(change := changes[i], PublicationChange) and i in self.saved and not _withdrawn(self.saved[i]):
                found[self.saved[i]["#"]] = change.item
        return found

    def finish(self, rows: list[str]) -> list[str]:
        if not self.preview:
            holders = item_changes.index().holders
            for path in self.recovered.union(self.sources.values()):
                journal = self.journals[path]
                if not all(self.legacy.get((path, b["row"]), b["row"]) in holders for b in journal["bindings"]):
                    continue
                if path == self.path:
                    path.unlink()
                    sync_folder(path.parent)
                else:
                    journal["complete"] = True
                    self.persist(path)
        if self.retry or self.manual and self.saved and self.bindings:
            written = {row_id(row): row for row in rows}
            # A scan does not report a row that a person withdrew. A stopped publication still gets a row that a tool
            # took back, so this uses _answered. A manual add always gets its row.
            saved = {i: row for i, row in self.saved.items() if self.manual or not _answered(row)}
            return [_join_cells(_cell(value) for value in saved[i].values()) if i in saved
                    else written[self.bindings[i]["row"]] for i in sorted(self.bindings.keys() | saved.keys())
                    if i in saved or self.bindings[i]["row"] in written]
        return rows


def _pending_publication(intent: Path, path: Path, items: Sequence[Visible]) -> _PendingPublication:
    empty = _PendingPublication([], {}, {"bindings": [], "reported_warnings": []})
    if not record_store.saved_path_exists(intent):
        return empty
    stored = cast(list[_PendingItemBinding] | _PublicationJournal, json.loads(intent.read_text(encoding="utf-8")))
    journal: _PublicationJournal = {"bindings": stored, "reported_warnings": []} if isinstance(stored, list) else stored
    saved = journal["bindings"]
    text = read(path)
    lines = text.splitlines(keepends=True)
    current = {row["#"]: row for row in _changes(text)}
    planned: dict[str, _PendingItemBinding] = {}
    for entry in saved:
        number = entry["row"]
        row = current.get(number, {})
        if request := entry["request"]:
            if request in row.get(ADD_REQUEST, "").split(", "):
                planned[number] = entry
            elif len(saved) == 1:
                matches = [identity for identity, fields in current.items()
                           if request in fields.get(ADD_REQUEST, "").split(", ")]
                if len(matches) == 1:
                    planned[matches[0]] = entry
        elif (row.get("Change") == items[entry["entry"]].change and row.get("Merged", "") == entry["merged"]
              and not row.get(ADD_REQUEST)
              and ("image" not in entry or row.get(IMAGE, "") == entry["image"])):
            planned[number] = entry
    if not planned:
        intent.unlink()
        sync_folder(intent.parent)
        return empty
    if len(planned) != len(saved):
        raise ChangeReviewError(f"{intent}: some pending Review rows are missing")
    rows = [line.rstrip("\r\n") for line in lines
            if _NUMBER.match(line) and row_id(line) in planned]
    return _PendingPublication(rows, {number: items[entry["entry"]] for number, entry in planned.items()}, journal)


def _clear_publication_intent(intent: Path, path: Path, rows: Sequence[str]) -> None:
    numbers = {row_id(row) for row in rows}
    text = read(path)
    bound = {row["#"]: row[ITEM] for row in _changes(text) if row.get(ITEM) and row["#"] in numbers}
    if len(bound) != len(numbers) or not bound:
        return
    with record_store.list_destination_lock():
        destinations = _ChangeItems({path: text}, include_aliases=False)
        if all(destinations.direct_links.get(f"{_owner(path)}/{number}") == {identity}
               for number, identity in bound.items()):
            sync_folder(path.parent)
            intent.unlink()
            sync_folder(intent.parent)


@dataclass(frozen=True)
class ListRehearsal:
    """Use copies of the tables on the source route. Keep List changes in memory."""
    folder: Path

    @classmethod
    def of(cls, folder: Path) -> ListRehearsal:
        """Read the original tables when the List holds the changes."""
        if item_changes.moved():
            return cls(lists_directory())
        for source in sorted(lists_directory().glob(PREFIX + "*.md")):
            _ = shutil.copyfile(source, folder / source.name)
        return cls(folder)

    def copy(self, path: Path) -> Path:
        """The copy of a list. A list outside the list folder has no copy, so the rehearsal stops."""
        if path.resolve().parent != lists_directory().resolve():
            raise ChangeReviewError(f"{path}: the rehearsal has no copy of this list")
        return self.folder / path.name

    def paths(self) -> list[Path]:
        return sorted({*self.folder.glob(PREFIX + "*.md"), *item_changes.paths(self.folder)})


def _rehearsed_item(item: Visible) -> str:
    """The Item cell that the item link writes after a real write; the rehearsal saves no link."""
    return _cell(item.work_item.identity) if isinstance(item.work_item, WorkListItem) else ""


@item_changes.session
def append_rows(path: Path, changes: Sequence[Visible | PublicationChange], day: date, merged: str, production: Path,
                rank: str = "", owners: Sequence[Path] = (),
                producers: Sequence[staff.StaffId | UnknownProducer] = (), *,
                record: staff.StaffSnapshot, repo: Path = _CURRENT_REPO,
                on_hold: Callable[[PublicationChange], None] | None = None,
                merge_changes: Sequence[PublicationChange] = (), added_at: datetime | None = None,
                on_image_problem: Callable[[PublicationChange, str], None] = _refuse_image_problem,
                readiness: _ReadinessCommits | None = None, bind_items: bool = False, request_id: str = "",
                automatic_image: str = "", requested_item: WorkListItem | NoWorkListItem = NoWorkListItem.UNNAMED,
                requester: staff.StaffId | list_exchange.Nate | RoutedChangeRequester = RoutedChangeRequester.OWNER,
                rehearsal: ListRehearsal | None = None, settled: list[PublicationChange] | None = None,
                before_push: bool = False, live: dict[str, Visible] | None = None) -> list[str]:
    """Add changes to To review with fixed staff IDs from record.

    owners supplies production documents; producers supplies fixed staff IDs for plain Visible changes.
    merge_changes supplies every change of this merge routed to this list.
    added_at puts the time of day after the date in the Merged cell.
    requested_item identifies the explicit item for a manual add retry.
    rehearsal runs the same write on its copy of the list and saves nothing else (List 2649).
    settled receives each change that has its row after the write: a new row, a filled entry or a covering row.
    A change that waits for a step or for its image is not settled (List 2467 rule 1).
    The scan uses the row numbers in live to find the saved item and time after publication.
    """
    if not changes:
        return []
    items = [change.item if isinstance(change, PublicationChange) else change for change in changes]
    for index, item in enumerate(items):
        if not item.from_record:
            _require_row_image(item.image, f"change {index + 1} ({item.change})")
    row_owners = [change.source.production if isinstance(change, PublicationChange) and isinstance(change.source, UnitSource)
                  else owners[index] if owners else production for index, change in enumerate(changes)]
    row_producers = [change.producer if isinstance(change, PublicationChange)
                     else producers[index] if producers else UnknownProducer() for index, change in enumerate(changes)]

    identities: list[str] = []
    producer_cells: list[str] = []
    for change, owner, producer in zip(changes, row_owners, row_producers):
        retired_parent = _retired_unit_parent(producer, record) if isinstance(producer, str) else None
        if isinstance(change, PublicationChange):
            identity = str(unit_lookup.doc_owner(owner, record).id)
        elif isinstance(producer, str) and retired_parent is None:
            identity = str(producer)
        else:
            identity = retired_parent or row_production(owner, record)
        identities.append(identity)
        producer_cells.append(identity if retired_parent is not None else str(producer) if isinstance(producer, str) else "")
    unregistered: set[str] = set()
    pending_rows: list[str] = []
    work_items: dict[str, Visible] = {}
    publication: _ItemPublicationIntent | None = None
    plan: _ItemPublication | None = None
    journal: _PublicationJournal = {"bindings": [], "reported_warnings": []}
    if requester is not RoutedChangeRequester.OWNER:
        journal["requester"] = requester

    filled: list[str] = []
    settled_indices: list[int] = []
    covered_rows: dict[PublicationChange, dict[str, str]] = {}

    def write(lines: list[str]) -> list[str]:
        filled.clear()
        settled_indices.clear()
        if request_id:
            for candidate in (path, *(other for other in path.parent.glob(f"{PREFIX}*.md") if other != path)):
                try:
                    contents = "".join(lines) if candidate == path else read(candidate)
                except (OSError, UnicodeError):
                    continue
                if request_id in contents:
                    for row in _changes(contents):
                        if request_id in row.get(ADD_REQUEST, "").split(", "):
                            raise ChangeReviewError(f"{_owner(candidate)}/{row['#']}: the add request is already saved")
        existing = _changes("".join(lines)) if any(isinstance(change, PublicationChange) for change in changes) else []
        nonlocal covered_rows
        entries = item_changes.rows(path)
        if item_changes.moved():
            existing = [r for r in existing if item_changes.row_key(path, r["#"]) not in item_changes.index().holders]
            entries = [r for r in entries if not _unlinked(r)]
        if on_hold is not None:
            existing = [row for row in existing if not _unlinked(row)]
        # A change from a table has no saved entry number. Its words or its producer show which line it covers.
        legacy = existing + [r for r in entries if _from_table(path, r)] if item_changes.moved() else existing
        existing.extend(entries)
        manual = _manual_cover(existing, merge_changes, merged) if on_hold is not None else {}
        if manual:
            # A manual row that covers a picture cannot also take another line by producer.
            reserved = {row["#"] for row in manual.values()}
            legacy = [row for row in legacy if row["#"] not in reserved]
        covered_rows = _merge_covered(legacy, merge_changes, repo, merged, manual)
        selected: list[int] = []
        # Two commits of one merge can carry the same line for one item; the first one takes the row.
        # A line with no item cell takes its checkpoint's item later, so its checkpoint stands for the item.
        lines_taken: dict[tuple[str, str, str, str], str] = {}
        for index in _fill_order(changes, existing, repo):
            change = changes[index]
            if plan and index in plan.saved and not (isinstance(change, PublicationChange) and change.entry_fill):
                if isinstance(change, PublicationChange):
                    lines_taken[_line_identity(change)] = change.checkpoint
                settled_indices.append(index)
                continue
            if isinstance(change, PublicationChange) and change.entry_fill:
                # The line fills the entry of its item that has no check steps, else it does nothing.
                try:
                    fill = _enrich_entry(path, lines, change.item, merged, plan.requests[index] if plan else None, rehearsal is not None)
                except ChangeReviewError as error:
                    # A line image that is gone stops only this fill; the entry waits and the other rows go on.
                    on_image_problem(change, str(error))
                    continue
                if fill:
                    filled.append(fill)
                settled_indices.append(index)
                continue
            if isinstance(change, PublicationChange):
                line = _line_identity(change)
                if line in lines_taken and (not plan or not change.entry and lines_taken[line] != change.checkpoint):
                    settled_indices.append(index)
                    continue
                if change in manual:
                    settled_indices.append(index)
                    continue
                if change.pair_source:
                    # A pair text entry: only a row of its merge with its own words on its item covers it.
                    if entry := _entry_row(existing, change.item, merged, match_words=True):
                        # A row that this write adds has no number yet. It is live through the write.
                        if "#" in entry:
                            covered_rows[change] = entry
                        settled_indices.append(index)
                        continue
                # List 2649: only a row of its own merge on its own item covers a record entry.
                elif change.item.from_record:
                    if entry := covered_rows.get(change) or _entry_row(existing, change.item, merged):
                        if "#" in entry:
                            covered_rows[change] = entry
                        settled_indices.append(index)
                        continue
                elif (change in covered_rows or (not merge_changes and _covered(legacy, change, repo))
                        or _brought_by_another_row(existing, change, repo, merged)):
                    settled_indices.append(index)
                    continue
                # An entry with no check steps takes the unit's line, also when nate approved its picture (List 2607).
                ready = not isinstance(change.item.readiness, AfterStep) or on_hold is None
                if (ready and not change.item.from_record
                        and (fill := _enrich_entry(path, lines, change.item, merged, plan.requests[index] if plan else None,
                                                   rehearsal is not None)) is not None):
                    if fill:
                        filled.append(fill)
                        if live is not None:
                            live[row_id(fill)] = change.item
                    settled_indices.append(index)
                    continue
                if (approved := image_store.approved_at(change.item.image)) is not None:
                    print(f"covered: image {change.item.image} approved {approved.astimezone(user_zone()):%Y-%m-%d}")
                    settled_indices.append(index)
                    continue
                if isinstance(change.item.readiness, AfterStep) and on_hold is not None:
                    on_hold(change)
                    continue
                existing.append({"Change": change.item.change, "Merged": merged,
                                 **({ITEM: change.item.work_item.identity} if change.pair_source
                                    and isinstance(change.item.work_item, WorkListItem) else {})})
                lines_taken[line] = change.checkpoint
            selected.append(index)
        if not selected:
            return []
        number = 0 if item_changes.moved() else next_number("".join(lines))
        row_images: dict[int, str] = {}
        for index in selected:
            try:
                row_images[index] = ("" if items[index].from_record
                                     else _row_image(items[index].image, "change" if item_changes.moved()
                                                     else f"C{number + len(row_images)}",
                                                     preview=rehearsal is not None and item_changes.moved()))
            except ChangeReviewError as error:
                change = changes[index]
                if not isinstance(change, PublicationChange):
                    raise
                on_image_problem(change, str(error))
        selected = list(row_images)
        settled_indices.extend(selected)
        if not selected:
            return []
        plain = [change for change in changes if isinstance(change, Visible)]
        added = f"{day.isoformat()} {added_at:%H:%M}" if added_at is not None else day.isoformat()
        if item_changes.moved():
            assert plan is not None
            added_now = [item for index in selected if index not in plan.bindings and isinstance(item := changes[index], Visible)]
            if merged and (held := _held(pending(path), added_now, merged)):
                raise ChangeReviewError(f"{held} already holds that change from merge {merged}; no row added")
            plan.prepare(row_images)
            saved = item_changes.publish_rows(path, production, record, items, row_images, identities, producer_cells,
                merged, added, plan.requests, rank, plan.journal.get("requester"),
                rehearsal is not None, _print_warning, before_push=before_push, assign=plan.assign)
            if live is not None:
                live.update((row["#"], items[index]) for index, row in zip(row_images, saved))
            return [_join_cells(_cell(value) for value in row.values()) for row in saved]
        if rank:
            _add_column(path, lines, SECTION, URGENCY)
        _add_column(path, lines, SECTION, PRODUCTION)
        _add_column(path, lines, SECTION, PRODUCER)
        # A record entry keeps a place for the picture that the unit's line brings later, before the Item column.
        if any(row_images.values()) or any(isinstance(change := changes[index], PublicationChange)
                                           and change.item.from_record for index in selected):
            _add_column(path, lines, SECTION, IMAGE)
        columns, first, end = _table(path, lines, SECTION)
        current = (dict(zip(columns, map(_plain, _table_cells(line, columns)))) for line in lines[first:end])
        if merged and (held := _held(current, plain, merged)):
            raise ChangeReviewError(f"{held} already holds that change from merge {merged}; no row added")
        if bind_items:
            _add_column(path, lines, SECTION, ITEM)
            if request_id:
                _add_column(path, lines, SECTION, ADD_REQUEST)
            columns, _, end = _table(path, lines, SECTION)
        when = f"{added} · {_cell(merged)}" if merged else added
        rows = [_row(path, columns, {**dict.fromkeys(columns, ""),
                                     "#": f"C{number + offset}", "Change": _cell(items[index].change), "Merged": when,
                                     "On the Mac build": NOT_YET, CHECK: _cell(items[index].how()), URGENCY: _cell(rank),
                                     KIND: "", PRODUCER: producer_cells[index],
                                     PRODUCTION: _cell(identities[index]),
                                     IMAGE: row_images[index], ADD_REQUEST: request_id,
                                     ITEM: _rehearsed_item(items[index]) if rehearsal is not None else ""})
                for offset, index in enumerate(selected)]
        _insert(lines, end, rows)
        pending_rows.extend(rows)
        for index, row in zip(selected, rows):
            number = row_id(row)
            work_items[number] = items[index]
            journal["bindings"].append({"row": number, "entry": index, "merged": _plain(when), "request": request_id,
                                        "image": _plain(row_images[index])})
        unregistered.update(change.unit_name for index in selected
                            if isinstance(change := changes[index], PublicationChange)
                            and isinstance(change.producer, UnknownProducer) and change.unit_name)
        return rows

    def report_settled() -> None:
        if live is not None:
            for index in settled_indices:
                change = changes[index]
                if isinstance(change, PublicationChange) and change in covered_rows:
                    row = covered_rows[change]
                    if _of_merge(row.get("Merged", ""), merged) and not _withdrawn(row):
                        live[row["#"]] = change.item
        if settled is not None:
            settled.extend(change for index in settled_indices if isinstance(change := changes[index], PublicationChange))

    def what(rows: list[str]) -> str:
        if not rows:
            return "no new rows"
        ids = [row_id(row) for row in rows]
        named = ids[0] if len(ids) == 1 else f"{ids[0]}–{ids[-1]}"
        if not merged:
            return f"add {named}"
        return f"{'row' if len(ids) == 1 else 'rows'} {named} from {merged}"

    def bind(text: str, rows: list[str], bindings: Mapping[str, Visible],
             saved: _PublicationJournal, intent: Path) -> _PublishedItemBindings:
        author = saved.get("requester", requester)
        if author == list_exchange.Nate.USER.value:
            author = list_exchange.Nate.USER
        result = _bind_written_items(path, text, rows, production, record, bindings, author)
        if live is not None:
            live.update(bindings)
        if readiness is not None and not result.links_saved:
            readiness.unbound.add(path)
        if readiness is None:
            for warning in result.warnings:
                _print_warning(warning)
            return result
        reported = saved["reported_warnings"]
        count = len(reported)
        for warning in result.warnings:
            if warning not in reported:
                _print_warning(warning)
                reported.append(warning)
        if len(reported) != count:
            try:
                write_bytes_atomic(intent, json.dumps(saved).encode(), mode=0o600)
            except OSError as error:
                _print_warning(f"change review: {path}: could not record the reported binding warnings. {error}")
        return result

    def publish(path: Path, text: str) -> None:
        nonlocal links_saved
        if publication is not None and journal["bindings"]:
            publication.path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(publication.path, json.dumps(journal).encode(), mode=0o600)
        try:
            _write_review_table(path, text)
        except AtomicDurabilityUnconfirmed as error:
            visible = [WrittenReviewRow(path, row) for row in [*filled, *pending_rows]]
            raise ReviewListDurabilityUnconfirmed(path, visible, error) from error
        if publication is not None and pending_rows:
            binding = bind(text, pending_rows, work_items, journal, publication.path)
            pending_rows[:] = binding.rows
            links_saved = binding.links_saved

    if item_changes.moved():
        with (nullcontext() if rehearsal else image_reference_lock(),
              nullcontext() if rehearsal else record_store.list_destination_lock()):
            if rehearsal is None:
                item_changes.drop_index()
            publication = publication_intent(path, production, merged, items, request_id,
                                              automatic_image=automatic_image, requested_item=requested_item)
            request_id = publication.request_id
            plan = _ItemPublication(publication, changes, merged, journal, rehearsal is not None)
            published = plan.finish(write(read(path).splitlines(keepends=True)))
        if live is not None:
            live.update(plan.live_rows(changes, settled_indices))
        report_settled()
        return [*filled, *published]
    if rehearsal is not None:
        copy = rehearsal.copy(path)
        lines = read(copy).splitlines(keepends=True)
        before = list(lines)
        rehearsed = write(lines)
        if lines != before:
            _sort(path, lines)
            write_text_atomic(copy, "".join(lines))
        report_settled()
        return [*filled, *rehearsed]
    links_saved = False
    try:
        if bind_items:
            path.parent.mkdir(parents=True, exist_ok=True)
        with _list_lock(path) if bind_items else nullcontext():
            if bind_items:
                with image_reference_lock():
                    publication = publication_intent(path, production, merged, items, request_id,
                                                      automatic_image=automatic_image, requested_item=requested_item)
                    intent, request_id = publication.path, publication.request_id
                    unfinished = _pending_publication(intent, path, items)
                    if unfinished.rows:
                        binding = bind(read(path), unfinished.rows, unfinished.items, unfinished.journal, intent)
                        resumed = binding.rows
                        subject = f"{_owner(path)} {what(resumed)}"
                        if readiness is None:
                            _commit([path], subject)
                        else:
                            readiness.add(path, subject, [])
                        if binding.links_saved:
                            _clear_publication_intent(intent, path, resumed)
                        return resumed if readiness is None else []
            _ = _edit(path, production, day, write, what, publish=publish,
                      defer_commit=readiness.add if readiness is not None else None)
            if publication is not None and links_saved:
                _clear_publication_intent(publication.path, path, pending_rows)
    except OSError as error:
        if request_id:
            raise ChangeReviewError(f"{error}\nRepeat the add with --request-id {request_id}.") from error
        raise
    for name in sorted(unregistered):
        print(f"change review: no staff row for unit {name}; Producer stays empty")
    report_settled()
    # A unit line that filled the entry its merge added before the push reports that row as written.
    return [*filled, *pending_rows]


@dataclass(frozen=True)
class _PublishedItemBindings:
    rows: list[str]
    links_saved: bool
    warnings: list[str]


def _bind_written_items(path: Path, text: str, rows: list[str], production: Path,
                        record: staff.StaffSnapshot, work_items: Mapping[str, Visible],
                        requester: staff.StaffId | list_exchange.Nate | RoutedChangeRequester) -> _PublishedItemBindings:
    """Save the Item cells after publication. Collect warnings by row."""
    numbers = {row_id(row) for row in rows}
    linked: dict[str, str] = {}
    errors: dict[str, str] = {}
    filled: set[str] = set()
    warnings: list[str] = []
    lines = text.splitlines(keepends=True)
    try:
        items_api = _list_items_api()
        with record_store.list_destination_lock(), items_api.rollback_published_changes():
            items = items_api.change_backfill_records().items
            destinations = _ChangeItems({path: text}, include_aliases=False,
                                        item_links=lambda: {identity: row.reviews for identity, row in items.items()})
            router = change_routing.StaffRouting(record, {}, sources=[])
            tables = (_table(path, lines, section) for section in (SECTION, REVIEWED)
                      if any(line.strip() == section for line in lines))
            cells_at = ((columns, index) for columns, first, end in tables for index in range(first, end))
            for columns, index in cells_at:
                cells = dict(zip(columns, _table_cells(lines[index], columns)))
                if (number := cells.get("#", "")) not in numbers:
                    continue
                key = f"{_owner(path)}/{number}"
                try:
                    binding = work_items[number]
                    saved = cells.get(ITEM, "")
                    if saved:
                        filled.add(number)
                    if saved and saved in items:
                        if destinations.links.get(key) == {saved}:
                            continue
                        explicit = _work_item(saved, f"{key} Item")
                    else:
                        explicit = binding.work_item
                    work_item = item_changes.selection(binding, explicit, items.keys(), key, warnings)
                    holders = destinations.direct_links.get(key, set())
                    if isinstance(work_item, WorkListItem) and holders - {work_item.identity}:
                        raise ChangeReviewError(f"{work_item.identity}: another List item already holds {key}")
                    if key in destinations.unverified_join_keys:
                        raise ChangeReviewError(f"Cannot verify the existing List link for {key}")
                    if isinstance(work_item, WorkListItem):
                        identity = work_item.identity
                        if identity not in holders:
                            with items_api.rollback_published_changes():
                                items_api.link_published_change(items[identity].destination, key)
                        cells[ITEM] = identity
                    elif len(choices := destinations.links.get(key, set())) == 1:
                        cells[ITEM], = choices
                    elif holders:
                        raise ChangeReviewError(f"Cannot verify the existing List link for {key}")
                    else:
                        row = {column: _plain(value) for column, value in cells.items()}
                        owner = item_changes.owner_for(router, row, path, production, record)
                        with items_api.rollback_published_changes():
                            cells[ITEM] = items_api.add_change_item(
                                _change_item_title(row), owner=owner, review_key=key, source="change review",
                                requester=owner if requester is RoutedChangeRequester.OWNER else requester)
                        item_changes.warn_reason(binding, key, cells[ITEM], warnings)
                    if cells[ITEM] != saved:
                        linked[number] = _row(path, columns, cells)
                        lines[index] = linked[number] + "\n"
                except (ChangeReviewError, OSError, ValueError, staff.StaffRefused) as error:
                    errors[number] = str(error)
            if linked:
                with _publish_review_files({path: "".join(lines).encode()}, path):
                    pass
    except (ChangeReviewError, OSError, ValueError) as error:
        for number in numbers:
            _ = errors.setdefault(number, str(error))
        linked.clear()
    for row in rows:
        number = row_id(row)
        if number in errors:
            detail = " ".join(errors[number].split())
            field = "Item link could not be confirmed." if number in filled else "Item stays empty."
            warnings.append(f"change review: {_owner(path)}/{number}: {field} {detail}")
    return _PublishedItemBindings([linked.get(row_id(row), row) for row in rows], not errors, warnings)


def image_path(identity: str, *, root: Path | None = None) -> str:
    """Return the public path of a change row's image, or an empty string."""
    if not identity:
        return ""
    return image_store.change_image(change_routing.review_root() if root is None else root, identity)


def _require_row_image(identity: str, row: str) -> None:
    """Refuse a visible row without an image."""
    if not identity:
        raise ChangeReviewError(f"{row}: a visible row requires an image; run change_review.py image --image <png> "
                                + "(or --output <text file>), then pass the id with --image")


def _row_image(identity: str, row: str, *, preview: bool = False) -> str:
    """Resolve a stored image before a row write."""
    if identity and image_path(identity):
        return identity
    copy_image = item_changes.preview_image if preview else image_store.copy_page_image
    if identity and (copied := copy_image(identity)):
        return copied
    _require_row_image("", f"{row} (image {identity} is unavailable)" if identity else row)
    return ""


def _covered(rows: list[dict[str, str]], change: PublicationChange, repo: Path) -> bool:
    """A matching row covers checkpoints that its merge already contains."""
    for row in rows:
        if row.get("Change") != change.item.change:
            continue
        merged = _HASH.search(row.get("Merged", ""))
        if merged is None:
            return True
        known = git_step("-C", str(repo), "rev-parse", "--verify", "--quiet", f"{merged[0]}^{{commit}}")
        if known.returncode:
            return True
        ancestor = git_step("-C", str(repo), "merge-base", "--is-ancestor", change.checkpoint, merged[0])
        if ancestor.returncode == 0:
            return True
    return False


def _brought_by_another_row(rows: list[dict[str, str]], change: PublicationChange, repo: Path, merged: str) -> bool:
    """A row of another merge covers a checkpoint that its merge brought to main, whatever its words.

    A merge brought the checkpoint when its first parent lacked it and the merge has it.
    """
    hashes = {found[0] for row in rows if (found := _HASH.search(row.get("Merged", ""))) is not None
              and not (merged and (found[0].startswith(merged) or merged.startswith(found[0])))}
    if not hashes:
        return False
    listed = git_step("-C", str(repo), "rev-list", "--parents", "--ancestry-path",
                      f"{change.checkpoint}..origin/main", "--")
    if listed.returncode:
        return False
    lines = [line.split() for line in listed.stdout.splitlines()]
    descendants = {line[0] for line in lines} | {change.checkpoint}
    lengths = {len(short) for short in hashes}
    brought = {line[0][:length] for line in lines if len(line) > 2 and line[1] not in descendants for length in lengths}
    return not hashes.isdisjoint(brought)


def _line_identity(change: PublicationChange) -> tuple[str, str, str, str]:
    item = change.item
    target = item.work_item.identity if isinstance(item.work_item, WorkListItem) else change.checkpoint
    return item.change, item.how(), item.image, target


def _from_table(path: Path, row: Mapping[str, str]) -> bool:
    """Tell if a change on a List item came from a review table, so it has no entry number."""
    index = item_changes.index()
    key = item_changes.row_key(path, row["#"])
    return "entry" not in index.items[index.holders[key]].item.record_details[key]


def _manual_cover(rows: Sequence[dict[str, str]], changes: Sequence[PublicationChange],
                  merged: str) -> dict[PublicationChange, dict[str, str]]:
    """A manual add can cover several changes on this list, even across merges."""
    def words(text: str) -> str:
        return text.strip().removesuffix(".").rstrip().casefold()

    pictures: dict[str, dict[str, str]] = {}
    titles: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        if not any(re.fullmatch(r"[0-9a-f]{32}", request) for request in row.get(ADD_REQUEST, "").split(", ")):
            continue
        same_merge = _of_merge(row.get("Merged", ""), merged)
        if _withdrawn(row) and not same_merge:
            continue
        if picture := row.get(IMAGE, ""):
            pictures[picture] = row
        if same_merge and (item := row.get(ITEM, "")):
            titles[item, words(row["Change"])] = row
    covered: dict[PublicationChange, dict[str, str]] = {}
    for change in changes:
        key = _named_work_item(change.item), words(change.item.change)
        if row := pictures.get(change.item.image) or titles.get(key):
            covered[change] = row
    return covered


def _merge_covered(rows: list[dict[str, str]], changes: Sequence[PublicationChange],
                   repo: Path, merged: str,
                   manual: Mapping[PublicationChange, dict[str, str]]) -> dict[PublicationChange, dict[str, str]]:
    """Use text matches first, then pair merge rows with changes from the same known producer.

    For each producer, pair ready changes in commit order before held changes that all wait on one step.
    """
    covered: dict[PublicationChange, dict[str, str]] = {}
    used: set[int] = set()
    # An entry that was taken back covers nothing, so the rerun of its merge adds the entry again.
    rows = [row for row in rows if not (_unlinked(row) and record_entry(row.get(CHECK, "")))]
    matched: dict[tuple[str, str, str, str], dict[str, str]] = {}
    ordered_changes = (sorted(changes, key=lambda change: not isinstance(change.item.work_item, WorkListItem))
                       if any(item_changes.native(row["#"]) for row in rows) else changes)
    for change in ordered_changes:
        if change.item.from_record:
            # The entry may already carry the unit's own words; it stays the one row of its item.
            # List 2649: no text match and no producer pairing covers an entry; only its own item row does.
            if entry := _entry_row(rows, change.item, merged, match_words=bool(change.pair_source)):
                covered[change] = entry
            continue
        line = _line_identity(change)
        if line in matched:
            covered[change] = matched[line]
            continue
        candidates = [(index, row) for index, row in enumerate(rows) if row.get("Change") == change.item.change]
        picture = change.item.image
        candidates.sort(key=lambda pair: (pair[0] in used, pair[1].get(IMAGE, "") != picture))
        for index, row in candidates:
            native = item_changes.native(row["#"])
            if native:
                target = change.item.work_item
                if (index in used or row[CHECK] != change.item.how()
                        or isinstance(target, WorkListItem) and row[ITEM] != target.identity):
                    continue
            if _covered([row], change, repo):
                if native:
                    matched[line] = row
                covered[change] = row
                used.add(index)
                break
    # Keep each text match reserved even when a manual row also covers the change.
    covered.update(manual)
    producers: dict[str, list[PublicationChange]] = {}
    for change in changes:
        if (change not in covered and not change.item.from_record
                and isinstance(change.producer, str) and change.producer):
            producers.setdefault(change.producer, []).append(change)
    remaining: dict[str, Iterator[PublicationChange]] = {}
    for producer, uncovered in producers.items():
        ready = [change for change in uncovered if isinstance(change.item.readiness, ReadyNow)]
        held = [change for change in uncovered if isinstance(change.item.readiness, AfterStep)]
        steps = {change.item.readiness.step for change in held if isinstance(change.item.readiness, AfterStep)}
        remaining[producer] = iter(ready + (held if len(steps) == 1 else []))
    for index, row in enumerate(rows):
        found = _HASH.search(row.get("Merged", ""))
        # A record entry pairs with the unit's line by item, through _enrich_entry, not by position.
        entry = record_entry(row.get(CHECK, ""))
        if (index not in used and not entry and not item_changes.native(row["#"]) and found is not None
                and (found[0].startswith(merged) or merged.startswith(found[0]))):
            candidates = remaining.get(row.get(PRODUCER, ""))
            if candidates is not None and (change := next(candidates, None)) is not None:
                covered[change] = row
    return covered


def _entry_row(rows: Iterable[dict[str, str]], item: Visible, merged: str, *,
               match_words: bool = False) -> dict[str, str] | None:
    """Find the row on this item. A pair text entry also needs the same words."""
    if not isinstance(item.work_item, WorkListItem):
        return None
    named = item.work_item.identity
    words = _plain(_cell(item.change)) if match_words else ""
    return next((row for row in rows if _of_merge(row.get("Merged", ""), merged)
                 and _plain(row.get(ITEM, "")) == named and not _unlinked(row)
                 and (not match_words or _plain(row.get("Change", "")) == words)), None)


def _withdrawn(row: Mapping[str, str]) -> bool:
    """Whether a row was withdrawn; a withdrawn entry no longer links its change on the item."""
    return _plain(row.get("Verdict", "")) == WITHDRAWN


def _answered(row: Mapping[str, str]) -> bool:
    """Whether a person withdrew the row. That is an answer for its item and merge, so no tool adds the entry again.

    An entry that remove_changes took back, or a withdrawn row with no reason in its log, is no answer.
    """
    if not _withdrawn(row):
        return False
    latest = next((event.words for event in reversed(review_events.decode(row.get("Review log", "")))
                   if event.words.startswith(WITHDRAWAL_PREFIX)), "")
    return latest not in ("", WITHDRAWAL_PREFIX + TAKE_BACK_REASON)


def _unlinked(row: Mapping[str, str]) -> bool:
    """Whether a row stands for no entry: it is withdrawn and no person answered it, so a rerun adds the entry again."""
    return _withdrawn(row) and not _answered(row)


def _of_merge(cell: str, merged: str) -> bool:
    """Whether a Merged cell names this merge; a short hash and a longer one of the same merge match."""
    found = _HASH.search(cell)
    return found is not None and (found[0].startswith(merged) or merged.startswith(found[0]))


def record_entry(check: str, *, hidden: bool = True) -> bool:
    """Whether a CHECK cell is the text of a record entry; the cell goes on with the You see words."""
    from scripts.production import delivery_store

    words = (*delivery_store.ENTRY_CHECKS, delivery_store.HIDDEN_CHECK) if hidden else delivery_store.ENTRY_CHECKS
    return _plain(check).startswith(words)


def _named_work_item(item: Visible) -> str:
    """Use the item cell first, then the trailer or checkpoint."""
    if isinstance(item.work_item, WorkListItem):
        return item.work_item.identity
    return next((fallback.identity for fallback in item.fallback_items if isinstance(fallback, WorkListItem)), "")


def _enrich_entry(path: Path, lines: list[str], item: Visible, merged: str, request: tuple[str, int] | None,
                  preview: bool) -> str | None:
    """List 2607: the unit's own line goes on the entry that the merge added before the push, never a second row.

    The entry is the row of this merge with the record's check words, on the line's item; with no item cell,
    on the first item that the line falls back to, else the one such row of this merge. move-item refuses an entry, because its item is not a separate change item,
    so the entry stays on its item. In To review the line's words and picture replace the entry's text.
    In Reviewed the row keeps its text and verdict. Return the filled To review row, an empty text for a
    Reviewed entry, or None when no entry takes the line.
    """
    if not merged:
        return None
    named = _named_work_item(item)
    if request is not None:
        matches = [row for row in item_changes.rows(path) if not _withdrawn(row) and _of_merge(row["Merged"], merged)
                   and record_entry(row[CHECK], hidden=False) and (not named or row[ITEM] == named)]
        if len(matches) != 1:
            return None
        row = matches[0]
        image = _entry_image(item.image, row[IMAGE], row["#"], preview=preview) if item.image else row[IMAGE]
        saved = item_changes.enrich(path, row, item, image, request, preview)
        return _join_cells(_cell(value) for value in saved.values())
    for section in (SECTION, REVIEWED):
        if not any(line.strip() == section for line in lines):
            continue
        columns, first, end = _table(path, lines, section)
        if ITEM not in columns or CHECK not in columns:
            continue
        found = [(index, cells) for index in range(first, end)
                 if _of_merge((cells := dict(zip(columns, _table_cells(lines[index], columns)))).get("Merged", ""), merged)
                 and record_entry(cells.get(CHECK, ""), hidden=False) and not _withdrawn(cells)
                 and (not named or _plain(cells.get(ITEM, "")) == named)]
        if len(found) != 1:
            continue
        index, cells = found[0]
        if section == SECTION:
            if item.image and IMAGE not in columns:
                _add_column(path, lines, SECTION, IMAGE)
                columns, _, _ = _table(path, lines, SECTION)
                cells = dict(zip(columns, _table_cells(lines[index], columns)))
            # The writer's hash form wins: review code that moved with the promotion writes the cell it now writes.
            cells.update({"Change": _cell(item.change), CHECK: _cell(item.how()),
                          "Merged": _HASH.sub(lambda _: merged, cells.get("Merged", ""), count=1)})
            if item.image:
                cells[IMAGE] = _entry_image(item.image, _plain(cells.get(IMAGE, "")), cells.get("#", ""))
            filled = _row(path, columns, cells)
            lines[index] = filled + ("\n" if lines[index].endswith("\n") else "")
            return filled
        return ""
    return None


def _entry_image(line_image: str, entry_image: str, row: str, *, preview: bool = False) -> str:
    """The picture of a filled entry: the line's image, else the picture that a merge tool put on the entry.

    A commit trailer cannot change, so a replaced picture on the entry stands for a line image that is gone.
    Each later scan then finds the merge done and does not read the gone image again (List 2467).
    """
    try:
        return _row_image(line_image, row, preview=preview)
    except ChangeReviewError:
        if entry_image:
            return _row_image(entry_image, row, preview=preview)
        # An entry is text only, so a picture that nate approved and the store let go leaves the cell empty.
        if image_store.approved_at(line_image) is not None:
            return ""
        raise


def _held(rows: Iterable[dict[str, str]], changes: list[Visible], merged: str) -> str:
    """The To review row that already holds one of `changes` from the merge `merged`, or empty. A short
    hash and a longer one of the same merge match: on 2026-10-22 rows written with 8-character hashes
    repeated rows written with 7 (C94-C99 of C74-C79)."""
    wanted = {item.change for item in changes}
    for row in rows:
        found = _HASH.search(row.get("Merged", ""))
        if (found is not None and row.get("Change") in wanted
                and (found[0].startswith(merged) or merged.startswith(found[0]))):
            return row["#"]
    return ""


def pending(path: Path) -> list[dict[str, str]]:
    """Each row still to review, as its cells by column name. Reads only."""
    if item_changes.moved():
        return [row for row in item_changes.rows(path) if not row.get("Verdict")]
    return _review_table(path, read(path).splitlines(keepends=True), SECTION)


def scope_list(doc: Path, *, record: staff.StaffSnapshot | None = None,
               sources: list[Path] | None = None, prepared: PreparedChangeLists | None = None) -> Path:
    """The list that takes the production's rows: the one its Change review line names, else its root's."""

    if prepared is not None:
        record = prepared.routing.record
    lines = prepared.routing.document_lines.get(doc, []) if prepared is not None else None
    if doc.is_file() and (value := _line_value(doc, sources=sources, lines=lines)):
        return Path(value).expanduser()
    record = staff.snapshot() if record is None else record
    name = unit_lookup.doc_owner(doc, record).name
    if not doc.is_file():
        return list_file(name, sources=sources)
    root = showrunner_tree.root_of(name, record=record)
    if prepared is not None:
        for owner in (name, root):
            if owner in prepared.routing.list_paths:
                return prepared.routing.list_paths[owner]
        raise ChangeReviewError(f"{doc} has no `{LIST_HEADER}` line")
    try:
        return (production_list(name, record=record) if sources is None
                else production_list(name, record=record, sources=sources))
    except ChangeReviewError:
        if name == root:
            raise
        return (production_list(root, record=record) if sources is None
                else production_list(root, record=record, sources=sources))


@dataclass(frozen=True)
class ProductionReviewList:
    path: Path
    default_production: str


@dataclass(frozen=True)
class ScopedReviewEntry:
    review_list: ProductionReviewList
    entry: urgency.Entry[dict[str, str]]
    owner: change_routing.ChangeOwner


@dataclass(frozen=True)
class PreparedChangeLists:
    """Share the page's list reads and staff routing with the change queues."""

    snapshots: dict[Path, ReviewListSnapshot]
    routing: change_routing.StaffRouting

    @cached_property
    def routed(self) -> list[tuple[ProductionReviewList, change_routing.ChangeOwner, dict[str, str]]]:
        names = {path.name for path in change_routing.review_root().glob(".review-link-delivery-*")}
        lists = {path: ProductionReviewList(path, _owner(path)) for path in self.snapshots}
        return _route_review_snapshots(lists, self.snapshots, self.routing, names)


def scope_lists(path: Path, doc: Path, below: bool = False, *,
                record: staff.StaffSnapshot | None = None,
                sources: list[Path] | None = None) -> tuple[ProductionReviewList, ...]:
    """The current list and each scoped production's own earlier list, once per path."""
    record = staff.snapshot() if record is None else record
    owner = _owner(path) if path.name.startswith(PREFIX) else showrunner_of(doc, record=record)
    lists = {path.absolute(): ProductionReviewList(path, owner)}
    for production in scope_docs(doc, below, record=record):
        name = unit_lookup.doc_owner(production, record).name
        earlier = list_file(name, sources=sources)
        if earlier.absolute() in lists or earlier.exists():
            lists[earlier.absolute()] = ProductionReviewList(earlier, name)
    return tuple(lists.values())


def routed_review_entries(path: Path, doc: Path, below: bool = False,
                          record: staff.StaffSnapshot | None = None, *,
                          sources: list[Path] | None = None) -> list[tuple[ProductionReviewList, change_routing.ChangeOwner, dict[str, str]]]:
    """Read and route lists. A source collector requires complete reads."""
    return _routed_review_entries(path, doc, below, record if record is not None else staff.snapshot(), sources=sources)


@item_changes.session
def _routed_review_entries(path: Path, doc: Path, below: bool, record: staff.StaffSnapshot, *,
                           sources: list[Path] | None = None) -> list[tuple[ProductionReviewList, change_routing.ChangeOwner, dict[str, str]]]:
    """Route all rows with one consistent staff snapshot."""
    if sources is not None:
        sources.append(doc)
    listed = {item.path.absolute(): item for item in scope_lists(path, doc, below, record=record, sources=sources)}
    folder = lists_directory() if sources is None else lists_directory(sources=sources)
    for source in (*issues.source_paths(folder, PREFIX + "*.md", sources=sources), *item_changes.paths(folder)):
        _ = listed.setdefault(source.absolute(), ProductionReviewList(source, _owner(source)))
    documents = {row.name: row.doc.path for row in record.find(kind="showrunner")
                 if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc))}
    snapshots = _review_snapshots(listed, sources=sources, include_reviewed=False)
    documents = change_routing.production_documents(documents,
        ((listed[source].default_production, snapshot.text) for source, snapshot in snapshots.items()))
    routing = change_routing.StaffRouting(record, documents, sources=sources)
    names = {path.name for path in issues.source_paths(
        change_routing.review_root(sources=sources), ".review-link-delivery-*", sources=sources)}
    return _route_review_snapshots(listed, snapshots, routing, names, sources=sources)


def _route_review_snapshots(listed: dict[Path, ProductionReviewList], snapshots: dict[Path, ReviewListSnapshot],
                            routing: change_routing.StaffRouting, names: set[str], *,
                            sources: list[Path] | None = None) -> list[tuple[ProductionReviewList, change_routing.ChangeOwner, dict[str, str]]]:
    """Route waiting rows from one set of list reads."""
    routed: list[tuple[ProductionReviewList, change_routing.ChangeOwner, dict[str, str]]] = []
    for source, snapshot in snapshots.items():
        rows = change_routing.waiting_rows(source, snapshot.pending, names, sources=sources)
        try:
            entries = row_entries(rows, sources=sources)
        except ChangeReviewError as error:
            if sources is not None:
                raise ValueError(str(error)) from error
            print(f"change review: {source}: {error}", file=sys.stderr)
            continue
        routed.extend((listed[source], routing.owner(entry.item, source), entry.item) for entry in entries)
    return routed


def review_scope(doc: Path, below: bool, record: staff.StaffSnapshot) -> set[str]:
    """Name the staff tabs counted for this production."""
    documents = set(scope_docs(doc, below, record=record))
    scope = {member.name for member in record.rows
             if member.kind == "showrunner" and isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc))
             and member.doc.path in documents}
    return scope


def scoped_review_entries(path: Path, doc: Path, below: bool = False, *,
                          prepared: PreparedChangeLists | None = None) -> list[ScopedReviewEntry]:
    """Use the same staff tab as the change page."""
    record = staff.snapshot() if prepared is None else prepared.routing.record
    scope = review_scope(doc, below, record)
    grouped: dict[Path, tuple[ProductionReviewList, list[dict[str, str]]]] = {}
    owners: dict[tuple[Path, str], change_routing.ChangeOwner] = {}
    if prepared is None:
        routed = _routed_review_entries(path, doc, below, record)
    else:
        lists = dict.fromkeys(item.path.absolute() for item in scope_lists(path, doc, below, record=record))
        lists.update(dict.fromkeys(source.absolute() for source in prepared.snapshots))
        by_list: dict[Path, list[tuple[ProductionReviewList, change_routing.ChangeOwner, dict[str, str]]]] = {}
        for item in prepared.routed:
            by_list.setdefault(item[0].path.absolute(), []).append(item)
        routed = [item for source in lists for item in by_list.get(source, [])]
    for review_list, owner, row in routed:
        if owner.tab in scope:
            if review_list.path not in grouped:
                grouped[review_list.path] = (review_list, [])
            grouped[review_list.path][1].append(row)
            owners[review_list.path, row["#"]] = owner
    found: list[ScopedReviewEntry] = []
    for review_list, rows in grouped.values():
        try:
            found.extend(ScopedReviewEntry(review_list, entry, owners[review_list.path, entry.key])
                         for entry in row_entries(rows))
        except ChangeReviewError as error:
            print(f"change review: {review_list.path}: {error}", file=sys.stderr)
    return found


def scope_rows(path: Path, doc: Path, below: bool = False) -> list[dict[str, str]]:
    """The production's open rows from its current list and its own earlier list.

    With `below`, include each lower production's rows and earlier list too.
    """
    return [row.entry.item for row in scoped_review_entries(path, doc, below)]


def scope_entries(path: Path, doc: Path, below: bool = False, *,
                  prepared: PreparedChangeLists | None = None) -> list[urgency.Entry[dict[str, str]]]:
    """Show the responsible showrunner while retaining list-based queue keys and prerequisites."""
    entries: list[urgency.Entry[dict[str, str]]] = []
    for scoped in scoped_review_entries(path, doc, below, prepared=prepared):
        entry = scoped.entry
        prefix = (f"{_owner(scoped.review_list.path)}/"
                  if scoped.review_list.path.absolute() != path.absolute() else "")
        key = entry.key if item_changes.native(entry.key) else prefix + entry.key
        after = prerequisite_key(entry.after, scoped.review_list.path, path)
        entries.append(replace(entry, key=key,
                               item=entry.item | {"#": display_id(entry.item, scoped.owner.tab)}, after=after))
    return entries


class WholeReviewList(Enum):
    """An explicit list shown without a production filter."""

    ALL_ROWS = "all rows"


@dataclass(frozen=True)
class ChangeQueue:
    """The change rows a person can review and the name that keeps their pin and moved rows."""

    name: str
    entries: list[urgency.Entry[dict[str, str]]]


@item_changes.session
def change_queue(path: Path, scope: Path | WholeReviewList, below: bool = False, *,
                 prepared: PreparedChangeLists | None = None) -> ChangeQueue:
    """The same change rows and pin for /next and change_review show."""
    if isinstance(scope, WholeReviewList):
        routing = review_routing((path,))
        entries = row_entries(change_routing.waiting_rows(path, pending(path)))
        return ChangeQueue(queue(path), [replace(entry, item=entry.item | {
            "#": display_id(entry.item, routing.owner(entry.item, path).tab)},
            after=prerequisite_key(entry.after, path, path)) for entry in entries])

    record = staff.snapshot() if prepared is None else prepared.routing.record
    name = unit_lookup.doc_owner(scope, record).name
    name = queue(path) if name == showrunner_tree.root_of(name, record=record) else f"{queue(path)}-{name}"
    return ChangeQueue(urgency.scope_queue(name, below), scope_entries(path, scope, below, prepared=prepared))


def row_production(production: Path, record: staff.StaffSnapshot) -> str:
    """Read the fixed showrunner id for a production-owned change."""
    return str(unit_lookup.doc_owner(credited(production.expanduser(), record), record).id)


def credited(production: Path, record: staff.StaffSnapshot) -> Path:
    """Credit a style production to its staff parent. Other productions keep their own credit."""
    row = record.by_doc(remote.local_machine(), production)
    while row is not None and isinstance(row.parent, staff.ReportsTo):
        try:
            if production_field(production.read_text(encoding="utf-8").splitlines(), "Kind") != "style":
                return production
        except (OSError, UnicodeError, Refusal):
            return production
        row = record.by_id(row.parent.id)
        if row is None or not isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
            return production
        production = row.doc.path
    return production


@dataclass(frozen=True)
class MissingUnitWorktree:
    """The unit's branch worktree is unavailable."""


@dataclass(frozen=True)
class UnknownProducer:
    """The change has no known staff producer."""


UNKNOWN_PRODUCER = UnknownProducer()


@dataclass(frozen=True)
class UnitSource:
    """The production document and branch worktree of a unit."""

    production: Path
    worktree: Path | MissingUnitWorktree
    name: str
    producer: staff.StaffId | UnknownProducer = UnknownProducer()


def unit_branches(docs: Iterable[Path]) -> dict[str, UnitSource]:
    """Resolve exact branch names before plan, unit and folder aliases."""
    return _unit_branches(docs, _branch_snapshot())


def _branch_snapshot() -> staff.StaffSnapshot:
    """Return the staff snapshot used to resolve branches."""
    try:
        record = staff.snapshot()
    except staff.StaffUnreadable as error:
        print(f"change review: {error}", file=sys.stderr)
        record = staff.StaffSnapshot(())
    return record


def _unit_branches(docs: Iterable[Path], record: staff.StaffSnapshot) -> dict[str, UnitSource]:
    """Resolve branch names and aliases from the unit staff rows of each document."""
    return _branches_from_units(_document_units(docs, record), record)


def _document_units(docs: Iterable[Path], record: staff.StaffSnapshot) -> list[tuple[Path, staff.StaffRow]]:
    """Collect each document's units and report unreadable staff records."""
    pairs: list[tuple[Path, staff.StaffRow]] = []
    for doc in docs:
        try:
            rows = unit_lookup.doc_units(doc, record)
        except staff.StaffUnreadable as error:
            print(f"change review: {error}", file=sys.stderr)
            continue
        pairs.extend((doc, row) for row in rows)
    return pairs


def _branches_from_units(pairs: Iterable[tuple[Path, staff.StaffRow]],
                         record: staff.StaffSnapshot) -> dict[str, UnitSource]:
    """Resolve exact branches before aliases, in the supplied unit order."""
    found: dict[str, UnitSource] = {}
    aliases: list[tuple[UnitSource, tuple[str, ...]]] = []
    resolver = session_staff.RowResolver(record)
    machine = remote.local_machine()
    for doc, row in pairs:
        tree = row.worktree
        worktree = (tree.path if isinstance(tree, staff.PresentWorktree) and tree.machine == machine
                    else MissingUnitWorktree())
        source = UnitSource(doc, worktree, row.name, row.id)
        branch = resolver.unit_branch(row)
        if isinstance(branch, session_staff.Branch):
            _ = found.setdefault(branch.name, source)
        try:
            config = resolver.unit_config(row)
        except unit_config.ConfigRefused as error:
            print(f"change review: {source.name}: {error}", file=sys.stderr)
            config = unit_config.ConfigMissing(str(error))
        plan = (config.plan.path.stem if isinstance(config, unit_config.UnitConfig)
                and isinstance(config.plan, unit_config.PlanFile) else "")
        aliases.append((source, (plan, plan.removesuffix("-plan"), source.name,
                                 worktree.name if isinstance(worktree, Path) else "")))
    for source, names in aliases:
        for name in names:
            if name:
                _ = found.setdefault(name, source)
    return found


def _owner_of(commit: Commit, branches: dict[str, UnitSource]) -> Path | None:
    """The production of the unit whose branch the checkpoint names, or None for another commit."""
    found = _CHECKPOINT.match(commit.subject)
    unit = branches.get(found["branch"]) if found else None
    return unit.production if unit is not None else None


@dataclass(frozen=True)
class UnresolvedSource:
    """The unit commit has no matching unit source."""


@dataclass(frozen=True)
class PublicationChange:
    """A change from a unit commit, with its unit and fixed producer identity."""

    item: Visible
    source: UnitSource | UnresolvedSource
    producer: staff.StaffId | UnknownProducer
    checkpoint: str
    unit_name: str
    # List 2467 rule 1: the source commit of a pair text entry. Only a row with its own words covers it.
    pair_source: str = ""
    # The line only fills the entry of its item that has no check steps; it never adds a row.
    entry_fill: bool = False
    entry: int = 0


def producer_at(directory: Path, record: staff.StaffSnapshot) -> staff.StaffId | UnknownProducer:
    """Read the fixed id of the unit that owns the requested directory."""
    machine = remote.local_machine()
    member = record.unit_by_worktree(machine, directory) or record.by_worktree(machine, directory)
    return member.id if member is not None and member.kind == "unit" else UnknownProducer()


def unit_producer(unit: str) -> staff.StaffId | UnknownProducer:
    """Read the producer of one unit across the staff record."""
    try:
        return unit_lookup.unit_row(unit, staff.snapshot()).id
    except staff.StaffUnreadable:
        return UNKNOWN_PRODUCER


def _publication_docs(production: Path, record: staff.StaffSnapshot) -> list[Path]:
    """Resolve child production documents with the held staff snapshot."""
    return scope_docs(production, below=True, record=record)


def load_events(event_types: Collection[str], *, record: staff.StaffSnapshot) -> tuple[list[dict[str, object]], int]:
    """Read the recorder events; the recorder module loads only when a publication scan runs."""
    from scripts.direct import progress_history

    return progress_history.load_events(event_types, record=record)


@dataclass(frozen=True)
class RecordedCheckpoint:
    producer: staff.StaffId | UnknownProducer
    unit: str
    work_item: WorkListItem | NoWorkListItem


def _recorded_checkpoints(record: staff.StaffSnapshot) -> dict[str, RecordedCheckpoint]:
    """Read each checkpoint's owner and phase."""
    from scripts.worktree.worktree_records import resolve_saved_path

    recorded: dict[str, RecordedCheckpoint] = {}
    events, _ = load_events({"checkpoint"}, record=record)
    for event in events:
        checkpoint = event.get("checkpoint_commit")
        if not isinstance(checkpoint, str):
            continue
        owner = event.get("owner_staff_id")
        if isinstance(owner, str) and owner:
            producer: staff.StaffId | UnknownProducer = staff.StaffId(owner)
        else:
            owner_row = unit_runs.run_owner(event, record)
            unit = (owner_row if isinstance(owner_row, staff.StaffRow) and owner_row.kind == "unit"
                    else record.unit_by_worktree(remote.local_machine(),
                                                 resolve_saved_path(Path(str(event.get("working_dir", ""))))))
            producer = unit.id if unit is not None else UNKNOWN_PRODUCER
        phase_id = str(event.get("phase_id", ""))
        phase = re.match(r"l([1-9][0-9]*)", phase_id, re.IGNORECASE)
        work_item = (WorkListItem(f"L{phase[1]}") if phase
                     else NoWorkListItem.UNNAMED)
        recorded[checkpoint] = RecordedCheckpoint(producer, str(event.get("unit", "")), work_item)
    return recorded


def checkpoint_producers(record: staff.StaffSnapshot) -> dict[str, tuple[staff.StaffId | UnknownProducer, str]]:
    """Read each checkpoint's recorded owner once for a publication scan."""
    return {sha: (checkpoint.producer, checkpoint.unit) for sha, checkpoint in _recorded_checkpoints(record).items()}


def _unnamed_checkpoint_items(repo: Path, merge: str, phases: Iterable[list[str]]) -> dict[str, WorkListItem]:
    """Read item references for checkpoints with no item number."""
    phases = tuple(phases)
    if not phases:
        return {}
    commits = tuple(dict.fromkeys((merge, *(sha for phase in phases for sha in phase))))

    def read(refs: Sequence[str]) -> list[str]:
        return _git(repo, "log", "--no-walk", "-z", "--format=%H%n%s%n%B", *refs, "--").split("\0")

    try:
        records = read(commits)
    except (ChangeReviewError, UnicodeError):
        records: list[str] = []
        for sha in commits:
            try:
                records.extend(read((sha,)))
            except (ChangeReviewError, UnicodeError):
                continue

    messages: dict[str, str] = {}
    subject_items: dict[str, set[WorkListItem]] = {}
    for record in filter(None, records):
        sha, _, remainder = record.partition("\n")
        subject, separator, message = remainder.partition("\n")
        if separator:
            messages[sha] = message
            subject_items[sha] = {WorkListItem(item) for item in named_list_items(subject)}

    items: dict[str, WorkListItem] = {}
    for phase in phases:
        named = explicit_work_items(messages.get(sha, "") for sha in phase)
        if not named:
            named = {item for sha in (*phase, merge) if sha in subject_items for item in subject_items[sha]}
        if len(named) == 1:
            items.update(dict.fromkeys(phase, next(iter(named))))
    return items


def _checkpoint_work_items(repo: Path, merge: str, ancestry: Mapping[str, tuple[str, ...]],
                           checkpoints: Mapping[str, RecordedCheckpoint]) -> dict[str, CheckpointWorkItem]:
    """Find the nearest checkpoint unless unrelated checkpoints share the commit."""
    claims = {sha: [sha] for sha in reversed(tuple(ancestry)) if sha in checkpoints}
    merge_line: list[str] = []
    if merge in checkpoints:
        claims[merge] = [merge]
        if ancestry:
            merge_line = _git(repo, "show", "-s", "--format=%P", merge, "--").split()[1:2]
    pending = deque((sha, sha) for sha in claims)
    while pending:
        child, checkpoint = pending.popleft()
        for parent in (merge_line if child == merge else ancestry[child][:1]):
            if parent in ancestry and parent not in checkpoints:
                claims.setdefault(parent, []).append(checkpoint)
                pending.append((parent, checkpoint))

    @cache
    def unrelated(first: str, second: str) -> bool:
        return _git(repo, "merge-base", first, second).strip() not in (first, second)

    @cache
    def resolve(origins: tuple[str, ...]) -> CheckpointWorkItem:
        for first, second in combinations(origins, 2):
            if merge in (first, second):
                continue
            left, right = sorted((first, second))
            if unrelated(left, right):
                return ConflictingCheckpoints(first, second)
        return checkpoints[origins[0]].work_item

    items = {sha: resolve(tuple(origins)) for sha, origins in claims.items()}
    unnamed_phases: dict[str, list[str]] = {}
    for sha, item in items.items():
        if isinstance(item, NoWorkListItem):
            unnamed_phases.setdefault(claims[sha][0], []).append(sha)
    items.update(_unnamed_checkpoint_items(repo, merge, unnamed_phases.values()))
    return items


_NO_CHECKPOINT_ITEMS: Mapping[str, CheckpointWorkItem] = MappingProxyType({})


def publication_changes(commits: list[Commit], production: Path, *,
                        record: staff.StaffSnapshot | None = None,
                        known_producer: staff.StaffId | UnknownProducer = UNKNOWN_PRODUCER,
                        recorded_producers: Mapping[str, tuple[staff.StaffId | UnknownProducer, str]] | None = None,
                        checkpoint_items: Mapping[str, CheckpointWorkItem] = _NO_CHECKPOINT_ITEMS,
                        ) -> list[PublicationChange]:
    """Use checkpoint owners first, then the producer recorded for this merge."""
    record = staff.snapshot() if record is None else record
    recorded = checkpoint_producers(record) if recorded_producers is None else recorded_producers
    machine = remote.local_machine()
    sources: dict[staff.StaffId, UnitSource] = {}
    for member in record.find(kind="unit"):
        tree = member.worktree
        owner = record.parent_of(member)
        doc = (owner.doc.path if owner is not None and isinstance(owner.doc, (staff.LiveDoc, staff.WrappedDoc))
               and owner.doc.machine == machine else production)
        sources[member.id] = UnitSource(doc, tree.path if isinstance(tree, staff.PresentWorktree) and tree.machine == machine
                                       else MissingUnitWorktree(),
                                       member.name, member.id)
    changes: list[PublicationChange] = []
    for commit, number, item in _checkpoint_entries(commits):
        identity, name = recorded.get(commit.sha, (known_producer, ""))
        if isinstance(identity, UnknownProducer):
            identity = known_producer
        source = sources.get(identity) if isinstance(identity, str) else None
        name = source.name if source is not None else name
        item = _with_work_defaults(item, commit.message, checkpoint_items.get(commit.sha, NoWorkListItem.UNNAMED))
        changes.append(PublicationChange(item, source if source is not None else UnresolvedSource(), identity, commit.sha, name,
                                         entry=number if item_changes.moved() else 0))
    return changes


def merge_commits(repo: Path, merge: str, *, excluded_refs: Sequence[str] = (),
                  include_merges: bool = False, parents: Sequence[str] | None = None) -> list[Commit]:
    """Read the commits a merge brought in. Skip merge records by default. A caller that read the parents passes them."""
    if parents is None:
        parents = _git(repo, "rev-list", "--parents", "-n", "1", merge, "--").split()[1:]
    if len(parents) < 2:
        return []
    incoming = parents[1:] if include_merges else parents[1:2]
    records = _git(repo, "log", "--topo-order", "--format=%x1e%H %ct %P%x1f%B", *incoming, f"^{parents[0]}",
                   *(f"^{ref}" for ref in excluded_refs), "--")
    commits: list[Commit] = []
    ancestry: dict[str, tuple[str, ...]] = {}
    for record in records.split("\x1e")[1:]:
        header, message = record.split("\x1f", 1)
        sha, stamp, *parents = header.split()
        ancestry[sha] = tuple(parents)
        if include_merges or len(parents) < 2:
            commits.append(Commit(sha, message.split("\n", 1)[0], message, (), int(stamp), ancestry))
    return commits


def _carrying_merge(repo: Path, commit: str, production: Path) -> str:
    """Find where the merge branch first received the commit from a second parent."""
    try:
        branch = session_staff.production_merge_git(production, production.read_text(encoding="utf-8").splitlines()).branch
    except (OSError, UnicodeError, Refusal):
        branch = "main"
    ref = f"refs/remotes/origin/{branch}"
    if branch != "main" and git_step("-C", str(repo), "merge-base", "--is-ancestor", commit, ref).returncode:
        ref = "refs/remotes/origin/main"
    history = _git(repo, "rev-list", "--topo-order", "--ancestry-path", "--parents", f"{commit}..{ref}", "--")
    ancestry = {sha: parents for sha, *parents in map(str.split, history.splitlines())}
    current = next(iter(ancestry), commit)
    while parents := ancestry.get(current):
        first, *incoming = parents
        if first == commit:
            break
        if first not in ancestry:
            if incoming and (incoming[0] == commit or incoming[0] in ancestry):
                return current
            break
        current = first
    return commit


def _with_merged_work_item(repo: Path, merged: str, production: Path, item: Visible,
                           record: staff.StaffSnapshot) -> Visible:
    """Use the fields and checkpoint of the commit that carries the row."""
    sha, message = _git(repo, "show", "-s", "--format=%H%x1f%B", merged, "--").split("\x1f", 1)
    carrying = _carrying_merge(repo, sha, production)
    commits = merge_commits(repo, carrying)
    ancestry: Mapping[str, tuple[str, ...]] = commits[0].ancestry if commits else {}
    checkpoint_items = _checkpoint_work_items(repo, carrying, ancestry, _recorded_checkpoints(record))
    if item.change not in checkpoint_changes(message):
        supplied = commits if carrying == sha else merge_commits(repo, sha)
        match = next((commit for commit, _, entry in _checkpoint_entries(supplied) if entry.change == item.change), None)
        if match is not None:
            sha, message = match.sha, match.message
    if isinstance(item.work_item, NoWorkListItem):
        named = {entry.work_item for entry in entries(message) if isinstance(entry, Visible)
                 and entry.change == item.change and isinstance(entry.work_item, WorkListItem)}
        if len(named) > 1:
            raise ChangeReviewError("Matching Change-Review lines name different items. Pass --item.")
        if named:
            item = replace(item, work_item=next(iter(named)))
    return _with_work_defaults(item, message, checkpoint_items.get(sha, NoWorkListItem.UNNAMED))


def _found_repo(repos: Iterable[Path], sha: str) -> Path | None:
    """The first repository that holds the commit."""
    return next((repo for repo in repos
                 if git_step("-C", str(repo), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}").returncode == 0), None)


@dataclass(frozen=True)
class EnrolledReviewCheckouts:
    main: Path
    repositories: tuple[Path, ...]


def enrolled_review_checkouts(doc: Path, lines: list[str], *, record: staff.StaffSnapshot | None = None
                              ) -> EnrolledReviewCheckouts | LegacyProduction:
    """Read the checkouts available for an enrolled production review."""
    if not staff.declares_merge_checkout(lines):
        return LegacyProduction()
    record = staff.snapshot() if record is None else record
    machine = remote.local_machine()
    if any(isinstance(row.doc, staff.WrappedDoc) and row.doc.machine == machine and row.doc.path == doc.absolute()
           for row in record.find(kind="showrunner")):
        main = session_staff.showrunner_folder(doc)
        return EnrolledReviewCheckouts(main, (main,))
    paths = resolve_production_paths(doc)
    if isinstance(paths, EnrolledPaths):
        return EnrolledReviewCheckouts(paths.main, (paths.main, paths.integration))
    raise ProductionPathsError(f"{doc}: enrollment changed during review")


class Tree:
    """The productions one list belongs to: the units they list, their repositories and merge branches."""

    def __init__(self, docs: Iterable[Path]) -> None:
        self.docs: list[Path] = list(dict.fromkeys(docs))
        self.record: staff.StaffSnapshot = _branch_snapshot()
        self.branches: dict[str, UnitSource] = _unit_branches(self.docs, self.record)
        self.repos: list[Path] = []
        self.targets: dict[tuple[Path, str], Path] = {}
        self._chains: dict[tuple[Path, str], set[str]] = {}
        for doc in self.docs:
            try:
                lines = doc.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            try:
                paths = enrolled_review_checkouts(doc, lines, record=self.record)
            except Refusal as error:
                raise ChangeReviewError(str(error)) from error
            if isinstance(paths, EnrolledReviewCheckouts):
                repositories = paths.repositories
            else:
                try:
                    location = session_staff.showrunner_git(doc)
                except Refusal:
                    continue
                repositories = tuple(dict.fromkeys((location.repository, location.folder)))
            try:
                branch = session_staff.production_merge_git(doc, lines).branch
            except Refusal:
                continue
            for repo in repositories:
                if repo not in self.repos:
                    self.repos.append(repo)
                _ = self.targets.setdefault((repo, branch), doc)

    def landed_on(self, repo: Path, sha: str) -> Path | None:
        """The production whose merge branch has the commit on its first-parent line: where it merged.

        A child merges its parent's branch in and the parent merges the child's, so plain ancestry
        names both; the first-parent line names only the branch the merge was made on.
        """
        full = _git(repo, "rev-parse", f"{sha}^{{commit}}").strip()
        for (where, branch), doc in self.targets.items():
            if where != repo:
                continue
            if (where, branch) not in self._chains:
                try:
                    self._chains[(where, branch)] = set(_git(repo, "rev-list", "--first-parent", branch, "--").split())
                except ChangeReviewError:
                    self._chains[(where, branch)] = set()
            if full in self._chains[(where, branch)]:
                return doc
        return None


def matching_checkpoint_names(commits: list[Commit], change: str) -> tuple[str, ...]:
    """Match the change text before resolving a checkpoint name."""
    return tuple(dict.fromkeys(match["branch"] for commit in commits
                 if change in checkpoint_changes(commit.message)
                 and (match := _CHECKPOINT.match(commit.subject)) is not None))


def trace(row: dict[str, str], tree: Tree) -> Path | str:
    """The production of an older row, from its merge. In order: the checkpoint that names the row's
    change; else the one production of every checkpoint the merge brought in; else the production
    whose merge branch the merge landed on. A string says why it cannot be traced."""
    found = next((match.group(0) for column in HASH_COLUMNS
                  if (match := _HASH.search(row.get(column, ""))) is not None), None)
    if found is None:
        return "no merge hash"
    repo = _found_repo(tree.repos, found)
    if repo is None:
        return f"{found} is in no repository of this list's productions"
    commits = merge_commits(repo, found)
    change = row.get("Change", "")
    named = {source.production for name in matching_checkpoint_names(commits, change)
             if (source := tree.branches.get(name)) is not None}
    if len(named) == 1:
        return named.pop()
    every = {owner for commit in commits if (owner := _owner_of(commit, tree.branches)) is not None}
    if len(every) == 1:
        return every.pop()
    if (target := tree.landed_on(repo, found)) is not None:
        return target
    if every:
        return f"{found} brings in checkpoints of {len(every)} productions"
    return f"{found} brings in no checkpoint of a listed unit and lands on no listed merge branch"


def list_tree(path: Path, docs: Iterable[Path]) -> Tree:
    """The productions whose root keeps the list `path`, with every production below each root."""

    owned: list[Path] = []
    record = staff.snapshot()
    for doc in docs:
        name = unit_lookup.doc_owner(doc, record).name
        try:
            if showrunner_tree.root_of(name, record=record) != name or list_path(doc, record=record) != path:
                continue
        except OSError:
            continue
        owned.extend(owner_docs(doc, record=record))
    return Tree(owned)


def _fill_column(path: Path, lines: list[str], section: str, column: str,
                 values: dict[str, str]) -> set[str]:
    """Add a column and fill only its empty cells."""
    _add_column(path, lines, section, column)
    columns, first, end = _table(path, lines, section)
    at = columns.index(column)
    changed: set[str] = set()
    for index in range(first, end):
        cells = _table_cells(lines[index], columns)
        if cells[0] in values and at < len(cells) and not cells[at]:
            cells[at] = _cell(values[cells[0]])
            lines[index] = _join_cells(cells) + "\n"
            changed.add(cells[0])
    return changed


def backfill(path: Path, tree: Tree, write: bool) -> tuple[dict[str, str], dict[str, str]]:
    """Fill each empty Production cell under To review from the row's merge; return the cells filled, by
    row id, and the rows that cannot be traced, with why. Without `write` the list is only read.

    `tree` holds the productions the list belongs to (`list_tree`); a row traces only to one of them.
    """
    return _backfill_production(path, tree, write, pending(path))


def _backfill_production(path: Path, tree: Tree, write: bool,
                         rows: Sequence[dict[str, str]]) -> tuple[dict[str, str], dict[str, str]]:
    """Use the same rows for the report and the Production cells."""
    filled: dict[str, str] = {}
    untraced: dict[str, str] = {}
    owners: dict[str, Path] = {}
    for row in rows:
        if row.get(PRODUCTION, "").strip():
            continue
        found = trace(row, tree)
        if isinstance(found, Path):
            filled[row["#"]], owners[row["#"]] = row_production(found, tree.record), found
        else:
            untraced[row["#"]] = found
    if not write or not filled:
        return filled, untraced

    def fill(lines: list[str]) -> None:
        _ = _fill_column(path, lines, SECTION, PRODUCTION, filled)

    for number in filled if item_changes.moved() else ("",):
        _edit(path, next(iter(owners.values())), today(), fill, lambda _: f"production cells for {len(filled)} rows", row=number)
    return filled, untraced


@dataclass(frozen=True)
class _ItemChoice:
    identity: str
    source: str


def _record_cell(text: str) -> str:
    return " ".join(text.replace(SEPARATOR.strip(), "/").split())


def record_commits(merge: str, commits: Sequence[Commit], covered: Collection[str] = ()) -> list[Commit]:
    """List 2607: a merge whose commits give no visible line still gets an entry from its delivery record.

    The entry lists the merged commits in plain words. A record marked No visible change gives that entry instead.
    """
    from scripts.production import delivery_store

    found: list[Commit] = []
    deliveries = delivery_store.records_for_merge(merge)
    messages = {commit.sha: commit.message for commit in commits}
    numbers: dict[str, int] = {}
    if item_changes.moved():
        deliveries = sorted(deliveries, key=lambda record: (record.source, record.item))
    for saved in deliveries:
        carrier = next((commit for commit in reversed(commits) if commit.sha in {sha for sha, _ in saved.commits}),
                       commits[-1] if commits else None)
        if carrier is None:
            continue
        number = 0
        if item_changes.moved():
            base = len(entries(carrier.message)) + len(_named_items(carrier.message))
            number = numbers[carrier.sha] = numbers.get(carrier.sha, base) + 1
        if saved.item in covered:
            continue
        hidden = saved.no_visible_change
        change = (f"{delivery_store.NO_VISIBLE_CHANGE}: {hidden.reason}" if hidden is not None else saved.summary(messages))
        check, see = delivery_store.entry_words(saved)
        # The entry is text only: no code path of the merge or the publisher makes a picture for it.
        line = SEPARATOR.join((_record_cell(change), check, see, f"item {saved.item}", RECORD_CELL))
        # Only the entry line: the unit's own lines fill the same row in a second write (List 6034).
        found.append(replace(carrier, message=f"{carrier.subject}\n\n{TRAILER}: {line}\n", generated_entry=number))
    return found


def _fill_order(changes: Sequence[Visible | PublicationChange], rows: list[dict[str, str]], repo: Path) -> list[int]:
    """The order of the changes: other changes first, then the fills that no row holds, then the other fills.

    An entry takes the line that is not on a list yet before a line that another row already shows.
    """
    def rank(index: int) -> int:
        change = changes[index]
        if not isinstance(change, PublicationChange) or not change.entry_fill:
            return 0
        return 2 if _covered(rows, change, repo) else 1

    return sorted(range(len(changes)), key=rank)


def _entry_fills(merge: str, fills: Sequence[tuple[str, str, str]], commits: Sequence[Commit]) -> list[Commit]:
    """The commits of a merge whose valid unit lines fill its entries; add-entries names them for a merge on main."""
    wanted = {sha for filled, _, sha in fills if filled == merge}
    return _valid_unit_commits([commit for commit in commits if commit.sha in wanted])


def _valid_unit_commits(commits: list[Commit]) -> list[Commit]:
    """The commits of a merge whose own review lines are valid and that no later checkpoint replaces."""
    return [commit for commit in review_commits(commits)
            if not problem(commit.subject, commit.message, commit.files, timestamp=commit.timestamp)]


def _single_commit(repo: Path, sha: str) -> Commit:
    """A fast track lands as one commit, not a merge; its record entry rides on that commit."""
    stamp, message = _git(repo, "show", "-s", "--format=%ct%x1f%B", sha, "--").split("\x1f", 1)
    return Commit(sha, message.split("\n", 1)[0], message, (), int(stamp))


def _covered_items(commits: Sequence[Commit], checkpoint_items: Mapping[str, CheckpointWorkItem]) -> set[str]:
    """The items that a unit's own line names; a line with no item cell names its checkpoint's item (finding 2)."""
    covered: set[str] = set()
    for commit in commits:
        for entry in entries(commit.message):
            if not isinstance(entry, Visible):
                continue
            item = entry.work_item if isinstance(entry.work_item, WorkListItem) else checkpoint_items.get(commit.sha)
            if isinstance(item, WorkListItem):
                covered.add(item.identity)
    return covered


@item_changes.session
def entry_keys(paths: Iterable[Path] | None = None) -> set[tuple[str, str]]:
    """Each (item, merge hash) that has an entry on a change list, in To review or Reviewed.

    An entry that a person withdrew counts, because the change is answered. An entry that was taken back does not.
    """
    if paths is None:
        folder = lists_directory()
        paths = sorted({*folder.glob(PREFIX + "*.md"), *item_changes.paths(folder)})
    keys: set[tuple[str, str]] = set()
    for path in paths:
        for row in review_rows(path):
            found = _HASH.search(row.get("Merged", ""))
            # A row with an empty Item cell is not linked to an item, so it is no entry (Opus read point 1).
            # An entry that was taken back links nothing, so a rerun adds the entry again.
            if found is not None and (item := _plain(row.get(ITEM, ""))) and not _unlinked(row):
                keys.add((item, found[0][:SHORT]))
    return keys


@item_changes.session
def unfilled_entries(paths: Iterable[Path] | None = None) -> set[tuple[str, str]]:
    """Each (item, merge hash) whose To review entry still has the words of a record, with no check steps."""
    if paths is None:
        folder = lists_directory()
        paths = sorted({*folder.glob(PREFIX + "*.md"), *item_changes.paths(folder)})
    keys: set[tuple[str, str]] = set()
    for path in paths:
        for row in review_snapshot(path).pending:
            found = _HASH.search(row.get("Merged", ""))
            if (found is not None and (item := _plain(row.get(ITEM, ""))) and not _withdrawn(row)
                    and record_entry(row.get(CHECK, ""), hidden=False)):
                keys.add((item, found[0][:SHORT]))
    return keys


def entry_added(keys: Collection[tuple[str, str]], item: str, merge: str) -> bool:
    """Whether the change of merge is linked on item. A failed link leaves the cell empty, so main does not move."""
    return bool(item) and (item, merge[:SHORT]) in keys


def recorded_merges(repo: Path, tip: str) -> list[str]:
    """The merges in origin/main..tip that have a delivery record, newest first. It reads the local origin/main."""
    from scripts.production import delivery_store

    return [sha for sha in _git(repo, "rev-list", "--first-parent", tip, "^origin/main", "--").split()
            if delivery_store.records_for_merge(sha)]


def unadded_merges(repo: Path, tip: str) -> list[str]:
    """List 2607: the recorded merges in origin/main..tip with an item that has no entry yet, newest first.

    Raise ChangeReviewError when origin main cannot be fetched.
    """
    from scripts.production import delivery_store

    # A stale origin/main only adds merges to the range, so an empty range needs no fetch.
    if not recorded_merges(repo, tip):
        return []
    # Opus read point 5: a stale origin/main would add entries for merges that main already has.
    fetched = git_step("-C", str(repo), "fetch", "-q", "origin", "main")
    if fetched.returncode:
        detail = " ".join((fetched.stderr or fetched.stdout).splitlines())
        raise ChangeReviewError(f"git fetch origin main failed: {detail}; main did not move")
    have = entry_keys()
    # A merge whose items all have a row already (a rerun, or the unit's lines) adds nothing.
    return [sha for sha in recorded_merges(repo, tip)
            if any(not entry_added(have, saved.item, sha) for saved in delivery_store.records_for_merge(sha))]


@admitted
@item_changes.session
def add_changes(repo: Path, production: Path, merge_branch: str, tip: str,
                record: staff.StaffSnapshot | None = None) -> list[str]:
    """List 2607: before main moves, add the change of each merge in origin/main..tip to its item.

    Raise ChangeReviewError when a change is not added to its item; the caller then does not push.
    A second call finds the entries and adds nothing, so a resume is safe.
    """
    from scripts.production import delivery_store

    if not recorded_merges(repo, tip):
        return []
    review_list = list_path(production, record=record)
    pending = unadded_merges(repo, tip)
    if not pending:
        return []
    if review_list is None:
        # Opus read tip 2c, point 1: no document line turns the entries off; the push stops and names the fix.
        raise ChangeReviewError(
            f"{', '.join(sha[:SHORT] for sha in pending)}: a change for an item and no change list for {production}; "
            + f"main did not move. Fix: give {production} a '{LIST_HEADER}' line and a root showrunner on staff, "
            + "or a list path in that line, then run it again")
    written = list_ready_rows(repo, production, merge_branch, record=record,
                              selection=AddBeforePush(tuple(reversed(pending))))
    have = entry_keys()
    missing = [f"{saved.item} {sha[:SHORT]}" for sha in pending for saved in delivery_store.records_for_merge(sha)
               if not entry_added(have, saved.item, sha)]
    if missing:
        raise ChangeReviewError("the change is not added to its item: " + ", ".join(missing) + "; main did not move")
    # A filled entry replaces the text that its add wrote, so each entry counts once.
    return list({(row.list_path, row_id(row.markdown)): row.markdown for row in written}.values())


# List 2649: the Review log names this closer, so a row that the backfill closed never reads as nate's verdict.
BACKFILL_CLOSER = "List 2649 backfill"


@admitted
@item_changes.session
def close_backfilled_entries(keys: Collection[tuple[str, str]], verdict: str, production: Path, day: date, *,
                             write: bool = True, folder: Path | None = None) -> list[str]:
    """Move matching open entries to Reviewed as the backfill tool.

    The keys contain item and short merge pairs.
    A row must have the check words of a record entry and have no saved verdict.
    Return the row IDs that close. In preview mode, return the IDs that would close.
    A folder reads other lists, such as the copies of a rehearsal. A folder needs preview mode.
    """
    if folder is not None and write:
        raise ChangeReviewError(f"{folder}: a close writes only the change lists")
    folder = lists_directory() if folder is None else folder
    closed: list[str] = []
    for path in sorted({*folder.glob(PREFIX + "*.md"), *item_changes.paths(folder)}):
        for row in review_snapshot(path).pending:
            if not _backfill_candidate(row, keys):
                continue
            if not write or _edit(path, production, day, _backfill_close(path, row["#"], keys, verdict, day),
                                  lambda _: f"backfill close {row['#']}", row=row["#"]):
                closed.append(item_changes.row_key(path, row["#"]))
    return closed


def _backfill_candidate(row: Mapping[str, str], keys: Collection[tuple[str, str]]) -> bool:
    found = _HASH.search(row.get("Merged", ""))
    return (found is not None and (row.get(ITEM, ""), found[0][:SHORT]) in keys
            and record_entry(row.get(CHECK, "")) and current_verdict(row).kind is ChangeVerdictKind.NONE)


def _backfill_close(path: Path, row: str, keys: Collection[tuple[str, str]], verdict: str,
                    day: date) -> Callable[[list[str]], bool]:
    def write(lines: list[str]) -> bool:
        columns, first, end = _table(path, lines, SECTION)
        index = next((index for index in range(first, end) if lines[index].startswith(f"| {row} |")), None)
        if index is None:
            return False
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        if not _backfill_candidate({column: _plain(value) for column, value in cells.items()}, keys):
            return False
        _ = lines.pop(index)
        append_row_review_log(cells, review_events.ReviewLog(datetime.now(user_zone()), BACKFILL_CLOSER, f"closed: {verdict}"))
        _move_to_reviewed(path, lines, cells, verdict, day)
        return True

    return write


@admitted
@item_changes.session
def remove_changes(merge: str, production: Path) -> list[str]:
    """List 2607: a merge that never reaches main takes back the entries it added before its push.

    Only the add before the push writes a row for such a merge, so an entry with the unit's own words goes too.
    """
    folder = lists_directory()
    short = merge[:SHORT]
    removed: list[str] = []
    if item_changes.moved():
        current = item_changes.index()
        for listing, entries in list(current.entries.items()):
            for key, row in list(entries.items()):
                details = current.items[current.holders[key]].item.record_details[key]
                saved = str(details.get("merge", ""))
                if (not saved or not merge or _withdrawn(row) or row.get("Verdict")
                        or not (saved.startswith(merge) or merge.startswith(saved))):
                    continue
                if withdraw_row(folder / listing, row["#"], TAKE_BACK_REASON,
                                datetime.now(UTC), production, off_item=True):
                    removed.append(key)
        return removed
    for path in sorted(folder.glob(PREFIX + "*.md")) if folder.is_dir() else []:
        for row in review_snapshot(path).pending:
            if item_changes.native(row["#"]):
                continue
            found = _HASH.search(row.get("Merged", ""))
            if found is None or not (found[0].startswith(short) or short.startswith(found[0])):
                continue
            if withdraw_row(path, row["#"], TAKE_BACK_REASON,
                            datetime.now(UTC), production, off_item=True):
                removed.append(f"{_owner(path)}/{row['#']}")
    return removed


@admitted
@item_changes.session
def take_back_changes(merges: Iterable[str], production: Path) -> list[str]:
    """List 2607 (Opus read point 3): merges that are undone before main has them take back their entries.

    Return one report line for each merge that had entries or could not take them back. A failure never stops
    the caller, because the caller already stops for the undone merge.
    """
    from scripts.production import delivery_store

    lines: list[str] = []
    # Only a merge with a delivery record adds entries before its push.
    eligible = [merge for merge in merges if delivery_store.records_for_merge(merge)]
    with ExitStack() as locks:
        if eligible and item_changes.moved():
            try:
                change_routing.review_root().mkdir(parents=True, exist_ok=True)
                _ = locks.enter_context(review_delivery_lock(change_routing.review_root()))
                _ = locks.enter_context(image_reference_lock())
                _ = locks.enter_context(item_changes.take_back_batch(eligible))
            except (ChangeReviewError, OSError, ValueError) as error:
                return [f"change review: {merge[:SHORT]} did not reach main; its entries stay: {error}" for merge in eligible]
        for merge in eligible:
            try:
                if removed := remove_changes(merge, production):
                    lines.append(f"change review: {merge[:SHORT]} did not reach main; took back " + ", ".join(removed))
            except (ChangeReviewError, OSError, ValueError) as error:
                lines.append(f"change review: {merge[:SHORT]} did not reach main; its entries stay: {error}")
    return lines


def close_confirmed_hidden(path: Path, written: Iterable[str], merge: str, production: Path, day: date) -> None:
    """List 2607: a No visible change entry that its reviewer confirmed goes to Reviewed as a closed entry."""
    from scripts.production import delivery_store

    confirmed = [saved for saved in delivery_store.records_for_merge(merge)
                 if saved.no_visible_change is not None and saved.no_visible_change.reviewer]
    for markdown in written:
        cells = _cells(markdown)
        if len(cells) < 2 or not _plain(cells[1]).startswith(delivery_store.NO_VISIBLE_CHANGE):
            continue
        for saved in confirmed:
            hidden = saved.no_visible_change
            if hidden is None or _plain(cells[1]) != _record_cell(f"{delivery_store.NO_VISIBLE_CHANGE}: {hidden.reason}"):
                continue
            if not re.search(rf"\b{saved.item}\b", markdown):
                continue
            _ = record_verdict(path, cells[0], f"works: {delivery_store.NO_VISIBLE_CHANGE}, confirmed by {hidden.reviewer}",
                               day, production)
            break


class _PublishedListMove(Protocol):
    @property
    def destination_writes(self) -> Mapping[Path, bytes]: ...

    @property
    def source_removals(self) -> tuple[Path, ...]: ...

    @property
    def read_times(self) -> tuple[datetime, ...]: ...


class _BackfillLinkStamp(Protocol):
    @property
    def history(self) -> str: ...

    @property
    def linked_by(self) -> str: ...


class _BackfillListItem(Protocol):
    @property
    def destination(self) -> list_destination.ListDestination: ...

    @property
    def keeper(self) -> staff.StaffId: ...

    @property
    def reviews(self) -> tuple[str, ...]: ...

    @property
    def created(self) -> str: ...

    def link_stamp(self, key: str) -> _BackfillLinkStamp: ...

    def reverse_text(self, keys: Sequence[str], source: str, *, restore: bool) -> bytes: ...


class _BackfillListSnapshot(Protocol):
    @property
    def items(self) -> Mapping[str, _BackfillListItem]: ...

    def referenced_numbers(self) -> set[int]: ...


class _PrepareBackfillListItem(Protocol):
    def __call__(self, number: int, title: str, key: str, kind: str, source: str, /) -> _ReservedBackfillItem: ...


class _ListItemsAPI(Protocol):
    def rollback_published_changes(self) -> AbstractContextManager[None]: ...

    def change_item_links(self) -> dict[str, tuple[str, ...]]: ...

    def link_published_change(self, destination: list_destination.ListDestination, key: str) -> None: ...

    def unlink_published_change(self, destination: list_destination.ListDestination, key: str) -> None: ...

    def prepare_published_change_move(self, key: str, separate_id: str, work_id: str) -> _PublishedListMove: ...

    def closed_item_ids(self) -> frozenset[str]: ...

    def reported_change_keys(self, keys: Collection[str]) -> frozenset[str]: ...

    def add_change_item(self, title: str, *, owner: staff.StaffId, review_key: str, source: str,
                        requester: staff.StaffId | list_exchange.Nate, kind: str = ...) -> str: ...

    def likely_type(self, title: str, commit_subjects: Iterable[str] = ()) -> StrEnum: ...

    def file_change_verdict_report(self, saved_identity: str, key: str, words: str, *, title: str, keyed_verdict: bool = False
                                   ) -> list_destination.ListDestination | investigation.NoListDestination: ...

    def apply_linked_change_fault(self, keeper: staff.StaffId, identity: str, key: str, attempt: str, words: str) -> None: ...

    def publish_list_replacements(self, paths: Iterable[Path]) -> None: ...

    def remap_change_item_keys(self, names: change_routing.ListRowRemap,
                               original_keys: Mapping[str, str],
                               locks: ExitStack | None) -> dict[Path, bytes]: ...

    def change_backfill_records(self) -> _BackfillListSnapshot: ...

    def lock_change_backfill(self) -> AbstractContextManager[None]: ...

    def change_backfill_keeper(self) -> staff.StaffId: ...

    def reserve_change_backfill_numbers(self, keeper: staff.StaffId, count: int, occupied: Collection[str]) -> list[int]: ...

    def change_backfill_item_builders(self, owners: Iterable[staff.StaffId], keeper: staff.StaffId,
                                     members: staff.StaffSnapshot) -> Mapping[staff.StaffId, _PrepareBackfillListItem]: ...

    def change_backfill_item_path(self, keeper: staff.StaffId, identity: str) -> Path: ...

    def mark_change_backfill_publication(self, keeper: staff.StaffId) -> None: ...


def _list_items_api() -> _ListItemsAPI:
    """Load the List module after the Review modules initialize."""
    return cast(_ListItemsAPI, cast(object, import_module("scripts.production.the_list")))


class _ChangeItems:
    """Resolve List destinations for new rows and the backfill."""

    def __init__(self, texts: dict[Path, str], *, include_aliases: bool = True,
                 item_links: Callable[[], dict[str, tuple[str, ...]]] | None = None) -> None:
        self.texts: dict[Path, str] = texts
        self.include_aliases: bool = include_aliases
        self.item_links: Callable[[], dict[str, tuple[str, ...]]] = _list_items_api().change_item_links if item_links is None else item_links
        self.messages: dict[tuple[tuple[Path, ...], str], tuple[Commit, ...]] = {}

    @cached_property
    def items(self) -> dict[str, tuple[str, ...]]:
        return self.item_links()

    @cached_property
    def direct_links(self) -> dict[str, set[str]]:
        """Index the keys that the List items hold."""
        direct: dict[str, set[str]] = {}
        for identity, reviews in self.items.items():
            for key in reviews:
                direct.setdefault(key, set()).add(identity)
        return direct

    @cached_property
    def _review_texts(self) -> dict[Path, str]:
        live = self.texts.copy()
        for folder in {path.parent for path in self.texts}:
            for path in folder.glob(f"{PREFIX}*.md"):
                if path not in live:
                    try:
                        live[path] = read(path)
                    except (OSError, UnicodeError):
                        if self.direct_links:
                            raise
        return live

    @cached_property
    def unverified_join_keys(self) -> frozenset[str]:
        """Identify reused keys without a recorded List move."""
        return frozenset(old for path, text in self._review_texts.items()
                         for old, number, moved in _joined_row_history(text.splitlines())
                         if not moved and old != f"{_owner(path)}/{number}")

    @cached_property
    def links(self) -> dict[str, set[str]]:
        """Index direct links and exact aliases from join records."""
        direct = self.direct_links
        if not direct:
            return direct

        owners = {_owner(path) for path in self._review_texts}
        moved: dict[str, set[str]] = {}
        remapped: set[str] = set()
        for path, text in self._review_texts.items():
            for old, number, list_keys_moved in _joined_row_history(text.splitlines()):
                if old in direct:
                    moved.setdefault(old, set()).add(f"{_owner(path)}/{number}")
                    if list_keys_moved:
                        remapped.add(old)
        links = {key: items for key, items in direct.items() if not (moved.get(key, set()) - {key})}
        if not self.include_aliases:
            # A join that moved all List links left these old keys free for new links.
            return links | {key: direct[key] for key in remapped}
        aliases: dict[str, set[str]] = {}
        for old, targets in moved.items():
            if len(targets) == 1 and old.partition("/")[0] not in owners:
                target, = targets
                aliases.setdefault(target, set()).update(direct[old])
        return aliases | links

    def propose(self, path: Path, row: dict[str, str], repos: tuple[Path, ...]) -> _ItemChoice:
        key = f"{_owner(path)}/{row['#']}"
        if (selected := row.get(ITEM)) == BEFORE_LIST:
            return _ItemChoice("", BEFORE_LIST)
        if selected:
            if selected not in self.items:
                raise ChangeReviewError(f"{key}: List item {selected} does not exist")
            return _ItemChoice(selected, "saved Item")
        if len(linked := self.links.get(key, ())) == 1:
            return _ItemChoice(next(iter(linked)), "reviews key")
        named = {identity for commit in self.matching_commits(row, repos) for identity in named_list_items(_commit_words(commit))}
        if len(named) == 1 and (identity := next(iter(named))) in self.items:
            return _ItemChoice(identity, "commit text")
        named = {identity for identity in named_list_items(_row_words(row)) if identity in self.items}
        if len(named) == 1:
            return _ItemChoice(next(iter(named)), "row text")
        return _ItemChoice("", "")

    def matching_commits(self, row: dict[str, str], repos: tuple[Path, ...]) -> Iterator[Commit]:
        title = _comparison_title(row["Change"])
        commits = {entry.sha: entry for sha in _row_commits(row) for entry in self.history(repos, sha)}
        yield from (entry for entry in commits.values() if _commit_matches_row(entry, title))

    def history(self, repos: tuple[Path, ...], commit: str) -> tuple[Commit, ...]:
        if not commit:
            return ()
        key = repos, commit
        if key not in self.messages:
            repo = _found_repo(repos, commit)
            if repo is None:
                self.messages[key] = ()
            else:
                header, message = _git(repo, "show", "-s", "--format=%H %ct %P%n%B", commit, "--").split("\n", 1)
                sha, stamp, *parents = header.split()
                children = merge_commits(repo, sha, include_merges=True)
                ancestry = {**children[0].ancestry, sha: tuple(parents)} if children else {sha: tuple(parents)}
                main = Commit(sha, message.partition("\n")[0], message, (), int(stamp), ancestry)
                self.messages[key] = main, *children
        return self.messages[key]

def _row_words(row: dict[str, str]) -> str:
    return "\n".join(value for column, value in row.items() if column not in ("#", "Change", ITEM, *HASH_COLUMNS))


def _change_item_title(row: dict[str, str]) -> str:
    return " ".join(row["Change"].split())


def _comparison_title(text: str) -> str:
    return " ".join(text.split()).rstrip(".").casefold()


def _commit_words(commit: Commit) -> str:
    subject = "" if _LINE.match(commit.subject) else commit.subject
    return subject + "\n" + _BODY_TRAILER.sub("", commit.message.partition("\n")[2])


def _commit_matches_row(commit: Commit, title: str) -> bool:
    subject = commit.subject.partition(": ")[2] or commit.subject
    words, separator, suffix = subject.rpartition(" (")
    if separator and suffix.endswith(")") and _LIST_NUMBER.fullmatch(suffix[:-1]):
        subject = words
    if _comparison_title(subject) == title:
        return True
    return any(isinstance(entry, Visible) and _comparison_title(entry.change) == title
               for entry in entries(commit.message))


def _row_commits(row: dict[str, str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(match[0] for column in HASH_COLUMNS for match in _HASH.finditer(row.get(column, ""))))


def _item_repositories(repo: Path, snapshots: Mapping[Path, ReviewListSnapshot],
                       record: staff.StaffSnapshot) -> tuple[Path, ...]:
    """Find the checkouts named by the review lists and their productions."""
    docs = {member.doc.path for member in record.find(kind="showrunner")
            if isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc))}
    for snapshot in snapshots.values():
        lines = snapshot.text.splitlines()
        if lines and lines[0] == FENCE and FENCE in lines[1:]:
            end = lines.index(FENCE, 1)
            docs.update(Path(value).expanduser()
                        for value in issues.header_fields(lines[1:end], frozenset({PRODUCTIONS})).get(PRODUCTIONS, []))
    repositories = dict.fromkeys((repo, *(path.parent.parent for path in snapshots)))
    for doc in sorted(docs):
        try:
            lines = doc.read_text(encoding="utf-8").splitlines()
            enrolled = enrolled_review_checkouts(doc, lines, record=record)
            if isinstance(enrolled, EnrolledReviewCheckouts):
                checkouts = enrolled.repositories
            else:
                location = session_staff.showrunner_git(doc)
                checkouts = (location.repository, location.folder)
        except (OSError, UnicodeError, Refusal):
            continue
        repositories.update(dict.fromkeys(checkouts))
    return tuple(repositories)


def backfill_items(paths: Sequence[Path], repo: Path) -> list[str]:
    """Report proposed List links."""
    record = staff.snapshot()
    report: list[str] = []
    snapshots = {path: review_snapshot(path) for path in paths}
    links = _ChangeItems({path: snapshot.text for path, snapshot in snapshots.items()})
    repos = _item_repositories(repo, snapshots, record)
    for path, snapshot in snapshots.items():
        for row in (*snapshot.pending, *snapshot.reviewed):
            if item_changes.native(row["#"]):
                continue
            choice = links.propose(path, row, repos)
            title = _change_item_title(row)
            verdict = " ".join(row.get("Verdict", "").split()) or "no verdict"
            target = f"List {choice.identity[1:]} ({choice.source})" if choice.identity else "new item"
            report.append(f"{_owner(path)} | {title} | {verdict} | {target}")
    return report


TRIAL_FILE = "trial.tsv"
TRIAL_COLUMNS = ("key", "change", "verdict", "commits", "item", "match", "plan")
SLICE_COLUMNS = ("key", "change", "verdict", "commits", "item")


def trial_items(paths: Sequence[Path], repo: Path, folder: Path, slices: int) -> list[str]:
    """Map each row to an existing List item or to a new item, and write no List item.

    trial.tsv holds every row. Each slice-N.tsv holds a share of the rows that no automatic match links,
    with an empty item cell for a List item number or "new".
    """
    if slices < 1:
        raise ChangeReviewError("backfill-items --slices takes a number of 1 or more")
    record = staff.snapshot()
    snapshots = {path: review_snapshot(path) for path in paths}
    links = _ChangeItems({path: snapshot.text for path, snapshot in snapshots.items()})
    repos = _item_repositories(repo, snapshots, record)
    closed_items = _list_items_api().closed_item_ids()
    rows: list[dict[str, str]] = []
    counts: dict[str, Counter[str]] = {}
    for path, snapshot in snapshots.items():
        tab = counts.setdefault(_owner(path), Counter())
        for row in (*snapshot.pending, *snapshot.reviewed):
            if item_changes.native(row["#"]):
                continue
            choice = links.propose(path, row, repos)
            if choice.identity:
                plan = "link, item closed" if choice.identity in closed_items else "link, item open"
            else:
                plan = BEFORE_LIST if _before_list(row, choice) else "new item, open"
            tab[choice.source or "left"] += 1
            rows.append({"key": f"{_owner(path)}/{row['#']}", "change": _change_item_title(row),
                         "verdict": " ".join(row.get("Verdict", "").split()), "commits": " ".join(_row_commits(row)),
                         "item": choice.identity, "match": choice.source, "plan": plan})
    folder.mkdir(parents=True, exist_ok=True)
    _write_tsv(folder / TRIAL_FILE, TRIAL_COLUMNS, rows)
    left = [row for row in rows if not row["item"]]
    size = -(-len(left) // slices)
    for number in range(slices):
        _write_tsv(folder / f"slice-{number + 1}.tsv", SLICE_COLUMNS, left[number * size:(number + 1) * size])
    report: list[str] = []
    for name, tab in counts.items():
        sources = ", ".join(f"{count} {source}" for source, count in sorted(tab.items()) if source != "left")
        report.append(f"{name}: {sum(tab.values()) - tab['left']} matched{f' ({sources})' if sources else ''}, {tab['left']} left")
    return report + [f"{len(rows) - len(left)} matched, {len(left)} left in {slices} slices of {size} rows or fewer"]


def _write_tsv(path: Path, columns: Sequence[str], rows: Sequence[Mapping[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, columns, delimiter="\t", extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


BACKFILL_SOURCE = "change review backfill"
_BACKFILL_OPEN_VERDICT = re.compile(
    r"(?:(?:showrunner vet: )?return(?:ed|s)?"
    + r"|not works?|not working|does not work|fails?|fault|defects?"
    + r"|feedback|same feedback|i (?:just gave|gave|provided) feedback)\b"
)


def _backfill_verdict_closes(row: dict[str, str]) -> bool:
    verdict = " ".join(row.get("Verdict", "").casefold().split())
    if _BACKFILL_OPEN_VERDICT.match(verdict):
        return False
    slots = delivery_state.DeliverySlots(delivery_state.NoDelivery(), delivery_state.NoDelivery())
    review_items = import_module("scripts.review_links.review_items")
    change_state = cast(Callable[[dict[str, str], delivery_state.DeliverySlots], str], review_items.change_state)
    return change_state(row, slots) == "Done"


def _backfill_owner(path: Path, row: dict[str, str], router: change_routing.StaffRouting,
                    owners: Mapping[str, staff.StaffId]) -> staff.StaffId:
    routed = router.owner(row, path)
    if isinstance(routed, change_routing.StaffRoutedChange):
        return routed.unit_id
    if isinstance(routed, change_routing.ShowrunnerOwnChange) and isinstance(routed.showrunner_id, str):
        return routed.showrunner_id
    if (named := owners.get(_owner(path))) is not None:
        return named
    raise ChangeReviewError(f"{_owner(path)}/{row['#']}: no owner; give --owner {_owner(path)}=<name>")


def backfill_owners(values: Sequence[str], record: staff.StaffSnapshot) -> dict[str, staff.StaffId]:
    """Read --owner LIST=NAME values. NAME is a showrunner or producer."""
    owners: dict[str, staff.StaffId] = {}
    for value in values:
        tab, separator, name = value.partition("=")
        found = [row.id for row in record.rows if row.name == name and row.kind in ("showrunner", "producer")]
        if not separator or not tab or len(found) != 1:
            raise ChangeReviewError(f"--owner {value}: give LIST=NAME with one showrunner or producer NAME")
        owners[tab] = found[0]
    return owners


def _before_list(row: dict[str, str], choice: _ItemChoice) -> bool:
    """A row with no List item and a closed verdict stays out of the List (nate, List 753)."""
    return choice.source == BEFORE_LIST or not choice.identity and _backfill_verdict_closes(row)


def read_matches(path: Path) -> dict[str, str]:
    """Read the hand matches: each key names a List item such as L698, or "new" for no item."""
    matches: dict[str, str] = {}
    with path.open(encoding="utf-8", newline="") as file:
        for line in csv.DictReader(file, delimiter="\t"):
            key, item = (line.get("key") or "").strip(), (line.get("item") or "").strip()
            if not key or not item:
                continue
            if item != "new" and not _LIST_ITEM.fullmatch(item):
                raise ChangeReviewError(f"{path}: {key}: write a List item such as L698, or new, not {item!r}")
            if matches.setdefault(key, item) != item:
                raise ChangeReviewError(f"{path}: {key}: two hand decisions name different items")
    return matches



def _unsure_changes(path: Path) -> frozenset[str]:
    """Read the keys tagged unsure in the historical trial."""
    with path.open(encoding="utf-8", newline="") as file:
        return frozenset(row["key"].strip() for row in csv.DictReader(file, delimiter="\t")
                         if (row.get("item") or "").strip().startswith("unsure "))


def _backfill_review_text(path: Path, original: str, cells: Mapping[str, str]) -> str:
    """Set the Item cells for the selected rows."""
    lines = original.splitlines(keepends=True)
    for section in (SECTION, REVIEWED):
        if not any(line.strip() == section for line in lines):
            continue
        columns, first, end = _table(path, lines, section)
        selected = [(index, value) for index in range(first, end)
                    if (value := cells.get(row_id(lines[index]))) is not None]
        if not selected:
            continue
        if ITEM not in columns:
            columns.append(ITEM)
            for index, cell in ((first - 2, ITEM), (first - 1, "---")):
                line = lines[index].rstrip("\r\n")
                lines[index] = f"{line} {cell} |" + lines[index][len(line):]
        column = columns.index(ITEM) + 1
        for index, value in selected:
            fragments = _BOUNDARY.split(lines[index])
            omitted = _omitted_table_cells(columns, len(fragments) - 2)
            fragments[-1:-1] = [""] * omitted
            fragments[column] = f" {_cell(value)} "
            lines[index] = "|".join(fragments)
    return "".join(lines)


class _BackfillRow(TypedDict):
    key: str
    action: Literal["link", "new item", "new item from unsure"]
    item: str
    type: str
    title: str
    row_identity: str


_BACKFILL_COLUMNS = ("key", "action", "item", "type", "new item title", "row identity")


class _ExistingBackfillItem(TypedDict):
    kind: Literal["existing"]
    keeper: str
    created: str
    reverse_present: bool
    reverse_stamp: str


class _NewBackfillItem(TypedDict):
    kind: Literal["new"]
    owner: str


class _ApprovedBackfillRow(TypedDict):
    preview: _BackfillRow
    path: str
    source_identity: str
    previous_item: str
    target: _ExistingBackfillItem | _NewBackfillItem


@dataclass(frozen=True)
class _CurrentBackfillRow:
    path: Path
    fields: dict[str, str]

    @property
    def item(self) -> str:
        return self.fields.get(ITEM, "")

    @property
    def closed(self) -> bool:
        return self.item == BEFORE_LIST or _backfill_verdict_closes(self.fields)

    @property
    def identity(self) -> str:
        return _backfill_identity({name: value for name, value in self.fields.items() if value and name != ITEM})

    @property
    def source_identity(self) -> str:
        return _backfill_identity({name: self.fields.get(name, "") for name in ("Change", "Merged", ADD_REQUEST)})


def _backfill_identity(fields: Mapping[str, str]) -> str:
    return sha256(json.dumps(dict(fields), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class _BackfillTables:
    snapshots: dict[Path, ReviewListSnapshot]
    rows: dict[str, _CurrentBackfillRow]
    duplicates: frozenset[str]

    def require_unique(self) -> None:
        if self.duplicates:
            key = min(self.duplicates)
            raise ChangeReviewError(f"{key}: repeated review row ID")

    def referenced_items(self, cells: Mapping[str, str]) -> set[str]:
        return {cells.get(key, row.item) for key, row in self.rows.items()
                if cells.get(key, row.item)} | {
            row.get(ITEM, "") for path, snapshot in self.snapshots.items()
            for row in (*snapshot.pending, *snapshot.reviewed) if f"{_owner(path)}/{row['#']}" in self.duplicates
        }


def _backfill_tables(paths: Collection[Path]) -> _BackfillTables:
    snapshots: dict[Path, ReviewListSnapshot] = {}
    rows: dict[str, _CurrentBackfillRow] = {}
    duplicates: set[str] = set()
    for path in paths:
        if path.is_symlink():
            raise ChangeReviewError(f"{path}: expected a regular review table")
        snapshot = snapshots[path] = review_snapshot(path)
        for fields in (*snapshot.pending, *snapshot.reviewed):
            if item_changes.native(fields["#"]):
                continue
            key = f"{_owner(path)}/{fields['#']}"
            if key in rows:
                duplicates.add(key)
            rows[key] = _CurrentBackfillRow(path, fields)
    return _BackfillTables(snapshots, rows, frozenset(duplicates))


@dataclass(frozen=True)
class _BackfillListRecords:
    snapshot: _BackfillListSnapshot
    reverse: dict[str, set[str]]

    @property
    def items(self) -> Mapping[str, _BackfillListItem]:
        return self.snapshot.items

    @classmethod
    def read(cls) -> _BackfillListRecords:
        snapshot = _list_items_api().change_backfill_records()
        reverse: dict[str, set[str]] = {}
        for identity, row in snapshot.items.items():
            for key in row.reviews:
                reverse.setdefault(key, set()).add(identity)
        return cls(snapshot, reverse)


def _plan_backfill(paths: Sequence[Path], repo: Path, owners: Mapping[str, staff.StaffId],
                   matches: Mapping[str, str], unsure: Collection[str], record: staff.StaffSnapshot,
                   *, selected: Collection[str] | None = None) -> list[_ApprovedBackfillRow]:
    list_items = _list_items_api()
    tables = _backfill_tables(paths)
    tables.require_unique()
    records = _BackfillListRecords.read()
    links = _ChangeItems({path: snapshot.text for path, snapshot in tables.snapshots.items()},
                         item_links=lambda: {identity: row.reviews for identity, row in records.items.items()})
    repos = _item_repositories(repo, tables.snapshots, record)
    router = change_routing.StaffRouting(record, {}, sources=[])
    rows: list[_ApprovedBackfillRow] = []
    for key, current in tables.rows.items():
        if (selected is not None and key not in selected or current.closed
                or not re.fullmatch(r"C[1-9][0-9]*", current.fields["#"])):
            continue
        saved = current.item
        named = matches.get(key, "")
        held = key in unsure and not named
        holders = records.reverse.get(key, set[str]())
        if saved and saved in holders:
            continue
        if saved or named or held:
            identity = saved or (named if named != "new" else "")
        else:
            identity = links.propose(current.path, current.fields, repos).identity
        if holders - {identity}:
            raise ChangeReviewError(f"{key}: a different List item already holds this change")
        target: _ExistingBackfillItem | _NewBackfillItem
        preview: _BackfillRow
        if identity:
            item = records.items.get(identity)
            if item is None:
                raise ChangeReviewError(f"{key}: List item {identity} does not exist")
            target = {"kind": "existing", "keeper": item.keeper, "created": item.created,
                      "reverse_present": key in item.reviews, "reverse_stamp": item.link_stamp(key).history}
            preview = {"key": key, "action": "link", "item": identity, "type": "", "title": "",
                       "row_identity": current.identity}
        else:
            title = _change_item_title(current.fields)
            subjects = (commit.subject for commit in links.matching_commits(current.fields, repos))
            kind = list_items.likely_type(title, subjects)
            target = {"kind": "new", "owner": _backfill_owner(current.path, current.fields, router, owners)}
            preview = {"key": key, "action": "new item from unsure" if held else "new item", "item": "",
                       "type": kind.value, "title": title, "row_identity": current.identity}
        rows.append({"preview": preview, "path": str(current.path), "source_identity": current.source_identity,
                     "previous_item": saved, "target": target})
    return rows


def _backfill_tsv_row(row: _BackfillRow) -> tuple[str, ...]:
    return row["key"], row["action"], row["item"], row["type"], row["title"], row["row_identity"]


def _print_backfill(rows: Iterable[_BackfillRow]) -> None:
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(_BACKFILL_COLUMNS)
    writer.writerows(map(_backfill_tsv_row, rows))


def _read_backfill_plan(path: Path) -> dict[str, tuple[str, ...]]:
    approved: dict[str, tuple[str, ...]] = {}
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, delimiter="\t", strict=True)
        if tuple(next(reader, ())) != _BACKFILL_COLUMNS:
            raise ChangeReviewError(f"{path}: expected a backfill preview from --dry-run")
        for cells in reader:
            if len(cells) != len(_BACKFILL_COLUMNS) or not cells[0] or cells[0] in approved:
                raise ChangeReviewError(f"{path}:{reader.line_num}: invalid or repeated backfill row")
            approved[cells[0]] = tuple(cells)
    return approved


def _verify_backfill_plan(rows: Sequence[_ApprovedBackfillRow], approved: Mapping[str, tuple[str, ...]]) -> None:
    current = {row["preview"]["key"]: _backfill_tsv_row(row["preview"]) for row in rows}
    for key in approved.keys() | current.keys():
        if approved.get(key) != current.get(key):
            raise ChangeReviewError(f"{key}: the approved backfill row changed")


class _BackfillSavedFile(TypedDict):
    mode: int
    contents: str


class _BackfillBackup(TypedDict):
    version: Literal[2]
    state: str
    reviews: str
    keeper: str
    source: str
    rows: list[_ApprovedBackfillRow]
    files: dict[str, _BackfillSavedFile]
    git: dict[str, dict[str, str]]


def _backfill_file_bytes(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ChangeReviewError(f"{path}: expected a regular file")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _review_git_state(paths: Sequence[Path]) -> dict[str, dict[str, str]]:
    """Record the branch, HEAD and index entries for the review tables."""
    state: dict[str, dict[str, str]] = {}
    for folder in sorted({path.parent for path in paths}):
        probe = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"],
                               capture_output=True, text=True, check=False)
        if probe.returncode:
            continue
        root = Path(probe.stdout.strip())
        names = [str(path.relative_to(root)) for path in paths if path.parent == folder]
        head = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD"],
                              capture_output=True, text=True, check=False).stdout.strip()
        state[str(folder)] = {
            "head": head,
            "ref": _git(root, "symbolic-ref", "-q", "HEAD").strip() if not head else
                   _git(root, "rev-parse", "--symbolic-full-name", "HEAD").strip(),
            "index": _git(root, "ls-files", "--stage", "-z", "--", *names),
            "head_files": _git(root, "ls-tree", "-z", head, "--", *names) if head else "",
        }
    return state


def _save_backfill_backup(folder: Path, rows: list[_ApprovedBackfillRow]) -> None:
    list_items = _list_items_api()
    keeper = list_items.change_backfill_keeper()
    table_paths = sorted({Path(row["path"]) for row in rows})
    list_paths = {list_items.change_backfill_item_path(staff.StaffId(target["keeper"]), row["preview"]["item"])
                  for row in rows if (target := row["target"])["kind"] == "existing"}
    list_paths.update(list_records.folder(keeper) / name for name in (".next-number", ".list-allocation-only"))
    files: dict[str, _BackfillSavedFile] = {}
    for path in [*table_paths, *sorted(list_paths)]:
        if (content := _backfill_file_bytes(path)) is not None:
            files[str(path)] = {"mode": stat.S_IMODE(path.stat().st_mode), "contents": base64.b64encode(content).decode("ascii")}
    backup: _BackfillBackup = {
        "version": 2, "state": str(record_store.state_root().resolve()), "reviews": str(lists_directory().resolve()),
        "keeper": keeper, "source": f"{BACKFILL_SOURCE} {uuid4().hex}", "rows": rows, "files": files,
        "git": _review_git_state(table_paths),
    }
    folder.mkdir(mode=0o700)
    write_text_atomic(folder / "backfill.json", json.dumps(backup, ensure_ascii=False), new_file_mode=0o600)


def _read_backfill_backup(folder: Path) -> _BackfillBackup:
    backup = cast(_BackfillBackup, json.loads((folder / "backfill.json").read_text(encoding="utf-8")))
    if backup.get("version") != 2:
        raise ChangeReviewError(f"{folder}: create a new backup from an approved preview")
    if (backup["state"], backup["reviews"]) != (str(record_store.state_root().resolve()), str(lists_directory().resolve())):
        raise ChangeReviewError("The backup belongs to another Review or List store.")
    return backup


class _ReservedBackfillItem(TypedDict):
    identity: str
    created: str
    text: str


class _BackfillJournal(TypedDict):
    phase: Literal["list", "review", "applied", "restoring", "restored"]
    new_items: dict[str, _ReservedBackfillItem]
    restore_keys: list[str]
    conflicts: dict[str, str]
    removed: list[str]
    retained: list[str]


@dataclass(frozen=True)
class _BackfillPair:
    row: _ApprovedBackfillRow
    identity: str
    keeper: staff.StaffId
    created: str

    @property
    def key(self) -> str:
        return self.row["preview"]["key"]

    @property
    def path(self) -> Path:
        return _list_items_api().change_backfill_item_path(self.keeper, self.identity)


def _backfill_pairs(backup: _BackfillBackup, journal: _BackfillJournal) -> Iterator[_BackfillPair]:
    for row in backup["rows"]:
        target = row["target"]
        if target["kind"] == "new":
            item = journal["new_items"][row["preview"]["key"]]
            yield _BackfillPair(row, item["identity"], staff.StaffId(backup["keeper"]), item["created"])
        else:
            yield _BackfillPair(row, row["preview"]["item"], staff.StaffId(target["keeper"]), target["created"])


class _BackfillLinkState(Enum):
    BEFORE = "before backfill"
    APPLIED = "written by backfill"
    CHANGED = "changed after backup"


def _backfill_reverse_state(pair: _BackfillPair, records: _BackfillListRecords, source: str) -> _BackfillLinkState:
    target = pair.row["target"]
    item = records.items.get(pair.identity)
    holders = records.reverse.get(pair.key, set[str]())
    if holders - {pair.identity}:
        return _BackfillLinkState.CHANGED
    if item is None:
        return _BackfillLinkState.BEFORE if target["kind"] == "new" else _BackfillLinkState.CHANGED
    if (item.created != pair.created
            or item.keeper != pair.keeper and
            list_records.list_folder_identity(item.keeper) != list_records.list_folder_identity(pair.keeper)):
        return _BackfillLinkState.CHANGED
    stamp = item.link_stamp(pair.key)
    linked = pair.key in item.reviews
    if target["kind"] == "existing" and target["reverse_present"]:
        return _BackfillLinkState.APPLIED if linked and stamp.history == target["reverse_stamp"] else _BackfillLinkState.CHANGED
    if linked and stamp.linked_by == source:
        return _BackfillLinkState.APPLIED
    before_stamp = target["reverse_stamp"] if target["kind"] == "existing" else ""
    return _BackfillLinkState.BEFORE if not linked and stamp.history == before_stamp else _BackfillLinkState.CHANGED


def _backfill_current_row(row: _ApprovedBackfillRow, tables: _BackfillTables, *, restore: bool) -> _CurrentBackfillRow:
    key = row["preview"]["key"]
    current = tables.rows.get(key)
    if current is None or current.path != Path(row["path"]):
        raise ChangeReviewError(f"{key}: the review row is missing or moved")
    if key in tables.duplicates:
        raise ChangeReviewError(f"{key}: repeated review row ID")
    if current.closed:
        raise ChangeReviewError(f"{key}: the review row is closed")
    same = (current.source_identity == row["source_identity"] if restore
            else current.identity == row["preview"]["row_identity"])
    if not same:
        raise ChangeReviewError(f"{key}: the review row changed since preview")
    return current


def _new_backfill_journal(backup: _BackfillBackup, tables: _BackfillTables,
                          records: _BackfillListRecords, keeper: staff.StaffId) -> _BackfillJournal:
    new: list[_ApprovedBackfillRow] = []
    for row in backup["rows"]:
        current = _backfill_current_row(row, tables, restore=False)
        preview = row["preview"]
        key = preview["key"]
        if current.item != row["previous_item"]:
            raise ChangeReviewError(f"{key}: the Item cell changed after backup")
        target = row["target"]
        if target["kind"] == "new":
            if records.reverse.get(key):
                raise ChangeReviewError(f"{key}: a List item now holds this change")
            new.append(row)
        else:
            pair = _BackfillPair(row, preview["item"], staff.StaffId(target["keeper"]), target["created"])
            if _backfill_reverse_state(pair, records, backup["source"]) is _BackfillLinkState.CHANGED:
                raise ChangeReviewError(f"{key}: the reverse link changed after backup")
    members = staff.snapshot()
    owners = {staff.StaffId(target["owner"]) for row in new if (target := row["target"])["kind"] == "new"}
    list_items = _list_items_api()
    build = list_items.change_backfill_item_builders(owners, keeper, members)
    numbers = list_items.reserve_change_backfill_numbers(keeper, len(new), records.items) if new else []
    new_items: dict[str, _ReservedBackfillItem] = {}
    for row, number in zip(new, numbers, strict=True):
        preview = row["preview"]
        target = row["target"]
        assert target["kind"] == "new"
        owner = staff.StaffId(target["owner"])
        new_items[preview["key"]] = build[owner](number, preview["title"], preview["key"], preview["type"], backup["source"])
    return {"phase": "list", "new_items": new_items, "restore_keys": [], "conflicts": {}, "removed": [], "retained": []}


def _save_backfill_journal(path: Path, journal: _BackfillJournal) -> None:
    write_text_atomic(path, json.dumps(journal, ensure_ascii=False), new_file_mode=0o600)


def _publish_backfill_tables(tables: _BackfillTables, cells: Mapping[str, str]) -> None:
    by_path: dict[Path, dict[str, str]] = {}
    for key, item in cells.items():
        row = tables.rows[key]
        by_path.setdefault(row.path, {})[row.fields["#"]] = item
    for path, changes in by_path.items():
        current = path.read_bytes().decode()
        updated = _backfill_review_text(path, current, changes)
        if updated != current:
            _write_review_table(path, updated)


def _publish_backfill_list(updates: Mapping[Path, bytes | None]) -> None:
    if updates:
        with _publish_review_files(updates, next(iter(updates))):
            pass


def _write_backfill(backup: _BackfillBackup, journal_path: Path, tables: _BackfillTables) -> list[_BackfillRow]:
    keeper = _list_items_api().change_backfill_keeper()
    if keeper != backup["keeper"]:
        raise ChangeReviewError("The List producer changed after backup. Create a new backup.")
    tables.require_unique()
    records = _BackfillListRecords.read()
    if journal_path.exists():
        journal = cast(_BackfillJournal, json.loads(journal_path.read_text(encoding="utf-8")))
    else:
        journal = _new_backfill_journal(backup, tables, records, keeper)
        _save_backfill_journal(journal_path, journal)
    if journal["phase"] in ("restoring", "restored"):
        raise ChangeReviewError("This backfill has a restore record. Create a new backup to write again.")
    pairs = list(_backfill_pairs(backup, journal))
    if journal["phase"] != "applied":
        _finish_backfill(backup, journal_path, journal, tables, records, pairs)
    return [{**pair.row["preview"], "item": pair.identity} for pair in pairs]


def _finish_backfill(backup: _BackfillBackup, journal_path: Path, journal: _BackfillJournal,
                     tables: _BackfillTables, records: _BackfillListRecords, pairs: Sequence[_BackfillPair]) -> None:
    cells: dict[str, str] = {}
    updates: dict[Path, bytes | None] = {}
    links: dict[str, list[str]] = {}
    list_items = _list_items_api()
    source = backup["source"]
    for pair in pairs:
        current = _backfill_current_row(pair.row, tables, restore=False)
        if current.item not in (pair.row["previous_item"], pair.identity):
            raise ChangeReviewError(f"{pair.key}: the Item cell changed during backfill")
        state = _backfill_reverse_state(pair, records, source)
        if state is not _BackfillLinkState.APPLIED:
            if state is _BackfillLinkState.CHANGED or journal["phase"] != "list":
                raise ChangeReviewError(f"{pair.key}: the reverse link changed during backfill")
            if pair.key in journal["new_items"]:
                if _backfill_file_bytes(pair.path) is not None:
                    raise ChangeReviewError(f"{pair.key}: {pair.identity} now holds a different List record")
                updates[pair.path] = journal["new_items"][pair.key]["text"].encode()
            else:
                links.setdefault(pair.identity, []).append(pair.key)
        if current.item != pair.identity:
            cells[pair.key] = pair.identity
    if journal["phase"] == "list":
        for identity, keys in links.items():
            row = records.items[identity]
            updates[list_items.change_backfill_item_path(row.keeper, identity)] = row.reverse_text(keys, source, restore=False)
        if journal["new_items"]:
            list_items.mark_change_backfill_publication(staff.StaffId(backup["keeper"]))
        _publish_backfill_list(updates)
        journal["phase"] = "review"
        _save_backfill_journal(journal_path, journal)
    _publish_backfill_tables(tables, cells)
    journal["phase"] = "applied"
    _save_backfill_journal(journal_path, journal)


def _select_backfill_restore(pairs: Iterable[_BackfillPair], tables: _BackfillTables, records: _BackfillListRecords,
                             backup: _BackfillBackup, journal: _BackfillJournal) -> dict[str, str]:
    cells: dict[str, str] = {}
    for pair in pairs:
        saved = pair.row["previous_item"]
        reverse = _backfill_reverse_state(pair, records, backup["source"])
        try:
            item = _backfill_current_row(pair.row, tables, restore=True).item
        except ChangeReviewError as error:
            current = tables.rows.get(pair.key)
            forward_unwritten = (saved != pair.identity and journal["phase"] != "applied" and pair.key not in tables.duplicates
                                and (current is None or current.item == saved))
            if not forward_unwritten or reverse is _BackfillLinkState.CHANGED:
                journal["conflicts"][pair.key] = str(error)
                continue
            item = saved
        if reverse is _BackfillLinkState.CHANGED or (journal["phase"] in ("review", "applied")
                                                     and reverse is not _BackfillLinkState.APPLIED):
            journal["conflicts"][pair.key] = f"{pair.key}: the reverse link changed. Kept the pair."
        elif item != pair.identity and (item != saved or journal["phase"] == "applied"):
            journal["conflicts"][pair.key] = f"{pair.key}: the Item cell changed. Kept the pair."
        else:
            cells[pair.key] = saved
    return cells


def _restore_backfill_list(backup: _BackfillBackup, journal_path: Path, journal: _BackfillJournal,
                           records: _BackfillListRecords, pairs: Sequence[_BackfillPair],
                           cells: Mapping[str, str], referenced: Collection[str]) -> None:
    list_items = _list_items_api()
    edits: dict[str, list[str]] = {}
    updates: dict[Path, bytes | None] = {}
    journal["removed"] = [identity for identity in journal["removed"] if identity not in records.items]
    journal["retained"] = []
    for pair in pairs:
        if pair.key not in cells or pair.identity not in records.items:
            continue
        new = journal["new_items"].get(pair.key)
        if new is not None:
            if pair.identity not in referenced and _backfill_file_bytes(pair.path) == new["text"].encode():
                updates[pair.path] = None
                journal["removed"].append(pair.identity)
                continue
            journal["retained"].append(pair.identity)
        target = pair.row["target"]
        if target["kind"] == "existing" and target["reverse_present"]:
            continue
        if _backfill_reverse_state(pair, records, backup["source"]) is _BackfillLinkState.APPLIED:
            edits.setdefault(pair.identity, []).append(pair.key)
    for identity, keys in edits.items():
        row = records.items[identity]
        path = list_items.change_backfill_item_path(row.keeper, identity)
        updated = row.reverse_text(keys, backup["source"], restore=True)
        if saved := backup["files"].get(str(path)):
            original = base64.b64decode(saved["contents"])
            if not original.endswith(b"\n") and updated == original + b"\n":
                updated = original
        updates[path] = updated
    _save_backfill_journal(journal_path, journal)
    _publish_backfill_list(updates)


def _restore_backfill(backup: _BackfillBackup, journal_path: Path, tables: _BackfillTables) -> None:
    if item_changes.moved():
        return
    if not journal_path.exists():
        print("The backfill has no published links to restore.")
        return
    journal = cast(_BackfillJournal, json.loads(journal_path.read_text(encoding="utf-8")))
    if journal["phase"] != "restored":
        records = _BackfillListRecords.read()
        pairs = list(_backfill_pairs(backup, journal))
        if journal["phase"] == "restoring":
            selected = set(journal["restore_keys"])
            pairs = [pair for pair in pairs if pair.key in selected]
        cells = _select_backfill_restore(pairs, tables, records, backup, journal)
        referenced = tables.referenced_items(cells)
        numbers = records.snapshot.referenced_numbers()
        referenced.update(f"L{number}" for number in numbers)
        journal["phase"] = "restoring"
        journal["restore_keys"] = list(cells)
        _save_backfill_journal(journal_path, journal)
        _publish_backfill_tables(tables, {key: value for key, value in cells.items()
                                         if key in tables.rows and tables.rows[key].item != value})
        _restore_backfill_list(backup, journal_path, journal, records, pairs, cells, referenced)
        journal["phase"] = "restored"
        _save_backfill_journal(journal_path, journal)
    for message in journal["conflicts"].values():
        print(message, file=sys.stderr)
    print(f"Restored {len(journal['restore_keys'])} pairs. Kept {len(journal['conflicts'])} conflicting pairs.")
    print(f"Removed {len(journal['removed'])} new items. Kept {len(journal['retained'])} edited or referenced new items.")


@contextmanager
def _backfill_locks(paths: Sequence[Path], review_folder: Path) -> Generator[None]:
    with ExitStack() as locks:
        folders = {path.parent.resolve() for path in paths}
        if review_folder.is_dir():
            folders.add(review_folder.resolve())
        for folder in sorted(folders):
            _ = locks.enter_context(_list_directory_lock(folder))
        _ = locks.enter_context(_list_items_api().lock_change_backfill())
        yield


_held_review_locks: ContextVar[frozenset[Path]] = ContextVar("held_review_locks", default=frozenset())


@contextmanager
def _list_lock(path: Path) -> Generator[None]:
    with _list_directory_lock(path.parent):
        yield


@contextmanager
def _list_directory_lock(folder: Path) -> Generator[None]:
    folder = folder.resolve()
    held = _held_review_locks.get()
    if folder in held:
        yield
        return
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        token = _held_review_locks.set(held | {folder})
        try:
            yield
        finally:
            _held_review_locks.reset(token)
    finally:
        os.close(descriptor)


@contextmanager
def review_delivery_lock(root: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
    lock = root.resolve() / ".review-link-delivery.lock"
    held = _held_review_locks.get()
    if lock in held:
        yield file_lock.LockResult.ACQUIRED
        return
    with after_locks.lock_scope(), file_lock.exclusive(lock, wait=wait) as result:
        if result is file_lock.LockResult.BUSY:
            yield result
            return
        token = _held_review_locks.set(held | {lock})
        try:
            yield result
        finally:
            _held_review_locks.reset(token)


@contextmanager
def checked_review_write(path: Path, root: Path, check: Callable[[], Result]) -> Generator[Result]:
    """Check a Review card while holding its list and delivery locks."""
    with review_delivery_lock(root), _list_lock(path):
        yield check()


@contextmanager
def _list_image_lock(folder: Path) -> Generator[None]:
    """Lock the Review directory and then the shared images."""
    with _list_directory_lock(folder), image_reference_lock():
        yield


@contextmanager
def linked_answer_read_lock(root: Path) -> Generator[None]:
    """Keep change answers stable while the List saves a read."""
    folder = change_routing.lists_directory_if_configured()
    with (review_delivery_lock(root),
          _list_directory_lock(folder) if folder is not None and folder.is_dir() else nullcontext(),
          image_reference_lock()):
        yield


@contextmanager
def item_link_write(path: Path) -> Generator[None]:
    """Keep the List destination stable until the Review row saves its Item."""
    with (image_reference_lock() if item_changes.moved() else _list_image_lock(path.parent),
          record_store.list_destination_lock()):
        yield


@contextmanager
def image_reference_lock() -> Generator[None]:
    """Protect image checks, row writes, and image cleanup across all lists."""
    lock = change_routing.review_root().resolve() / ".change-image-references.lock"
    held = _held_review_locks.get()
    if lock in held:
        yield
        return
    lock.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(lock):
        token = _held_review_locks.set(held | {lock})
        try:
            yield
        finally:
            _held_review_locks.reset(token)


def change_heading(row: Mapping[str, str]) -> str:
    """Use the List number and title, or only the title for a change without a List item."""
    item = row.get(ITEM, "").strip()
    title = row.get("Change", "").strip() or "Untitled change"
    return f"List {item[1:]} — {title}" if re.fullmatch(r"L[1-9][0-9]*", item) else title


def _target_heading(target: ReviewRowTarget) -> str:
    for row in review_rows(target.path):
        if row["#"] == target.row:
            return change_heading(row)
    raise RowNotListed("The change is not on a review list.")


def with_reply_row(description: str, row: str) -> str:
    """Keep the agent's reply argument separate from the change description."""
    return f"{description}\n  --row {row}"


def describe(row: dict[str, str], *, record: staff.StaffSnapshot | None = None) -> str:
    """Describe the change and the check without the reply key."""
    record = staff.initial_snapshot() if record is None else record
    shown = dict(row)
    member = record.by_id(staff.StaffId(row.get(PRODUCTION, "")))
    if member is not None and row.get("Verdict") in (None, "", WITHDRAWN):
        parent = record.by_id(member.parent.id) if member.kind == "unit" and isinstance(member.parent, staff.ReportsTo) else member
        shown[PRODUCTION] = parent.name if parent is not None else member.name
    producer = record.by_id(staff.StaffId(row.get(PRODUCER, "")))
    if producer is not None:
        shown[PRODUCER] = producer.name
    if URGENCY in shown:
        shown[URGENCY] = ", ".join(part.strip() for part in shown[URGENCY].split(",")
                                   if not part.strip().startswith("after "))
    rest = [f"  {column}: {value}" for column, value in shown.items()
            if column not in ("#", "Change", CHECK, ITEM, SAVED_BLANKS) and value]
    return "\n".join([change_heading(row), f"  {CHECK}: {row.get(CHECK, '')}", *rest])


def lands(verdict: str) -> bool:
    """Land on an opening `works` or `fine`, after optional `okay`/`ok` and row id.
    Case and later words do not affect the result; any other start returns the row."""
    return _LANDS.match(verdict) is not None


def _to_review(path: Path, lines: list[str], row: str) -> tuple[list[str], int]:
    """The To review table's column names and the index of `row` in it; a row not there is refused."""
    columns, first, end = _table(path, lines, SECTION)
    index = next((index for index in range(first, end) if lines[index].startswith(f"| {row} |")), None)
    if index is None:
        raise ChangeReviewError(f"{row} is not on the list to review")
    return columns, index


@dataclass(frozen=True)
class KeepRowText:
    """Keep the current Change and How to check cells."""


@dataclass(frozen=True)
class RowWrite[Result]:
    """A row mutation and its work after the list lock is released."""

    write: Callable[[list[str]], Result]
    after: Callable[[], None]


def named_review_list(doc: Path) -> Path | NoPublicationList:
    """Read the review list path that this production document names."""
    if named := _line_value(doc):
        return Path(named).expanduser()
    return NoPublicationList()


def named_review_lists() -> Generator[Path]:
    """Give each review list that a showrunner's document names. It can be outside lists_directory()."""
    for member in staff.initial_snapshot().find(kind="showrunner"):
        if isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc)) and member.doc.path.is_file():
            named = named_review_list(member.doc.path)
            if isinstance(named, Path):
                yield named


@item_changes.session
def _remove_unused_image(path: Path, identity: str) -> None:
    """Remove an image only after all known review lists release it."""
    with image_reference_lock():
        item_changes.drop_index()
        try:
            paths = {path, *path.parent.glob(PREFIX + "*.md"), *lists_directory().glob(PREFIX + "*.md")}
            paths.update(item_changes.paths(lists_directory()))
            if item_changes.moved() and any(details.get("image") == identity
                                            for saved in item_changes.index().items.values()
                                            for details in saved.item.record_details.values()):
                return
            paths.update(named_review_lists())
            if any(row.get(IMAGE) == identity for source in paths for row in review_rows(source)):
                return
        except (ChangeReviewError, OSError, UnicodeError) as error:
            _print_warning(f"image {identity} kept because a review list could not be checked: {error}")
            return
        image_store.remove_change(change_routing.review_root(), identity)


def _corrects_hidden_words(cells: Mapping[str, str], item: Visible | KeepRowText) -> bool:
    """Whether the row has No visible change before and after the edit.

    List 6588: such a row has nothing to show, so its words change with no image and it keeps its label.
    New check steps make that row visible, and a visible row needs its image.
    """
    from scripts.production import delivery_store

    if not _plain(cells.get("Change", "")).startswith(delivery_store.NO_VISIBLE_CHANGE):
        return False
    hidden = Visible("", delivery_store.HIDDEN_CHECK, delivery_store.HIDDEN_SEE).how()
    return isinstance(item, Visible) and all(
        check.removesuffix(".") == hidden for check in (_plain(cells.get(CHECK, "")), item.how()))


def _edit_write(path: Path, row: str, item: Visible | KeepRowText, image: str) -> RowWrite[str]:
    """Edit the selected text and image cells without changing the row's identity or position."""
    from scripts.production import delivery_store

    removed_image = ""

    def write(lines: list[str]) -> str:
        nonlocal removed_image
        columns, index = _to_review(path, lines, row)
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        current_image = _plain(cells.get(IMAGE, ""))
        # List 2607: a record entry is text only, so its check steps can go on it with no image.
        hidden = _corrects_hidden_words(cells, item)
        entry = not image and not current_image and (hidden or record_entry(_plain(cells.get(CHECK, "")), hidden=False))
        if not entry:
            _require_row_image(image or current_image, row)
        resolved_image = "" if entry else _row_image(image or current_image, row)
        _add_column(path, lines, SECTION, IMAGE)
        columns, index = _to_review(path, lines, row)
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        if isinstance(item, Visible):
            label = delivery_store.NO_VISIBLE_CHANGE
            words = f"{label}: {item.change}" if hidden and not item.change.startswith(label) else item.change
            cells.update({"Change": _cell(words), CHECK: _cell(item.how())})
        removed_image = current_image if current_image != resolved_image else ""
        cells[IMAGE] = _cell(resolved_image)
        written = _row(path, columns, cells)
        lines[index] = written + "\n"
        return written

    def after() -> None:
        if removed_image:
            _remove_unused_image(path, removed_image)

    return RowWrite(write, after)


def edit_row(path: Path, row: str, item: Visible | KeepRowText, day: date, production: Path,
             *, image: str = "") -> str:
    """Edit a row and remove its previous image when no review row uses it."""
    change = _edit_write(path, row, item, image)
    written = _edit(path, production, day, change.write, lambda _: f"edit {row}", row=row)
    change.after()
    return written


def mark_row(path: Path, row: str, now: datetime, production: Path) -> str:
    """Mark `row` important to the user, keeping its prerequisite; return the row written."""

    def write(lines: list[str]) -> str:
        _add_column(path, lines, SECTION, URGENCY)
        columns, index = _to_review(path, lines, row)
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        _, after = _rank({"#": row, URGENCY: _plain(cells.get(URGENCY, ""))})
        written = _row(path, columns, {**cells, URGENCY: _cell(urgency.cell(urgency.mark(now), after))})
        lines[index] = written + "\n"
        return written

    return _edit(path, production, now.date(), write, lambda _: f"mark {row} important", row=row)


@dataclass(frozen=True)
class RecordedMerge:
    text: str


@dataclass(frozen=True)
class MergeNotRecorded:
    pass


@dataclass(frozen=True)
class VerdictRecorded:
    merged: RecordedMerge | MergeNotRecorded


@dataclass(frozen=True)
class VerdictAlreadyRecorded:
    verdict: str
    day: str
    merged: RecordedMerge | MergeNotRecorded


@dataclass(frozen=True)
class VerdictConflict:
    recorded: str
    day: str


def row_merge(cells: dict[str, str]) -> RecordedMerge | MergeNotRecorded:
    text = _plain(cells.get("Merged", ""))
    return RecordedMerge(text) if text else MergeNotRecorded()


LIST_VERDICT_MARK = 'list-verdict:'
VALIDATION_FAULT_PREFIX = 'Check found a problem: '


class ChangeVerdictKind(Enum):
    NONE = 'none'
    WORKS = 'works'
    NOT_WORKS = 'not works'
    BACKFILL_CLOSED = 'backfill closed'


@dataclass(frozen=True)
class CurrentChangeVerdict:
    kind: ChangeVerdictKind
    words: str
    # The button "Does not work" shows as pressed. An older verdict in other words came from no button.
    fault_pressed: bool = False


NO_CHANGE_VERDICT = CurrentChangeVerdict(ChangeVerdictKind.NONE, '')


def _is_linked_verdict(event: review_events.ReviewLog) -> bool:
    return event.feedback_request_id.startswith(LIST_VERDICT_MARK)


def _linked_words(event: review_events.ReviewLog) -> str:
    if event.feedback_request_id.startswith(LIST_VERDICT_MARK + "standalone-dated-"):
        return event.words.partition(") — ")[2] or event.words
    return event.words


def _checked_verdict(words: str) -> CurrentChangeVerdict:
    return CurrentChangeVerdict(ChangeVerdictKind.WORKS if lands(words) else ChangeVerdictKind.NOT_WORKS, words,
                                fault_pressed=re.match(r'not works(?:\s|:|$)', words, re.IGNORECASE) is not None)


def _check_fault(earlier: CurrentChangeVerdict, words: str) -> CurrentChangeVerdict:
    """Take the words of the check. The button that nate pressed before the check stays pressed."""
    return replace(earlier, kind=ChangeVerdictKind.NOT_WORKS, words=words.removeprefix(VALIDATION_FAULT_PREFIX))


def current_verdict(row: Mapping[str, str]) -> CurrentChangeVerdict:
    """Read saved verdicts in log order and use the cell for a later standalone verdict."""
    cell = row.get('Verdict', '')
    if cell == WITHDRAWN:
        return CurrentChangeVerdict(ChangeVerdictKind.NONE, cell)
    verdict = NO_CHANGE_VERDICT
    cell_is_logged = False
    for event in review_events.decode(row.get('Review log', '')):
        if _is_linked_verdict(event):
            if event.explicit_fault:
                verdict = CurrentChangeVerdict(ChangeVerdictKind.NOT_WORKS, event.words, fault_pressed=True)
                try:
                    cell_is_logged = date.fromisoformat(row.get("Date", "")) <= event.time.astimezone(user_zone()).date()
                except ValueError:
                    cell_is_logged = True
            elif event.words.startswith(VALIDATION_FAULT_PREFIX) and item_changes.moved():
                verdict = _check_fault(verdict, event.words)
            else:
                verdict = _checked_verdict(_linked_words(event))
                cell_is_logged |= cell == verdict.words
        elif event.words.startswith(WITHDRAWAL_PREFIX):
            verdict = NO_CHANGE_VERDICT
            cell_is_logged = False
        elif event.who == BACKFILL_CLOSER:
            words = event.words.removeprefix('closed: ')
            cell_is_logged |= cell == words
            # A backfill can close only a change with no verdict.
            if verdict.kind is ChangeVerdictKind.NONE:
                verdict = CurrentChangeVerdict(ChangeVerdictKind.BACKFILL_CLOSED, words)
        elif event.words.startswith(VALIDATION_FAULT_PREFIX):
            verdict = _check_fault(verdict, event.words)
    if cell and not cell_is_logged:
        return _checked_verdict(cell)
    return verdict


def linked_verdict_for_attempt(row: Mapping[str, str], attempt: str) -> str:
    """Read the latest linked verdict for delivery recovery."""
    for event in reversed(review_events.decode(row.get('Review log', ''))):
        if _is_linked_verdict(event):
            return event.words if event.feedback_request_id == LIST_VERDICT_MARK + attempt else ''
    return ''


def linked_verdict_words(row: Mapping[str, str]) -> str:
    """Read the saved verdict for the linked change controls."""
    if cell := row.get('Verdict'):
        return cell
    return next((_linked_words(event) for event in reversed(review_events.decode(row.get('Review log', '')))
                 if _is_linked_verdict(event)), '')


def linked_reviewed_without_works(row: Mapping[str, str]) -> bool:
    """Check if a linked row in the Reviewed table has no Works verdict. A backfill close is such a row."""
    verdict = row.get('Verdict', '')
    if not row.get(ITEM) or not verdict or verdict == WITHDRAWN:
        return False
    return current_verdict(row).kind is not ChangeVerdictKind.WORKS


def _retain_reviewed_fault(cells: dict[str, str], verdict: str, stamp: datetime) -> None:
    events = list(review_events.decode(_plain(cells.get('Review log', ''))))
    marker = LIST_VERDICT_MARK + 'standalone-' + uuid4().hex
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if _is_linked_verdict(event):
            if _linked_words(event) == verdict:
                return
            break
        if (event.words == verdict and not event.feedback_request_id
                and (event.who == "nate" or event.recorded_for_nate() or item_changes.moved())):
            events[index] = replace(event, feedback_request_id=marker)
            cells['Review log'] = _cell(review_events.encode(tuple(events)))
            return
    if item_changes.moved():
        day = _plain(cells.get("Date", "")) or "date unavailable"
        words = f"Previous verdict ({day}) — {verdict}"
        dated = LIST_VERDICT_MARK + "standalone-dated-" + uuid4().hex
        events.append(review_events.ReviewLog(stamp, _caller_name(), words, dated))
        cells["Review log"] = _cell(review_events.encode(tuple(events)))
        return
    try:
        saved = datetime.fromisoformat(_plain(cells.get('Date', '')))
    except ValueError:
        saved = stamp
    if saved.tzinfo is None:
        saved = saved.replace(tzinfo=stamp.tzinfo)
    events.append(review_events.ReviewLog(saved, 'nate', verdict, marker))
    cells['Review log'] = _cell(review_events.encode(tuple(events)))


def _write_linked_verdict(path: Path, lines: list[str], row: str, verdict: str,
                          day: date, attempt: str | None, who: str = 'nate') -> VerdictRecorded:
    """Keep the source fields when a linked change moves between tables."""
    for section in (SECTION, REVIEWED):
        if not any(line.strip() == section for line in lines):
            continue
        columns, first, end = _table(path, lines, section)
        index = next((index for index in range(first, end) if lines[index].startswith(f'| {row} |')), None)
        if index is not None:
            cells = dict(zip(columns, _table_cells(lines.pop(index), columns)))
            break
    else:
        raise ChangeReviewError(f'{row} is no longer on the review list')
    stamp = datetime.now(user_zone())
    if attempt is None:
        _retain_reviewed_fault(cells, verdict, stamp)
    else:
        append_row_review_log(cells, review_events.ReviewLog(stamp, who, verdict, LIST_VERDICT_MARK + attempt))
    reopening = attempt is None and item_changes.moved()
    target = REVIEWED if not reopening and lands(verdict) else SECTION
    if target == REVIEWED:
        if not any(line.strip() == REVIEWED for line in lines):
            _insert(lines, len(lines), list[str](("\n" + BODY[BODY.index(REVIEWED):]).splitlines()))
        cells.update(Verdict=_cell(verdict), Date=day.isoformat())
    else:
        _ = cells.pop('Verdict', None)
        _ = cells.pop('Date', None)
    for column, value in cells.items():
        if value:
            _add_column(path, lines, target, column)
    columns, first, _ = _table(path, lines, target)
    _insert(lines, first, [_row(path, columns, {**dict.fromkeys(columns, ''), **cells})])
    return VerdictRecorded(row_merge(cells))


def reopen_linked_fault(path: Path, row: Mapping[str, str], production: Path) -> None:
    """Move a linked fault to To review before the next check or question."""
    day = today()
    local_row = row['#']
    words = current_verdict(row).words if item_changes.moved() else linked_verdict_words(row)
    _ = _edit(path, production, day,
              lambda lines: _write_linked_verdict(path, lines, local_row, words, day, None),
              lambda _: f'reopen {local_row}', row=local_row)


def _move_to_reviewed(path: Path, lines: list[str], cells: dict[str, str], verdict: str, day: date) -> None:
    """Write a closed row with its merge, history and recorded production."""
    retain_fields = verdict == WITHDRAWN or bool(cells.get(ITEM))
    member = None
    if not retain_fields:
        identity = staff.initial_snapshot()
        member = identity.by_id(staff.StaffId(_plain(cells.get(PRODUCTION, ""))))
        if member is not None:
            parent = identity.by_id(member.parent.id) if member.kind == "unit" and isinstance(member.parent, staff.ReportsTo) else member
            cells[PRODUCTION] = _cell(parent.name if parent is not None else member.name)
    if not any(line.strip() == REVIEWED for line in lines):
        reviewed_rows = list[str](("\n" + BODY[BODY.index(REVIEWED):]).splitlines())
        _insert(lines, len(lines), reviewed_rows)
    _add_column(path, lines, REVIEWED, "Merged")
    for column in ("Review log", IMAGE, ITEM, ADD_REQUEST):
        if cells.get(column):
            _add_column(path, lines, REVIEWED, column)
    if member is not None:
        _add_column(path, lines, REVIEWED, PRODUCTION)
    if PRODUCER in cells:
        _add_column(path, lines, REVIEWED, PRODUCER)
    if cells.get(KIND):
        for column in (KIND, CHECK, PRODUCTION):
            _add_column(path, lines, REVIEWED, column)
    if retain_fields:
        for column, value in cells.items():
            if value:
                _add_column(path, lines, REVIEWED, column)
    reviewed, top, _ = _table(path, lines, REVIEWED)
    _insert(lines, top, [_row(path, reviewed, {**dict.fromkeys(reviewed, ""), **cells,
                                               "Verdict": _cell(verdict), "Date": day.isoformat()})])


def _verdict_write(
    path: Path, row: str, verdict: str, day: date, *, superseded: str = '', file_linked_report: bool = False,
    defer_report: Callable[[Callable[[], None]], None] | None = None, validation_id: str = "",
) -> RowWrite[VerdictRecorded | VerdictAlreadyRecorded | VerdictConflict]:
    """Record a verdict once. Retain its merge and the result of an earlier write."""
    removed_image = ""

    def file_fault(lines: list[str], cells: dict[str, str]) -> None:
        outcome, _, words = verdict.partition(":")
        if file_linked_report and outcome.strip().casefold() == "not works":
            def file_report() -> None:
                title = " ".join(_plain(cells.get("Change", "")).split())
                saved = _plain(cells.get(ITEM, ""))
                destination = _list_items_api().file_change_verdict_report(
                    saved, item_changes.row_key(path, row), words.strip(), title=title, keyed_verdict=item_changes.moved())
                identity = f"L{destination.number}" if isinstance(destination, list_destination.ListDestination) else ""
                if identity == saved:
                    return
                _add_column(path, lines, REVIEWED, ITEM)
                reviewed, at, reviewed_cells = next(_row_locations(path, lines, row, (REVIEWED,)))
                reviewed_cells[ITEM] = identity
                lines[at] = _row(path, reviewed, reviewed_cells) + "\n"

            if defer_report is None:
                file_report()
            else:
                defer_report(file_report)

    def write(lines: list[str]) -> VerdictRecorded | VerdictAlreadyRecorded | VerdictConflict:
        nonlocal removed_image
        columns, first, end = _table(path, lines, SECTION)
        index = next((index for index in range(first, end) if lines[index].startswith(f"| {row} |")), None)
        if index is None:
            reviewed, first, end = _table(path, lines, REVIEWED)
            index = next((index for index in range(first, end) if lines[index].startswith(f"| {row} |")), None)
            if index is None:
                raise ChangeReviewError(f"{row} is not on the list to review")
            cells = dict(zip(reviewed, _table_cells(lines[index], reviewed)))
            if cells.get("Verdict", "") == _cell(verdict):
                if item_changes.moved():
                    file_fault(lines, cells)
                return VerdictAlreadyRecorded(verdict, _plain(cells.get("Date", "")), row_merge(cells))
            return VerdictConflict(_plain(cells.get("Verdict", "")), _plain(cells.get("Date", "")))
        cells = dict(zip(columns, _table_cells(lines.pop(index), columns)))
        image = _plain(cells.get(IMAGE, ""))
        if image and not cells.get(ITEM):
            removed_image = image
            cells[IMAGE] = ""
        if superseded:
            append_row_review_log(cells, review_events.ReviewLog(datetime.now(user_zone()), "nate", superseded))
        if item_changes.moved():
            marker = LIST_VERDICT_MARK + (validation_id or "standalone-" + uuid4().hex)
            stamp = now().replace(year=day.year, month=day.month, day=day.day)
            append_row_review_log(cells, review_events.ReviewLog(stamp, _caller_name(), verdict, marker))
        elif cells.get(ITEM) and cells.get("Review log"):
            previous = current_verdict({"Review log": _plain(cells.get("Review log", ""))})
            if previous.kind is not ChangeVerdictKind.NONE:
                marker = LIST_VERDICT_MARK + "standalone-" + uuid4().hex
                append_row_review_log(cells, review_events.ReviewLog(datetime.now(user_zone()), _caller_name(), verdict, marker))
        _move_to_reviewed(path, lines, cells, verdict, day)
        file_fault(lines, cells)
        return VerdictRecorded(row_merge(cells))

    def after() -> None:
        if removed_image:
            _remove_unused_image(path, removed_image)

    return RowWrite(write, after)


def record_verdict(
    path: Path, row: str, verdict: str, day: date, production: Path, *,
    report_warning: Callable[[str], None] = _print_warning,
    publish: Callable[[Path, str], None] | None = None, superseded: str = '',
    file_linked_report: bool = False, validation_id: str = "",
) -> VerdictRecorded | VerdictAlreadyRecorded | VerdictConflict:
    """Record a verdict once. Remove unused images from unlinked rows."""
    reports: list[Callable[[], None]] = []
    change = _verdict_write(path, row, verdict, day, superseded=superseded, file_linked_report=file_linked_report,
                            defer_report=reports.append if item_changes.moved() else None, validation_id=validation_id)
    result = _edit(path, production, day, change.write, lambda _: f"verdict {row}",
                   report_warning=report_warning, publish=publish, row=row, validation=(validation_id, verdict))
    for report in reports:
        report()
    try:
        change.after()
    except Exception as error:
        report_warning(f"{path} {row}: the verdict is saved. Image cleanup failed: {error}")
    return result


def _caller_name() -> str:
    identity = staff.runtime_id()
    return (showrunners.session_name(identity) if identity else "") or "unknown"


def withdraw_row(path: Path, row: str, words: str, stamp: datetime, production: Path, *, off_item: bool = False) -> bool:
    """Close a row as withdrawn and keep its earlier verdict in the log.

    A withdrawn row stays on its List item as withdrawn. While the change tables hold the changes,
    off_item also takes the link off the item. A take-back and the repair of an entry on the wrong item use it.
    """
    reason = _words("reason", words)
    event = review_events.ReviewLog(stamp, _caller_name(), WITHDRAWAL_PREFIX + reason)

    def write(lines: list[str]) -> bool:
        for section in (SECTION, REVIEWED):
            if not any(line.strip() == section for line in lines):
                continue
            columns, first, end = _table(path, lines, section)
            index = next((index for index in range(first, end) if lines[index].startswith(f"| {row} |")), None)
            if index is None:
                continue
            cells = dict(zip(columns, _table_cells(lines[index], columns)))
            events = review_events.decode(_plain(cells.get("Review log", "")))
            previous = _plain(cells.get("Verdict", ""))
            if previous == WITHDRAWN:
                latest = next((earlier for earlier in reversed(events) if earlier.words.startswith(WITHDRAWAL_PREFIX)), None)
                if latest is not None and latest.words == event.words:
                    return False
                raise ChangeReviewError(f"{row} is already withdrawn")
            try:
                slots = change_routing.delivery_slots(delivery, strict=True)
            except (OSError, ValueError) as error:
                raise ChangeReviewError(f"{row}: cannot read its verdict delivery record: {error}") from error
            if isinstance(slots.verdict, delivery_state.DeliveryIntent):
                raise ChangeReviewError(f"{row} has a pending verdict message. Withdraw it after delivery.")
            # List 2607 point 7: the item loses the link before the row closes, so a failed write can run again.
            if off_item and not item_changes.moved():
                _unlink_item(_plain(cells.get(ITEM, "")), f"{_owner(path)}/{row}")
            if previous and item_changes.moved():
                day = _plain(cells.get("Date", "")) or "date unavailable"
                if not any(earlier.words == previous for earlier in events):
                    words = f"Previous verdict ({day}) — {previous}"
                    events = (*events, review_events.ReviewLog(stamp, event.who, words))
            elif previous:
                previous_date = _plain(cells.get("Date", ""))
                try:
                    previous_time = datetime.fromisoformat(previous_date)
                    if previous_time.tzinfo is None:
                        previous_time = previous_time.replace(tzinfo=stamp.tzinfo)
                except ValueError:
                    previous_time = stamp
                    previous = f"Previous verdict ({previous_date or 'date unavailable'}) — {previous}"
                events = (*events, review_events.ReviewLog(previous_time, "nate", previous))
            cells["Review log"] = _cell(review_events.encode((*events, event)))
            if section == SECTION:
                cells[SAVED_BLANKS] = ", ".join(field for field in (URGENCY, CHECK) if not cells.get(field))
                del lines[index]
                _move_to_reviewed(path, lines, cells, WITHDRAWN, stamp.date())
            else:
                _add_column(path, lines, REVIEWED, "Review log")
                reviewed, _, _ = _table(path, lines, REVIEWED)
                cells.update({"Verdict": WITHDRAWN, "Date": stamp.date().isoformat()})
                lines[index] = _row(path, reviewed, cells) + "\n"
            return True
        raise RowNotListed(f"{row} is not on the change review list")

    root = change_routing.review_root()
    root.mkdir(parents=True, exist_ok=True)
    delivery = change_routing.delivery_path(root, path, row)
    with review_delivery_lock(root):
        return _edit(path, production, stamp.date(), write, lambda _: f"withdraw {row}", row=row)


def _unlink_item(identity: str, key: str) -> None:
    """Take the change link off its List item. A row with no item, or an item not on the List, has no link."""
    if not identity:
        return
    items_api = _list_items_api()
    listed = items_api.change_backfill_records().items.get(identity)
    if listed is not None and key in listed.reviews:
        items_api.unlink_published_change(listed.destination, key)


def _row_locations(path: Path, lines: list[str], row: str,
                   sections: tuple[str, ...]) -> Iterator[tuple[list[str], int, dict[str, str]]]:
    """Find the matching rows in the selected tables."""
    for section in sections:
        if not any(line.strip() == section for line in lines):
            continue
        columns, first, end = _table(path, lines, section)
        for index in range(first, end):
            if lines[index].startswith(f"| {row} |"):
                yield columns, index, dict(zip(columns, _table_cells(lines[index], columns)))


def _closed_withdrawal(path: Path, lines: list[str], row: str) -> tuple[int, dict[str, str]]:
    for _, index, cells in _row_locations(path, lines, row, (REVIEWED,)):
        if cells.get("Verdict") == WITHDRAWN:
            return index, cells
    raise ChangeReviewError(f"{row} is not withdrawn")


def reopen_row(path: Path, row: str, words: str, stamp: datetime, production: Path) -> None:
    """Restore a withdrawn row and record who reopened it."""
    reason = _words("reason", words)

    def write(lines: list[str]) -> None:
        index, cells = _closed_withdrawal(path, lines, row)
        saved_blanks = cells.pop(SAVED_BLANKS, "").split(", ")
        missing = [field for field in (URGENCY, CHECK) if not cells.get(field) and field not in saved_blanks]
        if missing:
            raise ChangeReviewError(f"{row}: exact restoration is unavailable. Missing fields: {', '.join(missing)}.")
        del lines[index]
        _ = cells.pop("Verdict", None)
        _ = cells.pop("Date", None)
        if owner := _plain(cells.get(PRODUCTION, "")):
            record = staff.initial_snapshot()
            if record.by_id(staff.StaffId(owner)) is None:
                matches = [member for member in record.find(kind="showrunner") if member.name == owner]
                if len(matches) == 1:
                    cells[PRODUCTION] = str(matches[0].id)
        append_row_review_log(cells, review_events.ReviewLog(stamp, _caller_name(), "Reopened: " + reason))
        for column, value in cells.items():
            if value:
                _add_column(path, lines, SECTION, column)
        columns, _, end = _table(path, lines, SECTION)
        _insert(lines, end, [_row(path, columns, dict.fromkeys(columns, "") | cells)])

    root = change_routing.review_root()
    root.mkdir(parents=True, exist_ok=True)
    with review_delivery_lock(root):
        _edit(path, production, stamp.date(), write, lambda _: f"reopen {row}", row=row)


def correct_withdraw_who(path: Path, row: str, at: str, who: str, production: Path) -> None:
    """Correct one withdrawal event in either review table."""
    stamp = _words("at", at)
    name = _words("who", who)

    def write(lines: list[str]) -> None:
        matches: list[tuple[list[str], int, dict[str, str], list[review_events.ReviewLog], int]] = []
        for columns, index, cells in _row_locations(path, lines, row, (SECTION, REVIEWED)):
            events = list(review_events.decode(_plain(cells.get("Review log", ""))))
            matches.extend((columns, index, cells, events, event_index) for event_index, event in enumerate(events)
                           if event.time.isoformat() == stamp and event.words.startswith(WITHDRAWAL_PREFIX))
        if len(matches) != 1:
            raise ChangeReviewError(f"{row} needs exactly one withdrawal event at {stamp}")
        (columns, index, cells, events, match), = matches
        if events[match].who != name:
            events[match] = replace(events[match], who=name)
            cells["Review log"] = _cell(review_events.encode(tuple(events)))
            lines[index] = _row(path, columns, cells) + "\n"

    _edit(path, production, today(), write, lambda _: f"correct withdraw who {row}", row=row)


def review_rows(path: Path) -> list[dict[str, str]]:
    """Read pending and saved page answers from the authoritative list."""
    snapshot = review_snapshot(path)
    return [*snapshot.pending, *snapshot.reviewed]


@item_changes.session
def move_producer(previous: staff.StaffId, owner: staff.StaffId, *, write: bool) -> list[str]:
    """Move matching Producer cells in every change-review list."""
    if item_changes.moved():
        current = item_changes.index()
        matches = [(name, key, row) for name, entries in current.entries.items()
                   for key, row in entries.items() if row[PRODUCER] == previous]
        if write and matches:
            with record_store.list_destination_lock(), item_changes.locked_items(
                    [current.holders[key] for _, key, _ in matches]) as items:
                for _, key, _ in matches:
                    identity = current.holders[key]
                    saved = item_changes.cells(items[identity], key)
                    if saved.get(PRODUCER) == previous:
                        items[identity] = item_changes.route_change(items[identity], key, owner)
        return [f"{name}  {row['#']}  {' '.join(row['Change'].split())[:80]}  {previous} -> {owner}"
                for name, _, row in matches]
    folder = lists_directory().resolve()
    if not folder.exists():
        return []
    report: list[str] = []
    updates: dict[Path, list[str]] = {}
    with _list_directory_lock(folder) if write else nullcontext():
        paths = {review_list_source(path) for path in folder.iterdir() if path.match(PREFIX + "*.md")}
        for path in sorted(paths):
            if path.parent != folder:
                raise ChangeReviewError(f"{path}: the review list is outside {folder}")
            lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
            for section in (SECTION, REVIEWED):
                if not any(line.strip() == section for line in lines):
                    continue
                columns, first, end = _table(path, lines, section)
                if PRODUCER not in columns:
                    continue
                producer = columns.index(PRODUCER) + 1
                title = columns.index("Change") + 1
                for index in range(first, end):
                    cells = _BOUNDARY.split(lines[index])
                    count = len(cells) - 2
                    if count + _omitted_table_cells(columns, count) != len(columns):
                        raise ChangeReviewError(f"{path}: {cells[1].strip()} has the wrong number of cells")
                    if cells[producer].strip() != previous:
                        continue
                    words = " ".join(_plain(cells[title]).split())[:80]
                    report.append(f"{path.name}  {cells[1].strip()}  {words}  {previous} -> {owner}")
                    cells[producer] = cells[producer].replace(previous, owner, 1)
                    lines[index] = "|".join(cells)
                    updates[path] = lines
        if write:
            published: list[Path] = []
            try:
                for path, lines in updates.items():
                    write_bytes_atomic(path, "".join(lines).encode("utf-8"))
                    _refresh_reviewed_ranges(path)
                    published.append(path)
            finally:
                if published:
                    _commit(published, f"move Producer {previous} to {owner}")
    return report


def _review_table(path: Path, lines: list[str], section: str, *,
                  skipped_row: Callable[[str, ChangeReviewError], None] | None = None) -> list[dict[str, str]]:
    """Decode one review table and refuse rows with missing or extra cells."""
    columns, first, end = _table(path, lines, section)
    result: list[dict[str, str]] = []
    for line in lines[first:end]:
        cells = _table_cells(line, columns)
        if len(cells) != len(columns):
            identity = cells[0] if cells else line.rstrip()
            error = ChangeReviewError(f"{path}: {identity} has the wrong number of cells")
            if skipped_row is None:
                raise error
            skipped_row(identity, error)
            continue
        result.append(dict(zip(columns, map(_plain, cells))))
    return result


@dataclass(frozen=True)
class ReviewListSnapshot:
    """One list read, with its metadata and both review tables."""

    text: str
    pending: list[dict[str, str]]
    reviewed: list[dict[str, str]]
    owner_rows: list[dict[str, str]] = field(default_factory=list)


class ReviewedRowRange(NamedTuple):
    first: int
    end: int
    identity: str
    active: bool


class ReviewedRanges(NamedTuple):
    prefix_end: int
    rows: tuple[ReviewedRowRange, ...]
    pending: tuple[ReviewedRowRange, ...]


ALL_REVIEW_ROWS: frozenset[str] = frozenset()


def _reviewed_ranges_path(path: Path) -> Path:
    name = sha256(os.fsencode(path.resolve())).hexdigest()
    return record_store.state_root() / 'counts' / 'change-review-ranges-v2' / f'{name}.json'


class ReviewedIndexStatus(Enum):
    MISSING = "no index for this list"
    STALE = "index for an older revision"
    INVALID = "unreadable or malformed index"


class PreparedReviewedList(NamedTuple):
    revision: record_store.FileStamp
    ranges: ReviewedRanges | Exception


type PreparedReviewedRanges = dict[Path, PreparedReviewedList]
_prepared_reviewed_ranges: ContextVar[PreparedReviewedRanges] = ContextVar('prepared_reviewed_ranges')


@record_store.newest_revision
def _prepare_reviewed_ranges(path: Path, stamp: record_store.FileStamp) -> ReviewedRanges:
    ranges = _saved_reviewed_ranges(path, stamp)
    if isinstance(ranges, ReviewedRanges):
        return ranges
    with path.open('rb') as source:
        data = source.read()
        if record_store.stat_stamp(os.fstat(source.fileno())) != stamp or record_store.file_stamp(path) != stamp:
            raise record_store.ReviewSourceRevisionChanged(f'The Change Review list changed during indexing: {path}')
        return _index_reviewed_ranges(path, data, stamp)


def prepare_reviewed_ranges(paths: Iterable[Path]) -> PreparedReviewedRanges:
    """Prepare the row positions or read failure for each list revision."""
    prepared: PreparedReviewedRanges = {}
    for path in paths:
        stamp = record_store.MISSING_STAMP
        try:
            stamp = record_store.file_stamp(path)
            if stamp != record_store.MISSING_STAMP:
                prepared[path] = PreparedReviewedList(stamp, _prepare_reviewed_ranges(path, stamp))
        except record_store.ReviewSourceRevisionChanged:
            raise
        except (OSError, UnicodeError, ChangeReviewError) as error:
            if isinstance(error, FileNotFoundError) and stamp != record_store.MISSING_STAMP:
                raise record_store.ReviewSourceRevisionChanged(str(path)) from error
            prepared[path] = PreparedReviewedList(stamp, error)
    return prepared


@contextmanager
def supplied_reviewed_ranges(prepared: PreparedReviewedRanges) -> Generator[None]:
    token = _prepared_reviewed_ranges.set(prepared)
    try:
        yield
    finally:
        _prepared_reviewed_ranges.reset(token)


def _saved_reviewed_ranges(path: Path, stamp: record_store.FileStamp) -> ReviewedRanges | ReviewedIndexStatus:
    try:
        saved = cast(object, json.loads(_reviewed_ranges_path(path).read_bytes()))
    except FileNotFoundError:
        return ReviewedIndexStatus.MISSING
    except (OSError, ValueError, RecursionError):
        return ReviewedIndexStatus.INVALID
    if not isinstance(saved, list):
        return ReviewedIndexStatus.INVALID
    index = cast(list[object], saved)
    if len(index) != 4:
        return ReviewedIndexStatus.INVALID
    recorded, prefix_end, rows, pending = index
    size = stamp[3]
    if not isinstance(recorded, list):
        return ReviewedIndexStatus.INVALID
    revision = cast(list[object], recorded)
    if len(revision) != len(stamp) or any(type(value) is not int for value in revision):
        return ReviewedIndexStatus.INVALID
    if revision != list(stamp):
        return ReviewedIndexStatus.STALE
    if not isinstance(prefix_end, int) or not 0 <= prefix_end <= size:
        return ReviewedIndexStatus.INVALID
    reviewed_ranges = _read_row_ranges(rows, prefix_end, size)
    pending_ranges = _read_row_ranges(pending, 0, prefix_end)
    if isinstance(reviewed_ranges, ReviewedIndexStatus) or isinstance(pending_ranges, ReviewedIndexStatus):
        return ReviewedIndexStatus.INVALID
    return ReviewedRanges(prefix_end, reviewed_ranges, pending_ranges)


def _read_row_ranges(rows: object, previous: int, size: int) -> tuple[ReviewedRowRange, ...] | ReviewedIndexStatus:
    if not isinstance(rows, list):
        return ReviewedIndexStatus.INVALID
    result: list[ReviewedRowRange] = []
    for row in cast(list[object], rows):
        if not isinstance(row, list):
            return ReviewedIndexStatus.INVALID
        fields = cast(list[object], row)
        if len(fields) != 4:
            return ReviewedIndexStatus.INVALID
        first, end, identity, active = fields
        if (not isinstance(first, int) or not isinstance(end, int) or not previous <= first < end <= size
                or not isinstance(identity, str) or not isinstance(active, bool)):
            return ReviewedIndexStatus.INVALID
        result.append(ReviewedRowRange(first, end, identity, active))
        previous = end
    return tuple(result)


def _index_reviewed_ranges(path: Path, data: bytes, stamp: record_store.FileStamp) -> ReviewedRanges:
    """Index row positions without storing the row contents."""
    raw = data.splitlines(keepends=True)
    lines = [line.decode('utf-8') for line in raw]
    offsets = list(accumulate(map(len, raw), initial=0))
    prefix_end = len(data)
    reviewed: tuple[ReviewedRowRange, ...] = ()
    if any(line.strip() == REVIEWED for line in lines):
        columns, first, end = _table(path, lines, REVIEWED)
        prefix_end = offsets[first]
        reviewed = _table_row_ranges(lines, offsets, columns, first, end)
    columns, first, end = _table(path, lines, SECTION)
    pending = _table_row_ranges(lines, offsets, columns, first, end) if offsets[end] <= prefix_end else ()
    ranges = ReviewedRanges(prefix_end, reviewed, pending)
    if stamp[3] == len(data) and record_store.file_stamp(path) == stamp:
        try:
            write_bytes_atomic(_reviewed_ranges_path(path), json.dumps((stamp, *ranges)).encode(), mode=0o600)
        except OSError:
            pass
    return ranges


def _table_row_ranges(lines: list[str], offsets: list[int], columns: list[str],
                      first: int, end: int) -> tuple[ReviewedRowRange, ...]:
    result: list[ReviewedRowRange] = []
    verdict = columns.index('Verdict') if 'Verdict' in columns else len(columns)
    for index in range(first, end):
        cells = _table_cells(lines[index], columns)
        identity = _plain(cells[0]) if len(cells) == len(columns) else ''
        has_verdict = verdict < len(cells) and bool(_plain(cells[verdict]))
        result.append(ReviewedRowRange(offsets[index], offsets[index + 1], identity, not identity or not has_verdict))
    return tuple(result)


def _listed_review_text(path: Path, *, include_reviewed: bool, selected_rows: frozenset[str]) -> str:
    """Read To review and the requested ranges of Reviewed."""
    prepared = _prepared_reviewed_ranges.get(None)
    try:
        source = path.open('rb', buffering=0)
    except FileNotFoundError:
        if prepared is not None and path in prepared:
            raise record_store.ReviewSourceRevisionChanged(str(path)) from None
        return BODY
    with source:
        stamp = record_store.stat_stamp(os.fstat(source.fileno()))
        if prepared is None:
            ranges = _prepare_reviewed_ranges(path, stamp)
        else:
            saved = prepared.get(path)
            if saved is None or saved.revision != stamp:
                raise record_store.ReviewSourceRevisionChanged(str(path))
            if isinstance(saved.ranges, Exception):
                raise saved.ranges
            ranges = saved.ranges
        parts: list[bytes] = []
        offset = 0
        if selected_rows:
            for row in ranges.pending:
                if row.identity and row.identity not in selected_rows:
                    parts.append(source.read(row.first - offset))
                    offset = source.seek(row.end)
        parts.append(source.read(ranges.prefix_end - offset))
        for row in ranges.rows:
            if _include_reviewed_range(row, include_reviewed, selected_rows):
                _ = source.seek(row.first)
                parts.append(source.read(row.end - row.first))
        if record_store.stat_stamp(os.fstat(source.fileno())) != stamp or record_store.file_stamp(path) != stamp:
            raise record_store.ReviewSourceRevisionChanged(str(path))
    return b''.join(parts).decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')


def _include_reviewed_range(row: ReviewedRowRange, include_reviewed: bool, selected_rows: frozenset[str]) -> bool:
    if not row.identity:
        return True
    return (not selected_rows or row.identity in selected_rows) if include_reviewed else row.active


@item_changes.session
def review_snapshot(path: Path, *, include_reviewed: bool = True, collect_owners: bool = False,
                    skipped_row: Callable[[str, ChangeReviewError], None] | None = None,
                    selected_rows: frozenset[str] = ALL_REVIEW_ROWS) -> ReviewListSnapshot:
    if not item_changes.moved():
        return source_snapshot(path, include_reviewed=include_reviewed, collect_owners=collect_owners,
                               skipped_row=skipped_row, selected_rows=selected_rows)
    # The items hold the open changes. The reviewed rows of the table are necessary only for the history and the owners.
    source = source_snapshot(path, include_reviewed=include_reviewed or collect_owners, skipped_row=skipped_row,
                             selected_rows=selected_rows)
    pending: list[dict[str, str]] = []
    history: list[dict[str, str]] = []
    owners: list[dict[str, str]] = []
    for row in item_changes.selected_rows(path, selected_rows) if selected_rows else item_changes.rows(path):
        if not row.get("Verdict"):
            pending.append(row)
        elif include_reviewed:
            history.append(row)
        elif collect_owners:
            owners.append(row)
    for row in (*source.pending, *source.reviewed):
        if selected_rows and row["#"] not in selected_rows:
            continue
        if item_changes.holder(item_changes.row_key(path, row["#"])) is not item_changes.NoChangeHolder.ABSENT:
            continue
        if include_reviewed:
            history.append(row)
        elif collect_owners:
            owners.append(row)
    return ReviewListSnapshot(source.text, pending, history, owners)


def source_snapshot(path: Path, *, include_reviewed: bool = True, collect_owners: bool = False,
                    skipped_row: Callable[[str, ChangeReviewError], None] | None = None,
                    selected_rows: frozenset[str] = ALL_REVIEW_ROWS) -> ReviewListSnapshot:
    """Read selected tables and retain only owner fields from excluded history."""
    owner_rows: list[dict[str, str]] = []
    if not collect_owners and (not include_reviewed or selected_rows):
        text = _listed_review_text(path, include_reviewed=include_reviewed, selected_rows=selected_rows)
    elif include_reviewed or not path.exists():
        text = read(path)
    else:
        lines: list[str] = []
        reviewed = False
        columns: list[str] = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip() == REVIEWED:
                    reviewed = True
                    lines.append(line)
                    continue
                if not reviewed:
                    lines.append(line)
                elif line.startswith("| # |"):
                    columns = _cells(line)
                    lines.append(line)
                elif line.startswith("| ---"):
                    lines.append(line)
                elif columns and line.startswith("| "):
                    cells = _table_cells(line, columns)
                    if len(cells) != len(columns):
                        lines.append(line)
                        continue
                    owner = {column:_plain(value) for column,value in zip(columns,cells)
                             if column in ("#", "Producer", "Production", "Verdict")}
                    if collect_owners:
                        owner_rows.append(owner)
                    if not owner.get("Verdict"):
                        lines.append(line)
        text = "".join(lines)
    lines = text.splitlines(keepends=True)
    pending = _review_table(path, lines, SECTION, skipped_row=skipped_row)
    history = (_review_table(path, lines, REVIEWED, skipped_row=skipped_row)
               if any(line.strip() == REVIEWED for line in lines) else [])
    return ReviewListSnapshot(text, pending, history, owner_rows)


@item_changes.session
def _review_snapshots(paths: Iterable[Path], *, sources: list[Path] | None = None,
                      include_reviewed: bool = True) -> dict[Path, ReviewListSnapshot]:
    """Report unreadable lists once. A source collector requires complete reads."""
    snapshots: dict[Path, ReviewListSnapshot] = {}
    for path in paths:
        if sources is not None:
            sources.append(path)
        try:
            snapshots[path] = review_snapshot(path) if include_reviewed else review_snapshot(path, include_reviewed=False)
        except (ChangeReviewError, OSError, UnicodeError) as error:
            if sources is not None:
                raise ValueError(str(error)) from error
            print(f"change review: {path}: {error}", file=sys.stderr)
    return snapshots


def append_row_review_log(cells: dict[str, str], event: review_events.ReviewLog) -> None:
    events = review_events.decode(_plain(cells.get("Review log", "")))
    cells["Review log"] = _cell(review_events.encode(review_events.append(events, event)))


def _append_review_log(path: Path, lines: list[str], row: str, event: review_events.ReviewLog, *,
                       legacy: review_events.ReviewLog | None = None,
                       before: review_events.ReviewLog | None = None) -> None:
    for section in (SECTION, REVIEWED):
        if not any(line.strip() == section for line in lines):
            continue
        columns, first, end = _table(path, lines, section)
        if not any(line.startswith(f"| {row} |") for line in lines[first:end]):
            continue
        _add_column(path, lines, section, "Review log")
        columns, first, end = _table(path, lines, section)
        index = next(index for index in range(first, end) if lines[index].startswith(f"| {row} |"))
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        if legacy is None and before is None:
            append_row_review_log(cells, event)
        else:
            events = review_events.decode(_plain(cells.get("Review log", "")))
            if not any(saved.feedback_request_id == event.feedback_request_id for saved in events):
                anchor = legacy or before
                assert anchor is not None
                event_index = len(events) - 1 - events[::-1].index(anchor)
                tail = event_index
                if legacy is not None:
                    event = replace(legacy, feedback_request_id=event.feedback_request_id)
                    tail += 1
                cells["Review log"] = _cell(review_events.encode((*events[:event_index], event, *events[tail:])))
        lines[index] = _row(path, columns, cells)+"\n"
        return


def record_review_log(path: Path, row: str, words: str, production: Path, who: str = "nate", *,
                      feedback_request_id: str = "",
                      event_time: datetime | Literal["write-time"] = "write-time",
                      legacy: review_events.ReviewLog | None = None,
                      before: review_events.ReviewLog | None = None) -> None:
    """Keep the review action on the change."""
    now = datetime.now().astimezone(user_zone())
    event = review_events.ReviewLog(now if event_time == "write-time" else event_time, who, words, feedback_request_id)
    _edit(path, production, now.date(), lambda lines: _append_review_log(
        path, lines, row, event, legacy=legacy, before=before),
          lambda _: f"review {row}", row=row,
          feedback=feedback_request_id if who == "nate" and words.lower().startswith("feedback: ") else "")


def save_item_link(path: Path, row: str, identity: str, production: Path) -> None:
    """Save the item that holds the pending row's review key."""
    if item_changes.moved():
        item_changes.transfer(path, row, identity)
        return
    def write(lines: list[str]) -> None:
        _add_column(path, lines, SECTION, ITEM)
        columns, index = _to_review(path, lines, row)
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        cells[ITEM] = _cell(identity)
        lines[index] = _row(path, columns, cells) + "\n"

    _edit(path, production, today(), write, lambda _: f"link {row} to {identity}", row=row)


def _tracked_item_candidates(folder: Path, item: WorkListItem) -> set[Path]:
    """Find tracked files that contain the source item number."""
    directory = next(parent for parent in (folder, *folder.parents) if parent.is_dir())
    probe = subprocess.run(["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
                           capture_output=True, check=False)
    if probe.returncode:
        if b"not a git repository" in probe.stderr:
            return set()
        raise ChangeReviewError(f"{folder}: {os.fsdecode(probe.stderr).strip()}")
    root = Path(os.fsdecode(probe.stdout.removesuffix(b"\n")))
    found = subprocess.run(["git", "-C", str(root), "grep", "-l", "-z", "-I", "-F", "-e", item.identity, "--"],
                           capture_output=True, check=False)
    if found.returncode == 1:
        return set()
    if found.returncode:
        raise ChangeReviewError(f"{root}: git grep failed. {os.fsdecode(found.stderr).strip()}")
    return {root / os.fsdecode(name) for name in found.stdout.split(b"\0") if name}


def _other_review_item_references(target: ReviewRowTarget, item: WorkListItem) -> list[ReviewRowTarget]:
    """Find other Review rows with the source item in their Item cell."""
    sources: list[Path] = []
    configured = lists_directory(sources=sources).resolve()
    folders = {target.path.parent.resolve(), configured}
    candidates = {target.path, *(source for folder in folders
                          for source in issues.source_paths(folder, PREFIX + "*.md", sources=sources))}
    documents = {member.doc.path for member in staff.snapshot().find(kind="showrunner")
                 if isinstance(member.doc, (staff.LiveDoc, staff.WrappedDoc))}
    for doc in sorted(documents):
        if record_store.saved_path_exists(doc) and (named := _line_value(doc)):
            candidates.add(Path(named).expanduser())
    registry = change_routing.review_root() / ".change-review-paths"
    for saved in issues.source_paths(registry, "*.path", sources=sources):
        candidate = Path(os.fsdecode(saved.read_bytes()))
        if not candidate.is_absolute() or saved.name != _review_path_record(candidate).name:
            raise ChangeReviewError(f"{saved}: invalid Review path record")
        candidates.add(candidate)
    known = {review_list_source(source) for source in candidates if record_store.saved_path_exists(source)}
    tracked = {review_list_source(source) for source in _tracked_item_candidates(configured, item)}
    selected = target.path.resolve()
    references: list[ReviewRowTarget] = []
    for source in sorted(known | tracked):
        strict = source in known
        lines = source.read_text(encoding="utf-8", errors="strict" if strict else "surrogateescape").splitlines(keepends=True)
        for section in (SECTION, REVIEWED):
            if (section == REVIEWED or not strict) and not any(line.strip() == section for line in lines):
                continue
            try:
                columns, _, _ = _table(source, lines, section)
            except ChangeReviewError:
                if strict:
                    raise
                continue
            if not strict and ("Change" not in columns or ITEM not in columns):
                continue
            if columns.count(ITEM) > 1:
                raise ChangeReviewError(f"{source}: multiple Item columns in {section}")
            references.extend(ReviewRowTarget(source, entry["#"]) for entry in _review_table(source, lines, section)
                              if entry.get(ITEM) == item.identity and (source, entry["#"]) != (selected, target.row))
    return references


@dataclass(frozen=True)
class _ReviewItemMove:
    row: str
    source: str
    destination: str
    reads: tuple[review_events.ReviewLog, ...]

    def apply(self, path: Path, text: str) -> str:
        lines = text.splitlines(keepends=True)
        for section in (SECTION, REVIEWED):
            if not any(line.strip() == section for line in lines):
                continue
            columns, first, end = _table(path, lines, section)
            for index in range(first, end):
                line = lines[index]
                if _cells(line)[:1] != [self.row]:
                    continue
                cells = dict(zip(columns, _table_cells(line, columns)))
                if columns.count(ITEM) != 1 or cells.get(ITEM) not in (self.source, self.destination):
                    raise ChangeReviewError(f"{self.row}: Git does not contain the source or destination Item")
                events = review_events.decode(_plain(cells.get("Review log", "")))
                reads = tuple(event for event in self.reads if event not in events)
                if cells[ITEM] == self.destination and not reads:
                    return text
                if reads and "Review log" not in columns:
                    _add_column(path, lines, section, "Review log", pad_rows=False)
                    columns, _, _ = _table(path, lines, section)
                if reads:
                    cells["Review log"] = _cell(review_events.encode((*events, *reads)))
                ending = line[len(line.rstrip("\r\n")):]
                lines[index] = _row(path, columns, {**cells, ITEM: self.destination}) + ending
                return "".join(lines)
        raise ChangeReviewError(f"{self.row}: the Review row is missing")


class _LinkedChangeAnswerSource(Protocol):
    @property
    def row(self) -> Mapping[str, str]: ...


class _LinkedChangeForRead(Protocol):
    @property
    def source(self) -> _LinkedChangeAnswerSource: ...


class _ChangeAnswerReader(Protocol):
    ExactReviewRecord: Callable[[Path, str, staff.StaffId], object]

    def aware(self, value: datetime, zone: ZoneInfo) -> datetime: ...

    def dated_review_log(self, text: str, zone: ZoneInfo) -> tuple[review_events.ReviewLog, ...]: ...

    def change_items(self, root: Path, members: staff.StaffSnapshot, *, zone: ZoneInfo,
                     selection: object, sources: list[Path]) -> Iterable[_LinkedChangeForRead]: ...


def _moved_review_reads(path: Path, row: str, times: tuple[datetime, ...]
                        ) -> tuple[review_events.ReviewLog, ...]:
    if not times:
        return ()
    review_items = cast(_ChangeAnswerReader, cast(object, import_module("scripts.review_links.review_items")))
    review_page = import_module("scripts.review_links.review_page")
    linked_answers = cast(Callable[[_LinkedChangeAnswerSource, tuple[review_events.ReviewLog, ...]],
                                   list[review_events.ReviewLog]], review_page.linked_change_answers)
    change_page = import_module("scripts.review_links.change_page")
    answer_time = cast(Callable[[review_events.ReviewLog], question_path.AnswerTime], change_page.linked_reply_time)
    zone = user_zone()
    mark = max(review_items.aware(stamp, zone).astimezone(UTC) for stamp in times)
    key = f"{_owner(path)}/{row}"
    selection = review_items.ExactReviewRecord(path, key, staff.StaffId(""))
    for item in review_items.change_items(change_routing.review_root(), staff.snapshot(),
                                          zone=zone, selection=selection, sources=[]):
        source = item.source
        log = review_items.dated_review_log(source.row.get("Review log", ""), zone)
        for answer in linked_answers(source, log):
            stamp = answer_time(answer)
            if isinstance(stamp, datetime) and stamp <= mark and question_path.has_unread_answer(stamp, log):
                return (review_events.ReviewLog(mark, "nate", "Marked read"),)
    return ()


def _move_item(target: ReviewRowTarget, separate: WorkListItem, work: WorkListItem) -> None:
    if separate == work:
        raise ChangeReviewError("--from and --item must name different items")
    path, row = target.path, target.row
    if item_changes.moved():
        with review_delivery_lock(change_routing.review_root()), image_reference_lock():
            item_changes.transfer(path, row, work.identity, separate.identity)
        return
    key = f"{_owner(path)}/{row}"
    items_api = _list_items_api()
    with review_delivery_lock(change_routing.review_root()), _list_lock(path), image_reference_lock():
        lines = path.read_bytes().decode().splitlines(keepends=True)
        matches: list[tuple[list[str], int]] = []
        for section in (SECTION, REVIEWED):
            if any(line.strip() == section for line in lines):
                columns, first, end = _table(path, lines, section)
                matches.extend((columns, index) for index in range(first, end)
                               if _cells(lines[index])[:1] == [row])
        if len(matches) != 1:
            raise ChangeReviewError(f"{key}: expected one Review row")
        columns, index = matches[0]
        values = _table_cells(lines[index], columns)
        if columns.count(ITEM) != 1 or len(values) != len(columns):
            items = ", ".join(value for column, value in zip(columns, values) if column == ITEM and value)
            folder = change_routing.lists_directory_if_configured()
            default = folder / f"{PREFIX}{_owner(path)}.md" if folder is not None else None
            selection = ["--row", key] if default and path.resolve() == default.resolve() else [
                "--list", str(path.resolve()), "--row", row]
            command = shlex.join(["change_review.py", "move-item", *selection,
                                  "--from", separate.identity, "--item", work.identity])
            raise ChangeReviewError(f"{key}: expected one Item cell for {separate.identity} to {work.identity}. "
                                    + f"Found {items or 'no item'}. Keep the source Item cell, then run {command}.")
        cells = dict(zip(columns, values))
        if cells[ITEM] not in (separate.identity, work.identity):
            raise ChangeReviewError(f"{key}: the Review Item must be {separate.identity} or {work.identity}")
        with items_api.lock_change_backfill():
            if cells[ITEM] == separate.identity and _review_move_has_answer(cells):
                raise ChangeReviewError(f"{separate.identity}: the item keeps nate's answer and stays.")
            try:
                references = _other_review_item_references(target, separate)
            except (ChangeReviewError, OSError, ValueError) as error:
                raise ChangeReviewError(f"{separate.identity}: cannot check Review references. {error}") from error
            if references:
                repairs = [
                    f"Row {ref.row} in {ref.path}. Run " + shlex.join([
                        "change_review.py", "clear-item", "--list", str(ref.path), "--row", ref.row,
                        "--item", separate.identity]) + " if the Item cell is wrong."
                    for ref in references
                ]
                raise ChangeReviewError(f"{separate.identity}: another record refers to the separate item. "
                                        + " ".join(repairs))
            prepared = items_api.prepare_published_change_move(key, separate.identity, work.identity)
            fingerprint = sha256(os.fsencode(path.resolve()) + b"\0"
                                 + f"{row}/{separate.identity}/{work.identity}".encode()).hexdigest()
            intent = change_routing.review_root() / ".change-move" / f"{fingerprint}.json"
            pending = record_store.saved_path_exists(intent)
            reads = (review_events.decode(intent.read_text(encoding="utf-8")) if pending else
                     _moved_review_reads(path, row, prepared.read_times))
            move = _ReviewItemMove(row, separate.identity, work.identity, reads)
            before = "".join(lines)
            after = move.apply(path, before)
            writes = dict(prepared.destination_writes)
            if after != before:
                if not pending:
                    intent.parent.mkdir(parents=True, exist_ok=True)
                    write_text_atomic(intent, review_events.encode(reads), new_file_mode=0o600)
                    pending = True
                writes[path] = after.encode()
            removals = dict.fromkeys(prepared.source_removals)
            deletion_failure: ReviewStateRestoreFailed | None = None
            with _publish_review_files(writes, path):
                try:
                    with _publish_review_files(removals, path):
                        pass
                except ReviewStateRestoreFailed as error:
                    deletion_failure = error
            if deletion_failure is not None:
                raise deletion_failure
        if pending:
            warnings: list[str] = []
            _commit([path], f"{_owner(path)} move {row} to {work.identity}", move=move,
                    report_warning=warnings.append)
            if warnings:
                for warning in warnings:
                    _print_warning(warning)
            else:
                intent.unlink()
                sync_folder(intent.parent)


def _review_move_has_answer(cells: Mapping[str, str]) -> bool:
    verdict = _plain(cells.get("Verdict", ""))
    if verdict and verdict != WITHDRAWN:
        return True
    for event in review_events.decode(_plain(cells.get("Review log", ""))):
        if event.feedback_request_id.startswith(LIST_VERDICT_MARK):
            return True
        if (event.who.casefold() == "nate" or event.recorded_for_nate()) and (
                event.words.casefold().startswith(("answer:", "feedback:", "not works", "not fixed"))
                or lands(event.words)):
            return True
    return False


def _clear_item_link(path: Path, row: str, expected: str) -> str:
    """Clear the Item cell if it still contains the expected List number."""
    key = item_changes.row_key(path, row)
    if item_changes.moved():
        result = f"{key}: the Item cell is already empty"
        def clear(item: list_records.ListItem, key: str) -> list_records.ListItem:
            nonlocal result
            if key not in item.reviews:
                return item
            if item.id != expected:
                raise ChangeReviewError(f"{key}: the Review Item cell contains {item.id}, expected {expected}")
            result = f"{key}: cleared {expected}"
            return replace(item, reviews=tuple(link for link in item.reviews if link != key))
        item_changes.edit_change(path, row, clear)
        return result
    with _list_lock(path):
        if path.is_symlink() or not path.is_file():
            raise ChangeReviewError(f"{path}: expected a regular review table")
        original = path.read_bytes().decode()
        lines = original.splitlines(keepends=True)
        matches: list[dict[str, str]] = []
        for section in (SECTION, REVIEWED):
            if not any(line.strip() == section for line in lines):
                continue
            columns, _, _ = _table(path, lines, section)
            if columns.count(ITEM) > 1:
                raise ChangeReviewError(f"{path}: `{section}` has more than one Item column")
            matches.extend(fields for fields in _review_table(path, lines, section) if fields["#"] == row)
        if not matches:
            raise RowNotListed(f"{key}: the review row is missing")
        if len(matches) != 1:
            raise ChangeReviewError(f"{key}: repeated review row ID")
        fields, = matches
        current = fields.get(ITEM, "")
        if not current:
            return f"{key}: the Item cell is already empty"
        if current != expected:
            raise ChangeReviewError(f"{key}: the Review Item cell contains {current}, expected {expected}")
        _write_review_table(path, _backfill_review_text(path, original, {row: ""}))
    return f"{key}: cleared {expected}"


def set_row_kind(path: Path, row: str, kind: str, production: Path) -> str:
    """Classify by whether the change alters something the user runs or sees."""
    if kind not in REVIEW_KINDS:
        raise ChangeReviewError("--kind must be 'See in action' or 'Read only'")

    def write(lines: list[str]) -> str:
        _add_column(path, lines, SECTION, KIND)
        columns, index = _to_review(path, lines, row)
        cells = dict(zip(columns, _table_cells(lines[index], columns)))
        written = _row(path, columns, {**cells, KIND: kind})
        lines[index] = written + "\n"
        return written

    return _edit(path, production, today(), write, lambda _: f"kind {row}", row=row)


def end_row_scratch(path: Path, row: str) -> list[str]:
    """End the scratch task and the try folder of `row`.

    Return the error lines and the kept try folder lines.
    A verdict ends the row either way: a row returned to its unit comes back as a new row.
    """
    from scripts.lib import scratch

    try:
        _ = scratch.end(item_changes.task(_owner(path), row))
        lines: list[str] = []
    except (conf.Unusable, scratch.ScratchError, OSError) as error:
        lines = [f"{SCRATCH_NOT_REMOVED} {error}"]
    return lines if item_changes.native(row) else lines + end_try_folder(path, row)


def end_try_folder(path: Path, row: str) -> list[str]:
    """Remove the try folder `try-<row>` of the row's Producer; return one line for each kept folder or error.

    An empty Producer cell names the list's showrunner, and only a filled cell reads staff.
    """
    from scripts.worktree import worktrees

    local = row.rpartition("/")[2]
    try:
        found = next((item for item in review_rows(path) if item["#"] == local), None)
        identity = found.get(PRODUCER, "").strip() if found is not None else ""
        team = _owner(path)
        if identity:
            producer = change_routing.producer_row(staff.snapshot(), staff.StaffId(identity))
            if isinstance(producer, change_routing.UnroutedChange):
                return [f"{TRY_FOLDER_NOT_CHECKED} {producer.note}"]
            team = producer.name
        return worktrees.remove_named(team, f"try-{local}")
    except Exception as error:
        first_line = str(error).partition("\n")[0]
        return [f"{TRY_FOLDER_NOT_CHECKED} {first_line}"]


class VerdictDurabilityUnconfirmed(RuntimeError):
    """The visible verdict needs a directory sync or its linked List write."""

    def __init__(self, cleanup: PendingVerdictCleanup, reason: str) -> None:
        super().__init__(f"{cleanup.path} {cleanup.row}: {reason}")
        self.cleanup: PendingVerdictCleanup = cleanup


@dataclass(frozen=True)
class NoVerdictCleanup:
    """The verdict has no scratch cleanup left."""


NO_VERDICT_CLEANUP = NoVerdictCleanup()
VERDICT_CLEANUP_PREFIX = ".review-link-scratch-"


@dataclass(frozen=True)
class WaitSupersessionDestination:
    """The production and log selected before a verdict replaces a wait."""

    owner: staff.StaffId
    document: ProductionDocument

    def fields(self) -> dict[str, str]:
        doc = self.document
        return {'owner':self.owner, 'doc':str(doc.doc), 'name':doc.name, 'merge_branch':doc.merge_branch,
                'checkout':str(doc.checkout), 'log':str(doc.log), 'zone':str(doc.zone)}

    @classmethod
    def from_fields(cls, fields: dict[str, str]) -> WaitSupersessionDestination:
        return cls(staff.StaffId(fields['owner']), ProductionDocument(
            Path(fields['doc']), fields['name'], fields['merge_branch'], Path(fields['checkout']),
            Path(fields['log']), ZoneInfo(fields['zone'])))


@dataclass(frozen=True)
class NoSavedWaitLogDestination:
    """The intent has no saved destination, including intents from older versions."""


NO_SAVED_WAIT_LOG_DESTINATION = NoSavedWaitLogDestination()


@dataclass(frozen=True)
class LinkedVerdictTarget:
    keeper: staff.StaffId
    item: str
    attempt: str
    validation_attempt: str = ''
    fault_words: str = ''
    who: str = 'nate'

    def apply_fault(self, path: Path, row: str) -> None:
        key = item_changes.row_key(path, row)
        _list_items_api().apply_linked_change_fault(self.keeper, self.item, key, self.attempt, self.fault_words)


class VerdictWork(StrEnum):
    CLOSEOUT = "closeout"
    SCRATCH = "scratch"
    COMMIT = "commit"
    COMMIT_AND_SCRATCH = "commit_and_scratch"


# A List close can save Works outside the HTTP request handler.
_commit_lock = threading.Lock()
_verdict_commits: set[Path] = set()


def deferred_verdict_commits(root: Path) -> tuple[Path, ...]:
    with _commit_lock:
        return tuple(intent for intent in _verdict_commits if intent.parent == root)


def retry_verdict_commits(root: Path, *, stopping: Callable[[], bool]) -> None:
    """Retry Git alone. The scratch lock protects the remaining work in each intent."""
    for intent in deferred_verdict_commits(root):
        if stopping():
            return
        try:
            with file_lock.exclusive(root/'.review-link-scratch.lock'), review_delivery_lock(root):
                if intent.exists():
                    cleanup = PendingVerdictCleanup.load(intent)
                    with nullcontext() if item_changes.moved() else _list_lock(cleanup.path):
                        cleanup.retry_commit()
                else:
                    with _commit_lock:
                        _verdict_commits.discard(intent)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ChangeReviewError) as error:
            _print_warning(f"Verdict commit retry failed for {intent}: {error}")


@dataclass(frozen=True)
class PendingVerdictCleanup:
    """Remove the saved row's scratch folders after the response."""

    path: Path
    row: str
    intent: Path
    verdict: str = ''
    feature_review: str = ''
    superseded_wait: str = ''
    wait_log: WaitSupersessionDestination | NoSavedWaitLogDestination = NO_SAVED_WAIT_LOG_DESTINATION
    list_target: LinkedVerdictTarget | None = None
    work: VerdictWork = VerdictWork.CLOSEOUT

    @classmethod
    def for_row(cls, root: Path, path: Path, row: str) -> PendingVerdictCleanup:
        name = change_routing.delivery_name(path.resolve(), row)
        return cls(path, row, root / name.replace('.review-link-delivery-', VERDICT_CLEANUP_PREFIX, 1))

    @classmethod
    def load(cls, intent: Path, expected_directory: Path | None = None) -> PendingVerdictCleanup:
        """Read the exact list, row and verdict from a private cleanup record."""
        with os.fdopen(os.open(intent, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding='utf-8') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ChangeReviewError(f"{intent}: scratch cleanup record must be private")
            fields = cast(dict[str, object], json.load(source))
        path = Path(cast(str, fields['list']))
        row = _row_id('row', cast(str, fields['row']))
        if path != review_list_source(path) or (expected_directory is not None and path.parent != expected_directory):
            raise ChangeReviewError(f"{intent}: invalid scratch cleanup source")
        cleanup = replace(cls.for_row(intent.parent, path, row),
                          work=VerdictWork(fields.get('work', VerdictWork.CLOSEOUT)),
                          verdict=_words('verdict', cast(str, fields['verdict'])),
                          feature_review=cast(str, fields.get('feature_review', '')),
                          superseded_wait=cast(str, fields.get('superseded_wait', '')))
        if cleanup.intent != intent:
            raise ChangeReviewError(f"{intent}: invalid scratch cleanup source")
        if 'wait_log' in fields:
            cleanup = replace(cleanup, wait_log=WaitSupersessionDestination.from_fields(
                cast(dict[str, str], fields['wait_log'])))
        if fields.get('supersedes_wait') is True and not cleanup.superseded_wait:
            from scripts.review_links import review_events
            for saved in review_snapshot(path).reviewed:
                if saved['#'] == row and saved['Verdict'] == cleanup.verdict:
                    events = review_events.decode(saved.get('Review log', ''))
                    reason = next((event.words for event in reversed(events)
                                   if event.words.startswith('Review ')
                                   and event.words.endswith(' before the answer arrived.')), '')
                    cleanup = replace(cleanup, superseded_wait=reason)
                    break
        if 'list_target' in fields:
            target = cast(dict[str, str], fields['list_target'])
            cleanup = replace(cleanup, list_target=LinkedVerdictTarget(
                staff.StaffId(target['keeper']), target['item'], target['attempt'],
                target.get('validation_attempt', ''), target.get('fault_words', cleanup.verdict.partition(': ')[2])))
        return cleanup

    def sync(self) -> None:
        if item_changes.moved():
            return
        try:
            sync_folder(self.path.parent)
        except OSError as error:
            raise VerdictDurabilityUnconfirmed(self, f'directory sync failed: {error}') from error

    def confirm_durability(self) -> None:
        """Confirm the visible verdict before recovery performs its closeout."""
        self.sync()
        self.retry_commit()

    def retry_commit(self) -> None:
        warnings: list[str] = []
        if not item_changes.moved():
            _commit([self.path], f'{_owner(self.path)} verdict {self.row}', report_warning=warnings.append)
        if warnings:
            with _commit_lock:
                first = self.intent not in _verdict_commits
                _verdict_commits.add(self.intent)
            # The timed retry runs every few seconds. Report a busy lock once.
            if first:
                _print_warning(warnings[0])
            return
        if self.work is VerdictWork.COMMIT:
            self.intent.unlink(missing_ok=True)
        elif self.work is VerdictWork.COMMIT_AND_SCRATCH:
            replace(self, work=VerdictWork.SCRATCH).save()
        with _commit_lock:
            _verdict_commits.discard(self.intent)

    def save(self) -> None:
        fields: dict[str, object] = {
            'list':str(self.path.resolve()), 'row':self.row, 'verdict':self.verdict,
            'feature_review':self.feature_review, 'superseded_wait':self.superseded_wait}
        if self.work is not VerdictWork.CLOSEOUT:
            fields['work'] = self.work
        if isinstance(self.wait_log, WaitSupersessionDestination):
            fields['wait_log'] = self.wait_log.fields()
        if self.list_target is not None:
            fields['list_target'] = {'keeper': self.list_target.keeper, 'item': self.list_target.item,
                                     'attempt': self.list_target.attempt,
                                     'validation_attempt': self.list_target.validation_attempt,
                                     'fault_words': self.list_target.fault_words}
        write_text_atomic(self.intent, json.dumps(fields)+'\n', new_file_mode=0o600)

    def finish(self, closeout: Callable[[PendingVerdictCleanup], None]) -> list[str]:
        try:
            with file_lock.exclusive(self.intent.parent/'.review-link-scratch.lock'):
                if not self.intent.exists():
                    return []
                current = self.load(self.intent, self.path.parent.resolve())
                if current.work is VerdictWork.COMMIT:
                    return []
                if current.work is VerdictWork.CLOSEOUT:
                    closeout(current)
                lines = end_row_scratch(self.path, self.row)
                scratch = any(line.startswith(RETRY_PREFIXES) for line in lines)
                with _commit_lock:
                    pending = self.intent in _verdict_commits
                if pending:
                    replace(current, work=VerdictWork.COMMIT_AND_SCRATCH if scratch else VerdictWork.COMMIT).save()
                elif scratch:
                    replace(current, work=VerdictWork.SCRATCH).save()
                else:
                    self.intent.unlink(missing_ok=True)
                return lines
        except Exception as error:
            return [f"{self.path} {self.row}: the verdict is saved. Verdict follow-up failed: {error}"]


@dataclass(frozen=True)
class VerdictSaved:
    """The output lines for a saved or repeated verdict."""

    lines: list[str]
    warnings: list[str] = field(default_factory=list)
    cleanup: PendingVerdictCleanup | NoVerdictCleanup = NoVerdictCleanup()


@dataclass(frozen=True)
class VerdictRefused:
    """The output lines and refusal for a conflicting verdict."""

    lines: list[str]
    reason: str
    warnings: list[str] = field(default_factory=list)


def _require_verdict_exchange(slots: delivery_state.DeliverySlots, verdict: str, validation_id: str) -> None:
    """Apply the same exchange checks to a single verdict and a batch verdict."""
    try:
        if isinstance(slots.question, delivery_state.OpenQuestion) and not slots.validation_requested:
            _ = delivery_state.question_exchange_for_reply(slots.question, '', verdict)
        if validation_id or slots.validation_requested:
            delivery_state.require_exchange_id(
                slots.validation if isinstance(slots.validation, delivery_state.NoDelivery) else slots.validation.attempt,
                validation_id)
    except delivery_state.StaleQuestionExchange as error:
        raise ChangeReviewError(str(error)) from error


def _validation_fault_event(production: Path, verdict: str) -> review_events.ReviewLog:
    owner = unit_lookup.doc_owner(production, staff.snapshot()).name
    return review_events.ReviewLog(datetime.now(user_zone()), owner, VALIDATION_FAULT_PREFIX + verdict)


@contextmanager
def clear_change_later(path: Path, row: str) -> Generator[None, None, None]:
    """Clear the Later time before publishing the change state."""
    with review_later.cleared(item_changes.row_key(path, row)):
        yield


COMPLETED_VALIDATION = 'completed_validation'


def _cleared_validation(delivery: Path, slots: delivery_state.DeliverySlots, *, linked: bool,
                        completed_attempt: str = '') -> str:
    fields = {} if item_changes.moved() and not delivery.exists() else delivery_state.read_fields(delivery)
    if item_changes.moved() and not isinstance(slots.validation, delivery_state.NoDelivery):
        completed_attempt = slots.validation.attempt
    # A null slot prevents older fields from restoring the completed validation.
    fields["validation"] = None
    if completed_attempt:
        fields[COMPLETED_VALIDATION] = completed_attempt
    else:
        _ = fields.pop(COMPLETED_VALIDATION, None)
    if not linked and isinstance(slots.question, delivery_state.OpenQuestion):
        fields["question"] = None
    return json.dumps(fields)+"\n"


def _verdict_slots(path: Path, row: str, delivery: Path) -> delivery_state.DeliverySlots:
    """Read the validation under the destination lock. Keep other delivery slots."""
    slots = change_routing.delivery_slots(delivery)
    if not item_changes.moved():
        return slots
    key = item_changes.row_key(path, row)
    index = item_changes.index()
    identity = index.holders.get(key)
    if not identity:
        raise RowNotListed(f"{row} is not on the change review list")
    details = cast(new_records.ChangeDetails, index.items[identity].item.record_details[key])
    pending = item_changes.pending_validation(details)
    validation = (delivery_state.ValidationRequested(pending.get("attempt", ""), pending.get("feedback", ""))
                  if pending else delivery_state.NoDelivery())
    return replace(slots, validation=validation)


@dataclass(frozen=True)
class SavedValidationResult(VerdictAlreadyRecorded):
    clear_delivery: bool


def _validation_result_day(details: new_records.ChangeDetails, attempt: new_records.ChangeValidation,
                           events: tuple[review_events.ReviewLog, ...]) -> str:
    """Use the request ID first. A page verdict can have a separate ID."""
    identity = attempt.get("attempt", "")
    words = attempt.get("result", "")
    for event in reversed(events):
        if (event.feedback_request_id == LIST_VERDICT_MARK + identity
                or event.feedback_request_id == identity and event.words.startswith(VALIDATION_FAULT_PREFIX)):
            return event.time.date().isoformat()

    request = next((i for i, event in enumerate(events) if event.feedback_request_id == identity), None)
    if request is not None:
        interval = events[request + 1:]
    else:
        try:
            start = datetime.fromisoformat(attempt.get("handed_at", ""))
            interval = tuple(event for event in events if event.time >= start)
        except (TypeError, ValueError):
            interval = ()
    for event in interval:
        if _is_linked_verdict(event):
            if event.words == words:
                return event.time.date().isoformat()
        elif event.words.startswith(WITHDRAWAL_PREFIX) or event.words.partition(": ")[0] == "validate":
            break

    saved = list(details.get("earlier_verdicts", []))
    if current := details.get("verdict"):
        saved.append(current)
    dates = [entry["date"] for entry in saved if entry["words"] == words]
    return dates[0] if len(dates) == 1 and dates[0] else "date unavailable"


def _saved_validation_retry(delivery: Path, slots: delivery_state.DeliverySlots, validation_id: str,
                            path: Path, row: str, verdict: str, *, lines: list[str] | None = None
                            ) -> VerdictAlreadyRecorded | VerdictConflict | None:
    """Read the result of this attempt even if another check has started."""
    if not validation_id or (slots.validation_requested and not item_changes.moved()):
        return None
    if item_changes.moved():
        key = item_changes.row_key(path, row)
        index = item_changes.index()
        item = index.items[index.holders[key]].item
        details = cast(new_records.ChangeDetails, item.record_details[key])
        attempt = item_changes.validation_attempt(details, validation_id)
        if not attempt or attempt.get("completed_validation") != validation_id:
            return None
        if not (result := attempt.get("result")):
            return None
        cells = item_changes.cells(item, key)
        day = _validation_result_day(details, attempt, review_events.decode(cells["Review log"]))
        if result != verdict:
            return VerdictConflict(result, day)
        clear_delivery = False
        if attempt is details.get("validation") and delivery.exists():
            fields = delivery_state.read_fields(delivery)
            pending = delivery_state.decode_validation(fields.get("validation"))
            newer = isinstance(pending, delivery_state.DeliveryIntent) and pending.attempt != validation_id
            clear_delivery = not newer and fields.get(COMPLETED_VALIDATION) != validation_id
        return SavedValidationResult(result, day, row_merge(cells), clear_delivery)
    try:
        completed = delivery_state.read_fields(delivery).get(COMPLETED_VALIDATION)
    except (OSError, ValueError):
        return None
    if completed != validation_id:
        return None
    if lines is None:
        lines = read(path).splitlines(keepends=True)
    for _, _, cells in _row_locations(path, lines, row, (REVIEWED,)):
        saved, day = _plain(cells.get('Verdict', '')), _plain(cells.get('Date', ''))
        if lands(saved):
            if saved == verdict:
                return VerdictAlreadyRecorded(saved, day, row_merge(cells))
            return VerdictConflict(saved, day)
    return None


def _validation_fault_output(shown: str) -> list[str]:
    return [f"{shown}: the check found a problem. The change returned to Open."]


@item_changes.session
def save_verdict(path: Path, row: str, verdict: str, production: Path, *, validation_id: str = '',
                 cleanup: PendingVerdictCleanup | NoVerdictCleanup = NO_VERDICT_CLEANUP,
                 superseded: str = '', file_linked_report: bool = False) -> VerdictSaved | VerdictRefused:
    """Check the exchange and save the verdict under the same delivery lock."""
    verdict = _words("verdict", verdict)
    local_row = row if item_changes.native(row) else _row_id("row", row.rpartition("/")[2])
    shown = row_display_id(path, local_row)
    warnings: list[str] = []
    root = change_routing.review_root()
    root.mkdir(parents=True, exist_ok=True)
    delivery = change_routing.delivery_path(root, path, local_row)
    with (review_delivery_lock(root), image_reference_lock() if item_changes.moved() else nullcontext(),
          record_store.list_destination_lock() if item_changes.moved() else nullcontext()):
        if item_changes.moved():
            key = item_changes.row_key(path, local_row)
            current = item_changes.index()
            holder = current.holders.get(key)
            if holder:
                with item_changes.locked_items((holder,)) as locked:
                    if key in locked[holder].record_details:
                        current.update(replace(current.items[holder], item=locked[holder]))
                    else:
                        item_changes.drop_index()
        slots = _verdict_slots(path, local_row, delivery)
        retry = _saved_validation_retry(delivery, slots, validation_id, path, local_row, verdict)
        if isinstance(retry, SavedValidationResult):
            if retry.clear_delivery:
                with clear_change_later(path, local_row):
                    write_text_atomic(delivery, _cleared_validation(delivery, slots, linked=True, completed_attempt=validation_id))
            if not lands(retry.verdict):
                return VerdictSaved(_validation_fault_output(shown))
        if retry is not None:
            return _verdict_output(path, local_row, shown, verdict, retry, warnings, cleanup=cleanup,
                                   validation_retry=item_changes.moved())
        if isinstance(cleanup, PendingVerdictCleanup) and (superseded or cleanup.list_target is not None):
            slots = replace(slots, validation=delivery_state.NoDelivery(), question=delivery_state.NoQuestion())
        try:
            _require_verdict_exchange(slots, verdict, validation_id)
        except ChangeReviewError as error:
            return VerdictRefused([], str(error))
        checking = (next((record for record in review_rows(path) if record["#"] == local_row), None)
                    if slots.validation_requested else None)
        linked = checking is not None and bool(checking.get(ITEM))
        if checking is not None and not checking.get("Verdict") and not lands(verdict):
            cleared = _cleared_validation(delivery, slots, linked=linked)
            event = _validation_fault_event(production, verdict)
            if item_changes.moved():
                event = replace(event, feedback_request_id=LIST_VERDICT_MARK + validation_id)

                def save_fault(item: list_records.ListItem, key: str) -> list_records.ListItem:
                    changed, _ = _item_write(path, key, item, lambda lines: _append_review_log(path, lines, local_row, event))
                    return item_changes.finish_validation(changed, key, validation_id, verdict)

                item_changes.edit_change(path, local_row, save_fault)
                with clear_change_later(path, local_row):
                    write_text_atomic(delivery, cleared)
                return VerdictSaved(_validation_fault_output(shown), warnings)
            _edit(path, production, event.time.date(), lambda lines: _append_review_log(path, lines, local_row, event),
                  lambda _: f"review {local_row}", report_warning=warnings.append, row=local_row)
            with clear_change_later(path, local_row):
                write_text_atomic(delivery, cleared)
            return VerdictSaved(_validation_fault_output(shown), warnings)
        def publish(target: Path, text: str) -> None:
            assert isinstance(cleanup, PendingVerdictCleanup)
            mode = stat.S_IMODE(target.stat().st_mode)
            with prepared_replacement(target, text, mode=mode) as temporary:
                os.replace(temporary, target)
                try:
                    cleanup.sync()
                except VerdictDurabilityUnconfirmed:
                    cleanup.sync()

        if isinstance(cleanup, PendingVerdictCleanup) and cleanup.list_target is not None:
            day = today()
            target = cleanup.list_target
            result = _edit(path, production, day,
                           lambda lines: _write_linked_verdict(path, lines, local_row, verdict, day, target.attempt, target.who),
                           lambda _: f'verdict {local_row}', publish=publish, row=local_row,
                           report_warning=warnings.append, validation=(target.validation_attempt, verdict))
        elif isinstance(cleanup, NoVerdictCleanup):
            result = record_verdict(path, local_row, verdict, today(), production, report_warning=warnings.append,
                                    file_linked_report=file_linked_report, validation_id=validation_id)
        else:
            result = record_verdict(path, local_row, verdict, today(), production, report_warning=warnings.append,
                                    publish=publish, superseded=superseded, file_linked_report=file_linked_report,
                                    validation_id=validation_id)
        if not isinstance(result, VerdictConflict) and any(isinstance(w, ListCommitDeferred) for w in warnings):
            pending = cleanup
            if isinstance(pending, NoVerdictCleanup):
                pending = replace(PendingVerdictCleanup.for_row(root, path, local_row),
                                  verdict=verdict, work=VerdictWork.COMMIT)
                if not pending.intent.exists():
                    pending.save()
            with _commit_lock:
                _verdict_commits.add(pending.intent)
        if (linked or validation_id and item_changes.moved()) and not isinstance(result, VerdictConflict):
            with clear_change_later(path, local_row):
                write_text_atomic(delivery, _cleared_validation(delivery, slots, linked=True,
                                                               completed_attempt=validation_id if lands(verdict) else ''))
    return _verdict_output(path, local_row, shown, verdict, result, warnings, cleanup=cleanup)


def with_close_verdicts(item: list_records.ListItem, closer: str) -> list_records.ListItem:
    """Give each open change of a closing item Works from the closer. The caller saves the item one time."""
    verdict = ChangeVerdictKind.WORKS.value
    for key in item.reviews:
        try:
            row = item_changes.cells(item, key)
            if not row or _withdrawn(row) or current_verdict(row).kind is not ChangeVerdictKind.NONE:
                continue
            check = item_changes.pending_validation(cast(new_records.ChangeDetails, item.record_details[key]))
            attempt = check.get("attempt", "") if check else ""
            # The attempt of an open check also names its verdict event and its result.
            write = partial(_write_linked_verdict, item_changes.listing(item, key), row=row["#"], verdict=verdict,
                            day=today(), attempt=attempt or uuid4().hex, who=closer)
            changed, _ = _item_write(item_changes.listing(item, key), key, item, write)
            item = item_changes.finish_validation(changed, key, attempt, verdict)
        except Exception as error:  # An old row can hold any value. The close must continue.
            _print_warning(f"{item.id} closes. Could not save Works for {key}: {type(error).__name__}: {error}")
    return item


@item_changes.session
def finish_close_verdicts(keeper: staff.StaffId, before: list_records.ListItem, item: list_records.ListItem) -> None:
    """End the check and the scratch folders of each change that got its verdict from this close."""
    for key in item.reviews:
        try:
            details = cast(new_records.ChangeDetails, item.record_details.get(key, {}))
            earlier = cast(new_records.ChangeDetails, before.record_details.get(key, {}))
            verdict = details.get("verdict")
            if not verdict or verdict == earlier.get("verdict"):
                continue
            path, number = item_changes.listing(item, key), item_changes.cells(item, key)["#"]
            check = item_changes.pending_validation(earlier)
            attempt = check.get("attempt", "") if check else ""
            root = change_routing.review_root()
            root.mkdir(parents=True, exist_ok=True)
            cleanup = replace(PendingVerdictCleanup.for_row(root, path, number), verdict=verdict["words"])
            # With a target, a recovery also clears the check. Other changes have only scratch folders.
            cleanup = (replace(cleanup, list_target=LinkedVerdictTarget(keeper, item.id, attempt, attempt)) if attempt
                       else replace(cleanup, work=VerdictWork.SCRATCH))
            with review_delivery_lock(root):
                # The change can be open again, or on a different item. An earlier cleanup takes time, so read it now.
                item_changes.drop_index()
                held = item_changes.holder(key)
                if (isinstance(held, item_changes.NoChangeHolder) or held.item.id != item.id
                        or cast(new_records.ChangeDetails, held.item.record_details[key]).get("verdict") != verdict):
                    continue
                cleanup.save()
                if attempt:
                    _clear_closed_check(root, path, number, attempt, verdict["words"])
            for warning in cleanup.finish(lambda _: None):
                _print_warning(warning)
        except Exception as error:
            _print_warning(f"{item.id} closed. Works is saved for {key}. The cleanup failed: {type(error).__name__}: {error}")


def _clear_closed_check(root: Path, path: Path, number: str, attempt: str, verdict: str) -> None:
    """Clear the delivery and the Later time of a check that a close completed. Keep those of a newer check."""
    delivery = change_routing.delivery_path(root, path, number)
    slots = _verdict_slots(path, number, delivery)
    saved = _saved_validation_retry(delivery, slots, attempt, path, number, verdict)
    if slots.validation_requested or not isinstance(saved, SavedValidationResult):
        return
    with clear_change_later(path, number):
        if saved.clear_delivery:
            write_text_atomic(delivery, _cleared_validation(delivery, slots, linked=True, completed_attempt=attempt))


def record_close_verdicts(keeper: staff.StaffId, identity: str, reviews: Sequence[str], closer: str) -> None:
    """Record Works from the closer in the change tables after the List saves a close.

    An item that holds its changes gets the verdicts from `with_close_verdicts` in the write of the close.
    """
    for key in reviews:
        try:
            parts = split_row_key(key)
            if parts is None:
                continue
            owner, number = parts
            path = list_file(owner)
            if not path.parent.is_dir():
                continue
            root = change_routing.review_root()
            root.mkdir(parents=True, exist_ok=True)
            with review_delivery_lock(root), _list_lock(path):
                target = resolve_row(number, review_list=path)
                path, number = target.path, target.row
                snapshot = review_snapshot(path, include_reviewed=False)
                row = next((entry for entry in snapshot.pending if entry["#"] == number), None)
                if (row is None or row.get(ITEM) != identity or _withdrawn(row)
                        or current_verdict(row).kind is not ChangeVerdictKind.NONE):
                    continue
                routing = _routing_from_snapshots({path: snapshot})
                production = routing.owner_and_production(path, row).production
                if isinstance(production, change_routing.UnavailableProduction):
                    raise ChangeReviewError(production.reason)
                delivery = change_routing.delivery_path(root, path, number)
                slots = change_routing.delivery_slots(delivery, strict=True)
                validation = slots.validation
                attempt = "" if isinstance(validation, delivery_state.NoDelivery) else validation.attempt
                verdict = ChangeVerdictKind.WORKS.value
                cleanup = replace(PendingVerdictCleanup.for_row(root, path, number), verdict=verdict,
                                  list_target=LinkedVerdictTarget(keeper, identity, uuid4().hex, attempt, who=closer))
                cleanup.save()
                result = save_verdict(path, number, verdict, production, cleanup=cleanup)
                if isinstance(result, VerdictRefused):
                    cleanup.intent.unlink(missing_ok=True)
                    raise ChangeReviewError(result.reason)
                if slots.validation_requested:
                    with clear_change_later(path, number):
                        write_text_atomic(delivery, _cleared_validation(delivery, slots, linked=True))
            for warning in (*result.warnings, *cleanup.finish(lambda _: None)):
                _print_warning(warning)
        except Exception as error:
            _print_warning(f"{identity} closed. Could not confirm Works for {key}: {type(error).__name__}: {error}")


def _verdict_output(path: Path, local_row: str, shown: str, verdict: str,
                    result: VerdictRecorded | VerdictAlreadyRecorded | VerdictConflict,
                    warnings: list[str], *,
                    cleanup: PendingVerdictCleanup | NoVerdictCleanup = NO_VERDICT_CLEANUP,
                    validation_retry: bool = False) -> VerdictSaved | VerdictRefused:
    """Make verdict output and end the row's scratch folders after its write."""
    lines: list[str] = []
    if isinstance(result, VerdictConflict):
        reason = (f'change review: {shown} has the verdict "{result.recorded}" from {result.day}; '
                  + 'this verdict is not recorded')
        return VerdictRefused([] if validation_retry else end_row_scratch(path, local_row), reason, warnings)
    if isinstance(result, VerdictAlreadyRecorded):
        lines.append(f"{shown} already has this verdict ({result.day}); the list is unchanged")
    merged = result.merged.text if isinstance(result.merged, RecordedMerge) else "not recorded"
    lines.append(f"{shown} landed" if lands(verdict) else f"{shown} returns to its unit (merged {merged})")
    if validation_retry:
        return VerdictSaved(lines, warnings)
    if isinstance(cleanup, PendingVerdictCleanup):
        return VerdictSaved(lines, warnings, cleanup)
    try:
        lines.extend(end_row_scratch(path, local_row))
    except Exception as error:
        warnings.append(f"{path} {local_row}: the verdict is saved. Scratch cleanup failed: {error}")
    return VerdictSaved(lines, warnings)


def hold_for_row(path: Path, row: str, folders: list[str]) -> list[str]:
    """Hold each folder the user checks `row` in until the row's verdict; return one line per folder."""
    from scripts.lib import scratch

    lines: list[str] = []
    for folder in folders:
        try:
            task = scratch.hold(Path(folder).expanduser(), item_changes.task(_owner(path), row), f"change review {row}")
        except (scratch.ScratchError, OSError) as error:
            lines.append(f"not held: {error}")
            continue
        lines.append(f"held {folder} for {task}")
    return lines


def production_doc(production: str, *, record: staff.StaffSnapshot | None = None) -> Path:
    """The production doc given; without one, the calling showrunner's."""

    if production:
        row = showrunners.owner_for(production, record)
        if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)):
            return row.doc.path
        raise ChangeReviewError(f"{row.name}: no production document")
    found = showrunners.production_of(staff.runtime_id(), record=record)
    if found is None:
        raise ChangeReviewError("this session is no production's showrunner; pass --production <name>")
    return found


def showrunner_of(doc: Path, *,
                  record: staff.StaffSnapshot | None = None) -> str:
    """Read the staff name of the root showrunner."""

    record = staff.snapshot() if record is None else record
    row = unit_lookup.doc_owner(doc, record)
    return showrunner_tree.root_of(row.name, record=record)


def production_list(production: str, *, record: staff.StaffSnapshot | None = None,
                    sources: list[Path] | None = None) -> Path:
    """Return the review list for the staff name, or for the calling showrunner when the name is empty."""
    doc = production_doc(production, record=record)
    path = list_path(doc, record=record) if sources is None else list_path(doc, record=record, sources=sources)
    if path is None:
        raise ChangeReviewError(f"{doc} has no `{LIST_HEADER}` line")
    return path


def _words(name: str, value: str) -> str:
    """One line of words for a cell; empty or several lines is refused."""
    if not value.strip() or "\n" in value or "\r" in value:
        raise ChangeReviewError(f"--{name} needs one line of words")
    return value.strip()


@dataclass(frozen=True)
class KnownMergeProducer:
    """The unit identity supplied by the checkpoint request for one merge."""

    merge: str
    producer: staff.StaffId


def record_merge_producer(known: KnownMergeProducer) -> None:
    """Store the producer supplied by the request when its merge is made."""
    path = unit_runs.history_root() / "merge_producers" / f"{known.merge}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps({"producer": known.producer}) + "\n")


def merge_producer(merge: str) -> staff.StaffId | UnknownProducer:
    """Read the producer recorded when this merge was made."""
    path = unit_runs.history_root() / "merge_producers" / f"{merge}.json"
    if not path.exists():
        return UNKNOWN_PRODUCER
    saved = cast(dict[str, str], json.loads(path.read_text(encoding="utf-8")))
    return staff.StaffId(saved["producer"])


@dataclass(frozen=True)
class ReadinessScan:
    """Scan published merges for changes that need no further step."""


@dataclass(frozen=True)
class CompletedStep:
    merged: str
    step: str


@dataclass(frozen=True)
class AddBeforePush:
    """List 2607: add the change of each named merge to its item before main moves; a failure stops the push.

    The unit lines of a merge fill its entries. fills names (merge, item, commit) for a merge that main already
    has: only the unit line of that commit fills the entry of that item (add-entries).
    """

    merges: tuple[str, ...]
    fills: tuple[tuple[str, str, str], ...] = ()


_READINESS_SCAN = ReadinessScan()


def _scan_record(production: Path, merge_branch: str, suffix: str) -> Path:
    """The record file of the readiness scans of one production and merge branch."""
    key = sha256(f"{production.expanduser().resolve()}\0{merge_branch}".encode()).hexdigest()
    return change_routing.review_root() / ".change-review-scanned" / f"{key}{suffix}"


class _ImageRefusals:
    """The image refusals that a readiness scan reported, so that a later scan does not report them again.

    A merge with a refused image still waits: when its image comes back, a later scan writes its row.
    A rehearsal reads the record and does not write to it.
    """

    def __init__(self, production: Path, merge_branch: str, *, keep: bool) -> None:
        self.path: Path = _scan_record(production, merge_branch, ".image-refusals.txt")
        self.keep: bool = keep
        try:
            self.reported: set[str] = set(self.path.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            self.reported = set()

    def first(self, checkpoint: str, image: str) -> bool:
        """Record the refusal of the image of a checkpoint; False when a scan reported it before."""
        entry = f"{checkpoint}\t{image}"
        if entry in self.reported:
            return False
        self.reported.add(entry)
        if self.keep:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as saved:
                _ = saved.write(f"{entry}\n")
        return True


class _ScannedMerges:
    """List 2607: the merges whose rows a readiness scan wrote in full, so a later scan reads only the others.

    A merge goes in the record only after a scan with no error commits its lists. Each list must hold a row of the
    merge, and each row with a named Item must have the link back from that item. A merge with nothing to write
    for this production goes in too. A merge that waits for its image or for a step, and a merge that is not on
    main yet, stay out. A later scan reads a recorded merge again when one of its lists lost its rows or a named
    Item lost its link. A lost line only makes a scan read that merge again.
    """

    def __init__(self, production: Path, merge_branch: str) -> None:
        self.path: Path = _scan_record(production, merge_branch, ".txt")
        self.done: dict[str, tuple[str, tuple[Path, ...]]] = {}
        self.finished: list[tuple[str, str, tuple[Path, ...]]] = []
        self._rows: dict[Path, dict[str, list[dict[str, str]]]] = {}
        self._links: dict[str, Collection[str]] | None = None
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        for line in text.splitlines():
            merge, short, *paths = line.split("\t")
            self.done[merge] = (short, tuple(map(Path, paths)))

    def _links_by_item(self) -> dict[str, Collection[str]]:
        """Read the review links of each List item once for each scan."""
        if self._links is None:
            records: Mapping[str, _BackfillListItem]
            try:
                if item_changes.moved():
                    self._links = {identity: row.item.reviews for identity, row in item_changes.index().items.items()}
                    return self._links
                records = _list_items_api().change_backfill_records().items
            except (ChangeReviewError, OSError, ValueError):
                # An unreadable List item leaves each merge unproven; the scan reads it and reports the item.
                records = {}
            self._links = {identity: row.reviews for identity, row in records.items()}
        return self._links

    def _rows_linked(self, path: Path, short: str) -> bool | None:
        """None when the list has no row of the merge; else whether each row with a named Item has its link.

        A row with no Item (a change with no List item, or a row from before item links) does not block the record.
        A row that a person withdrew needs no link: the withdrawal can take it off its item.
        """
        rows = self._by_merge(path).get(short[:SHORT], [])
        if not rows:
            return None
        links = self._links_by_item()
        return all(not (item := _plain(row.get(ITEM, ""))) or _answered(row) or item_changes.qualified(_owner(path), row["#"]) in links.get(item, ())
                   for row in rows)

    def _complete(self, short: str, paths: tuple[Path, ...]) -> bool:
        """Each list still holds the rows of the merge, each with its link."""
        return all(self._rows_linked(path, short) for path in paths)

    def _by_merge(self, path: Path) -> dict[str, list[dict[str, str]]]:
        """Read the list once and index its rows by the short hash of their merge."""
        if path not in self._rows:
            index: dict[str, list[dict[str, str]]] = {}
            try:
                rows = ([r for r in review_rows(path) if not _unlinked(r)] if item_changes.moved()
                        else _changes(path.read_text(encoding="utf-8")))
            except (OSError, UnicodeError):
                rows = []
            for row in rows:
                if (found := _HASH.search(row.get("Merged", ""))) is not None:
                    index.setdefault(found[0][:SHORT], []).append(row)
            self._rows[path] = index
        return self._rows[path]

    def skips(self, merge: str) -> bool:
        """A recorded merge whose rows are all still on its lists."""
        return merge in self.done and self._complete(*self.done[merge])

    def save(self, failed: Collection[Path]) -> int:
        """Append each finished merge whose lists committed and whose rows are complete; a short line is written whole.

        Return the count of merges added to the record.
        """
        self._rows.clear()
        self._links = None
        lines: list[str] = []
        for merge, short, paths in self.finished:
            if merge in self.done or any(path in failed for path in paths):
                continue
            # A list with no row of the merge had nothing to write for it: another row covers its changes.
            found = {path: self._rows_linked(path, short) for path in paths}
            if all(linked is not False for linked in found.values()):
                kept = [path for path, linked in found.items() if linked]
                lines.append(f"{merge}\t{short}" + "".join(f"\t{path}" for path in kept) + "\n")
        if lines:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as saved:
                _ = saved.write("".join(lines))
            # A later save of this scan skips the merges this save wrote.
            for line in lines:
                merge, short, *paths = line.rstrip("\n").split("\t")
                self.done[merge] = (short, tuple(map(Path, paths)))
        return len(lines)


@dataclass
class ScanLimit:
    """List 2607: the time after which a readiness scan starts no new merge, and the counts of the scan.

    The publisher runs under a deadline that kills it, and a killed scan saves no record. A scan that stops by
    itself commits its lists and saves its record, so the next scan reads only the merges this scan did not reach.
    """

    stop_at: float
    # The merges that this merge run published. The scan reads them first, and after the time limit too (astra P1-2).
    required: frozenset[str] = frozenset()
    read: int = 0
    recorded: int = 0
    left: int = 0
    # List 2467 rule 1: a fetch or item link failure of this scan. The publisher then exits nonzero.
    incomplete: list[str] = field(default_factory=list[str])
    # Called once, when the lists hold the merges of this run and the record has them; older merges come after.
    published: Callable[[], None] | None = None

    def over(self) -> bool:
        return time.monotonic() >= self.stop_at


def _publish_own_merges(commits: _ReadinessCommits, scanned: _ScannedMerges, limit: ScanLimit) -> None:
    """Commit and record the merges of this run before the scan reads older merges.

    The publisher can be killed at its deadline. After this step a kill loses only older merges, which the next
    merge run reads.
    """
    commits.commit()
    failed = {*commits.failures, *commits.unbound}
    limit.recorded += scanned.save(failed)
    if not failed and not limit.incomplete and limit.published is not None:
        limit.published()


class _Exclusions:
    """The foreign history to exclude for each merge: the commits each outside branch had before it imported the merge.

    One commit graph answers every merge of a scan. A rev-list for each merge and each outside branch took about
    50 s at 2500 merges, and with load the publication passed its 120-second deadline.
    The merges are one first-parent chain, oldest first, so a commit that has a merge also has each older merge.
    """

    def __init__(self, repo: Path, merges: Sequence[str], refs: Iterable[str]) -> None:
        self.index: dict[str, int] = {merge: index for index, merge in enumerate(merges)}
        # For each outside branch: its tip, its first-parent chain and the newest merge that each chain commit has.
        self.chains: dict[str, tuple[str, list[str], list[int]]] = {}
        tips = {ref: _git(repo, "rev-parse", ref).strip() for ref in sorted(set(refs))}
        if not merges or not tips:
            return
        base = [f"^{parent}" for parent in _git(repo, "rev-list", "--parents", "-n", "1", merges[0], "--").split()[1:2]]
        graph = _git(repo, "rev-list", "--topo-order", "--reverse", "--parents", *tips.values(), merges[-1], *base, "--")
        newest: dict[str, int] = {}
        for line in graph.splitlines():
            sha, *parents = line.split()
            newest[sha] = max(self.index.get(sha, -1), *(newest.get(parent, -1) for parent in parents))
        for ref, tip in tips.items():
            chain = _git(repo, "rev-list", "--first-parent", tip, "--").split()
            # The values do not grow along the chain; store them negated for bisect.
            self.chains[ref] = (tip, chain, [-newest.get(sha, -1) for sha in chain])

    def __call__(self, merge: str) -> list[str]:
        """Each outside branch that never imported merge, and each parent where a branch imported it."""
        position = self.index[merge]
        excluded: set[str] = set()
        for ref, (tip, chain, negated) in self.chains.items():
            count = bisect_right(negated, -position)
            if not count:
                if tip != merge:
                    excluded.add(ref)
            elif chain[count - 1] != merge and count < len(chain):
                excluded.add(chain[count])
        return sorted(excluded)


def _staff_descendant(row: staff.StaffRow, ancestor: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    """Test descent through the held staff parents."""
    seen: set[staff.StaffId] = set()
    parent = record.parent_of(row)
    while parent is not None and parent.id not in seen:
        if parent.id == ancestor.id:
            return True
        seen.add(parent.id)
        parent = record.parent_of(parent)
    return False


def _foreign_merges(repo: Path, refs: Mapping[Path, str], production: Path,
                    merge_branch: str, record: staff.StaffSnapshot) -> frozenset[str]:
    """Exclude descendant merges only when the scanning branch does not share them."""
    owner = unit_lookup.doc_owner(production, record)
    own_merges = set(_git(repo, "rev-list", "--first-parent", "--merges",
                          f"origin/{merge_branch}", "--").split())
    foreign: set[str] = set()
    for doc, ref in refs.items():
        merges = set(_git(repo, "rev-list", "--first-parent", "--merges",
                          f"--since={READY_FROM}T00:00:00Z", ref, "--").split())
        if _staff_descendant(unit_lookup.doc_owner(doc, record), owner, record):
            merges.difference_update(own_merges)
        foreign.update(merges)
    return frozenset(foreign)


@dataclass(frozen=True)
class WrittenReviewRow:
    list_path: Path
    markdown: str


class ReviewListWriteFailed(ChangeReviewError):
    """A list write failed after zero or more rows were saved."""

    def __init__(self, list_path: Path, rows: list[WrittenReviewRow], error: Exception) -> None:
        super().__init__(str(error))
        self.list_path: Path = list_path
        self.written_rows: tuple[WrittenReviewRow, ...] = tuple(rows)


class ReviewListDurabilityUnconfirmed(ReviewListWriteFailed):
    """The new rows are visible after the write, but the directory sync failed."""


def list_ready(repo: Path, production: Path, merge_branch: str, *,
               review_list: Path | None = None, record: staff.StaffSnapshot | None = None,
               selection: ReadinessScan | CompletedStep | AddBeforePush = _READINESS_SCAN,
               known_producer: KnownMergeProducer | UnknownProducer = UNKNOWN_PRODUCER) -> list[str]:
    """Return the Markdown for the rows written to the review lists."""
    return [row.markdown for row in list_ready_rows(repo, production, merge_branch, review_list=review_list,
                                                   record=record, selection=selection, known_producer=known_producer)]


@admitted
@item_changes.session
def list_ready_rows(repo: Path, production: Path, merge_branch: str, *,
                    review_list: Path | None = None, record: staff.StaffSnapshot | None = None,
                    selection: ReadinessScan | CompletedStep | AddBeforePush = _READINESS_SCAN,
                    known_producer: KnownMergeProducer | UnknownProducer = UNKNOWN_PRODUCER,
                    rehearsal: ListRehearsal | None = None, limit: ScanLimit | None = None) -> list[WrittenReviewRow]:
    """Add live changes on origin/main, or release one completed step of one merge.

    Try the vault lock once per list after the scan. Report each list that could not be committed.
    A rehearsal writes the same rows to its copies of the lists (List 2649).
    A limit applies only to a scan that keeps a record; without the record a stopped scan would lose its place.
    """
    commits = _ReadinessCommits()
    # A scan to the production's own lists reads only the merges whose rows are not all written (List 2607).
    scanned = (_ScannedMerges(production, merge_branch)
               if isinstance(selection, ReadinessScan) and review_list is None and rehearsal is None else None)
    try:
        # List 6000: each entry reads the whole List under its locks, so all entries of the scan share one read.
        with list_records.held_list_items():
            if isinstance(selection, AddBeforePush):
                # Read before the first lock. An error here comes back from the read under the locks.
                with suppress(ChangeReviewError, OSError, ValueError):
                    _ = _list_items_api().change_backfill_records()
            rows = _scan_ready_rows(repo, production, merge_branch, review_list, record, selection, known_producer,
                                    commits, rehearsal, scanned, limit if scanned is not None else None)
    finally:
        commits.commit()
        commits.report()
    if scanned is not None:
        recorded = scanned.save({*commits.failures, *commits.unbound})
        if limit is not None:
            limit.recorded += recorded
            limit.incomplete.extend(f"the item links of {path} were not saved" for path in sorted(commits.unbound))
    return rows


class _MergeFacts:
    """The parents, short hash and main state of each merge of a scan, read with one git call each.

    A git call for each merge took 31 s of a 42 s scan at 2584 merges, and with load the publication passed its
    120-second deadline. A scan of the merge branch reads "not on main" from one rev-list of that branch less main.
    """

    def __init__(self, repo: Path, merges: Sequence[str], merge_branch: str | None) -> None:
        self.repo: Path = repo
        self.parents: dict[str, list[str]] = {}
        self.short: dict[str, str] = {}
        if merges:
            for line in _git(repo, "log", "--no-walk=unsorted", f"--abbrev={SHORT}", "--format=%H %h %P",
                             *merges, "--").splitlines():
                sha, short, *parents = line.split()
                self.parents[sha] = parents
                self.short[sha] = short
        self.off_main: frozenset[str] | None = None
        if merge_branch is not None:
            self.off_main = frozenset(_git(repo, "rev-list", f"origin/{merge_branch}", "^origin/main", "--").split())

    def on_main(self, merge: str) -> bool:
        """A merge of the merge branch is on main unless the branch has it and main does not."""
        return on_main(self.repo, merge) if self.off_main is None else merge not in self.off_main


@contextmanager
def _ready_target(path: Path, record: staff.StaffSnapshot, *, derived: bool) -> Generator[Path]:
    """Find the same owner's moved list under the directory lock."""
    if (item_changes.moved() or not derived or not path.name.startswith(PREFIX)
            or path.parent.resolve() != lists_directory().resolve()):
        yield path
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _list_lock(path):
        if not path.exists() and any(path.parent.glob(PREFIX + "*.md")):
            owner = record.by_path(_owner(path))
            if owner is not None and owner.kind == "showrunner":
                current = staff.authority_snapshot().by_id(owner.id)
                if current is not None and current.name != owner.name:
                    moved = path.with_name(f"{PREFIX}{current.name}.md")
                    if moved.is_file():
                        path = moved
        yield path


def _readiness_branch(repo: Path, production: Path, merge_branch: str, record: staff.StaffSnapshot) -> str:
    """Follow main only when it continues the first-parent history of a root production."""
    if merge_branch == "main" or isinstance(unit_lookup.doc_owner(production, record).parent, staff.ReportsTo):
        return merge_branch
    tip = _git(repo, "rev-parse", f"origin/{merge_branch}").strip()
    chain = _git(repo, "rev-list", "--first-parent", "origin/main", "--").splitlines()
    return "main" if tip in chain else merge_branch


def _scan_ready_rows(repo: Path, production: Path, merge_branch: str, review_list: Path | None,
                     record: staff.StaffSnapshot | None, selection: ReadinessScan | CompletedStep | AddBeforePush,
                     known_producer: KnownMergeProducer | UnknownProducer, commit_report: _ReadinessCommits,
                     rehearsal: ListRehearsal | None = None,
                     scanned: _ScannedMerges | None = None, limit: ScanLimit | None = None) -> list[WrittenReviewRow]:
    repo = repo.expanduser().resolve()
    # Opus read tip 2c, point 5: add_changes fetched origin main already, inside the main push lock.
    if not isinstance(selection, AddBeforePush):
        try:
            fetched = subprocess.run(["git", "-C", str(repo), "fetch", "origin", "main"],
                                     capture_output=True, text=True, check=False)
        except OSError as error:
            print(f"change review: git fetch origin main failed; no rows added: {str(error).splitlines()[0]}",
                  file=sys.stderr)
            if limit is not None:
                limit.incomplete.append("git fetch origin main failed")
            return []
        if fetched.returncode:
            detail = " ".join((fetched.stderr or fetched.stdout).splitlines())
            print(f"change review: git fetch origin main failed; no rows added: {detail}", file=sys.stderr)
            if limit is not None:
                limit.incomplete.append("git fetch origin main failed")
            return []
    record = staff.snapshot() if record is None else record
    scan_branch = merge_branch
    if isinstance(selection, AddBeforePush):
        merges = [_git(repo, "log", "-1", "--format=%H%x09%s", merge, "--").strip() for merge in selection.merges]
    elif isinstance(selection, CompletedStep):
        _require_main(repo, selection.merged)
        merges = _git(repo, "log", "-1", "--format=%H%x09%s", selection.merged, "--").splitlines()
    else:
        scan_branch = _readiness_branch(repo, production, merge_branch, record)
        merges = _git(repo, "log", "--reverse", "--first-parent", "--merges", f"--since={READY_FROM}T00:00:00Z",
                      "--format=%H%x09%s", f"origin/{scan_branch}", "--").splitlines()
    if scanned is not None:
        merges = [entry for entry in merges if not scanned.skips(entry.split("\t", 1)[0])]
    waiting: set[str] = set()
    refusals = _ImageRefusals(production, merge_branch, keep=rehearsal is None) if scanned is not None else None
    own_list = _line_value(production)
    scoped: set[Path] = set()
    for doc in _publication_docs(production, record):
        try:
            named = _line_value(doc)
        except (OSError, UnicodeError):
            scoped.add(doc)
            continue
        if not named or named == own_list:
            scoped.add(doc)
    outside_docs = [row.doc.path for row in record.find(kind="showrunner")
                    if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and row.doc.path not in scoped]
    # Before a main push every recorded merge of the push gets its entry, whatever branch it came through,
    # and a checkout can lack the merge branch ref, so the scan reads no other production's branch.
    adding_only = isinstance(selection, AddBeforePush)
    outside = {} if adding_only else _reviewed_merge_refs_by_doc(repo, lambda: outside_docs, record=record)
    outside_refs = set(outside.values())
    foreign = frozenset[str]() if adding_only else _foreign_merges(repo, outside, production, scan_branch, record)
    if merges and scan_branch != merge_branch and scoped - {production}:
        children = _reviewed_merge_refs_by_doc(repo, lambda: scoped - {production}, record=record)
        for ref in set(children.values()) - {"origin/main", f"origin/{merge_branch}"}:
            history = _git(repo, "log", "--first-parent", "--merges", "--format=%H%x09%s",
                           ref, f"^origin/{merge_branch}", "--")
            foreign = foreign.union(line.split("\t", 1)[0] for line in history.splitlines()
                                    if line.endswith(f" into {ref.removeprefix('origin/')}"))
    rows: list[WrittenReviewRow] = []
    matched_step = False
    exclusions = _Exclusions(repo, [entry.split("\t", 1)[0] for entry in merges], outside_refs)
    facts = _MergeFacts(repo, [entry.split("\t", 1)[0] for entry in merges],
                        scan_branch if isinstance(selection, ReadinessScan) else None)
    checkpoints = _recorded_checkpoints(record)
    recorded = {sha: (checkpoint.producer, checkpoint.unit) for sha, checkpoint in checkpoints.items()}
    if limit is not None:
        # The merges of this run come first, so the time limit can cut only older work (List 2607, astra P1-2).
        merges = sorted(merges, key=lambda entry: entry.split("\t", 1)[0] not in limit.required)
    own_published = False
    for entry in merges:
        merge, subject = entry.split("\t", 1)
        if limit is not None:
            if merge not in limit.required and not own_published and scanned is not None:
                own_published = True
                _publish_own_merges(commit_report, scanned, limit)
            if limit.over() and merge not in limit.required:
                limit.left += 1
                continue
            limit.read += 1
        if any(subject.endswith(f" into {ref.removeprefix('origin/')}") for ref in outside_refs) or merge in foreign:
            # When main replaces the merge branch, that branch can receive the excluded merge later.
            if scanned is not None and scan_branch == merge_branch:
                scanned.finished.append((merge, merge[:SHORT], ()))
            continue
        adding = isinstance(selection, AddBeforePush)
        if not adding and not facts.on_main(merge):
            continue
        commits = (merge_commits(repo, merge, excluded_refs=exclusions(merge), parents=facts.parents[merge])
                   or ([_single_commit(repo, merge)] if adding else []))
        short = facts.short[merge]
        write_commits = [replace(commit, timestamp=max(commit.timestamp, IMAGES_CHECKED_FROM)) for commit in commits]
        for commit, reason in _uncovered_problems(write_commits):
            if entries(commit.message):
                print(f"{short}: {commit.sha[:SHORT]} {commit.subject}: {reason}", file=sys.stderr)
        if isinstance(selection, CompletedStep):
            matched_step |= any(isinstance(item.readiness, AfterStep) and item.readiness.step == selection.step
                                for _, _, item in _checkpoint_entries(commits))
        ancestry: Mapping[str, tuple[str, ...]] = commits[0].ancestry if commits else {}
        checkpoint_items = _checkpoint_work_items(repo, merge, ancestry, checkpoints)
        if adding:
            # The entries from the records go on the items first; the unit's own lines then fill them.
            valid_commits = record_commits(merge, write_commits)
        else:
            valid_commits = _valid_unit_commits(write_commits)
            valid_commits.extend(record_commits(merge, write_commits, _covered_items(valid_commits, checkpoint_items)))
        commits_by_sha = {commit.sha: commit for commit in commits}
        noted: set[str] = set()

        def note(change: PublicationChange) -> None:
            readiness = change.item.readiness
            if not isinstance(readiness, AfterStep) or readiness.step in noted:
                return
            checkout = Path(__file__).resolve().parents[2]
            owner = unit_lookup.doc_owner(production, record)
            command = shlex.join([str(checkout / "scripts/lib/py"), str(checkout / "scripts/production/change_review.py"),
                                  "live", "--merged", short, "--step", readiness.step,
                                  "--repo", str(repo), "--production", owner.name])
            print(f"{short}: after {readiness.step}; run {command}")
            noted.add(readiness.step)
            waiting.add(merge)

        producer = (known_producer.producer
                    if isinstance(known_producer, KnownMergeProducer) and known_producer.merge == merge
                    else merge_producer(merge))
        producers = dict(recorded)
        for inner, parents in reversed(tuple(ancestry.items())):
            if len(parents) < 2:
                continue
            inner_producer = merge_producer(inner)
            if isinstance(inner_producer, UnknownProducer):
                continue
            for checkpoint in _git(repo, "rev-list", parents[1], f"^{parents[0]}", "--").splitlines():
                if checkpoint not in producers or isinstance(producers[checkpoint][0], UnknownProducer):
                    producers[checkpoint] = inner_producer, ""
        if isinstance(producer, UnknownProducer):
            checkpoint = next(iter(ancestry), "")
            checkpoint_owner: tuple[staff.StaffId | UnknownProducer, str] = (UNKNOWN_PRODUCER, "")
            while checkpoint in ancestry:
                owner = recorded.get(checkpoint, (UNKNOWN_PRODUCER, ""))
                if not isinstance(owner[0], UnknownProducer):
                    checkpoint_owner = owner
                if checkpoint not in producers:
                    producers[checkpoint] = checkpoint_owner
                parents = ancestry[checkpoint]
                checkpoint = parents[0] if parents else ""
        def image_problem(change: PublicationChange, reason: str) -> None:
            commit = commits_by_sha.get(change.checkpoint)
            words = f"{commit.sha[:SHORT]} {commit.subject}" if commit is not None else change.checkpoint[:SHORT]
            # A refusal is reported in the scan that finds it first (List 2467).
            if refusals is None or refusals.first(change.checkpoint, change.item.image):
                print(f"{short}: {words}: {reason}", file=sys.stderr)
            # A change that waits for its image gets its row on a later scan.
            waiting.add(merge)

        written_paths: list[Path] = []
        held: set[tuple[str, str]] = set()

        def write_changes(changes: Sequence[PublicationChange]) -> list[PublicationChange]:
            """Route and write the changes. Return each change that has its row."""
            nonlocal matched_step
            routed: dict[tuple[Path, Path], list[PublicationChange]] = {}
            merge_changes: dict[Path, list[PublicationChange]] = {}
            for change in changes:
                readiness = change.item.readiness
                if isinstance(readiness, AfterStep):
                    held.add((change.item.change, _named_work_item(change.item)))
                if isinstance(selection, CompletedStep) and isinstance(readiness, AfterStep) and readiness.step == selection.step:
                    matched_step = True
                owner_doc = credited(change.source.production if isinstance(change.source, UnitSource) else production, record)
                path = review_list if review_list is not None else list_path(owner_doc, record=record)
                if path is None:
                    path = list_path(production, record=record)
                if path is None:
                    continue
                routed.setdefault((path, owner_doc), []).append(change)
                merge_changes.setdefault(path, []).append(change)
            settled: list[PublicationChange] = []
            for (path, owner_doc), routed_changes in routed.items():
                selected = routed_changes
                if isinstance(selection, CompletedStep):
                    selected = [change for change in routed_changes if isinstance(change.item.readiness, AfterStep)
                                and change.item.readiness.step == selection.step]
                stamp = now()
                try:
                    derived = review_list is None or bool(own_list and Path(own_list).expanduser().absolute() == path.absolute())
                    with _ready_target(path, record, derived=derived) as target:
                        live: dict[str, Visible] = {}
                        written = append_rows(target, selected, stamp.date(), merge if item_changes.moved() else short,
                                              owner_doc, record=record, repo=repo,
                                              on_hold=note if isinstance(selection, ReadinessScan) else None,
                                              merge_changes=merge_changes[path], added_at=stamp,
                                              on_image_problem=image_problem, readiness=commit_report, bind_items=True,
                                              rehearsal=rehearsal, settled=settled, before_push=adding, live=live)
                    if live and not adding and rehearsal is None:
                        # A fallback text entry can describe a change that still waits for deployment.
                        ready = {number for number, item in live.items() if isinstance(selection, CompletedStep)
                                 or (isinstance(item.readiness, ReadyNow)
                                     and not (item.from_record and (item.change, _named_work_item(item)) in held))}
                        if ready:
                            commit_report.live.setdefault(target, set()).update(ready)
                except ReviewListDurabilityUnconfirmed as error:
                    raise ReviewListDurabilityUnconfirmed(path, [*rows, *error.written_rows], error) from error
                except (ChangeReviewError, OSError, UnicodeError, list_records.ListError) as error:
                    raise ReviewListWriteFailed(path, rows, error) from error
                rows.extend(WrittenReviewRow(target, row) for row in written)
                written_paths.append(target)
                if rehearsal is None:
                    close_confirmed_hidden(target, written, merge, production, stamp.date())
            return settled

        def changes_of(entry_commits: list[Commit]) -> list[PublicationChange]:
            return publication_changes(entry_commits, production, record=record, known_producer=producer,
                                       recorded_producers=producers, checkpoint_items=checkpoint_items)

        settled = write_changes(changes_of(valid_commits))
        if not adding and item_changes.moved():
            item_changes.on_main(merge, now(), preview=rehearsal is not None)
        if isinstance(selection, AddBeforePush) and not any(filled == merge for filled, _, _ in selection.fills):
            # List 6034: the entry shows the words of its unit before main moves. A line that waits for a step or
            # for its image stays for the scan after the push. So does each line after a failed fill: the entry is
            # on its item already, so the push goes on.
            try:
                own = [replace(change, entry_fill=True) for change in changes_of(_valid_unit_commits(write_commits))
                       if isinstance(change.item.readiness, ReadyNow)]
                settled.extend(write_changes(own))
            except (ChangeReviewError, OSError, ValueError) as error:
                print(f"change review: {short}: the unit's lines wait for the scan after the push: {error}", file=sys.stderr)
        elif isinstance(selection, AddBeforePush) and (fills := _entry_fills(merge, selection.fills, write_commits)):
            # The entries are on their items now, so the unit's lines fill them in a second write.
            filling = changes_of(fills)
            items = {sha: item for filled, item, sha in selection.fills if filled == merge}
            settled.extend(write_changes([replace(change, item=replace(change.item, work_item=WorkListItem(items[change.checkpoint])),
                                                  entry_fill=True)
                                          for change in filling if change.checkpoint in items]))
        if isinstance(selection, ReadinessScan):
            # List 2467 rule 1: every (commit, item) pair of the merge gets its entry in this run. Text entries
            # answer the pairs that no written row answers; a pair still missing after them fails the run.
            from scripts.production import delivery_store

            saved_items = {saved.item for saved in delivery_store.records_for_merge(merge)}
            pairs, sources = required_pairs(repo, merge, write_commits, saved_items)
            try:
                listed = (frozenset(item_changes.index().items) if item_changes.moved()
                          else frozenset(_list_items_api().change_backfill_records().items))
            except (ChangeReviewError, OSError, ValueError) as error:
                # An unreadable List leaves the pairs unproven: a merge run that needs this merge holds, and a
                # plain scan reports the List item elsewhere.
                if limit is not None and merge in limit.required:
                    problem_text = f"{short}: cannot read the List to check entries: {error}"
                    print(f"change review: {problem_text}", file=sys.stderr)
                    limit.incomplete.append(problem_text)
                waiting.add(merge)
                listed = None
            missing = [] if listed is None else missing_pairs(pairs, sources, settled, listed)
            if missing and listed is not None:
                entries_now: list[PublicationChange] = []
                if item_changes.moved():
                    missing.sort(key=lambda pair: (pair.source, pair.item))
                for pair, entry in pair_entries(missing, sources):
                    # Each entry is its own publication, so no checkpoint of the merge replaces it.
                    entries_now.extend(replace(change, pair_source=pair.source) for change in changes_of([entry]))
                saved_missing = {pair.item for pair in missing if pair.source not in sources}
                entries_now.extend(change for change in changes_of(record_commits(merge, write_commits))
                                   if _change_identity(change, listed) in saved_missing)
                settled.extend(write_changes(entries_now))
                missing = missing_pairs(pairs, sources, settled, listed)
            if limit is not None and merge in limit.required:
                # Read the lists back: a merge of this run finishes only with an entry for each pair and an item
                # on each of its rows.
                problems = [f"{short}: no entry for item {pair.item} of {pair.source[:SHORT]}" for pair in missing]
                problems.extend(f"{short}: row {number} has no item" for number in unbound_rows(written_paths, short))
                for problem_text in problems:
                    print(f"change review: {problem_text}", file=sys.stderr)
                limit.incomplete.extend(problems)
        routed_paths = written_paths
        if scanned is not None and merge not in waiting:
            scanned.finished.append((merge, short, tuple(dict.fromkeys(routed_paths))))
    if limit is not None and not own_published and scanned is not None:
        _publish_own_merges(commit_report, scanned, limit)
    if isinstance(selection, CompletedStep) and not matched_step:
        raise ChangeReviewError(f"{selection.merged}: no change waits for step {selection.step!r}; no row added")
    return rows


def unbound_rows(paths: Iterable[Path], merged: str) -> list[str]:
    """Read the lists back: each row of the merge with an empty Item cell (List 2467 rule 1, astra P1-6)."""
    found: list[str] = []
    for path in dict.fromkeys(paths):
        found.extend(item_changes.row_key(path, row.get("#", "")) for row in review_rows(path)
                     if _of_merge(row.get("Merged", ""), merged) and not _plain(row.get(ITEM, "")) and not _withdrawn(row))
    return found


def _changes(text: str) -> list[dict[str, str]]:
    """Read each row's cells under To review and Reviewed.

    A reviewed row keeps its change name and its Merged cell.
    """
    found: list[dict[str, str]] = []
    columns: list[str] = []
    for line in text.splitlines():
        if line.startswith("| # |"):
            columns = _cells(line)
        elif _NUMBER.match(line):
            found.append(dict(zip(columns, map(_plain, _table_cells(line, columns)))))
    return found


class CommandLine(argparse.Namespace):
    action: str = ""
    repo: str = "."
    checkpoint: str = ""
    previous: str = ""
    merge_branch: str = ""
    list: str = ""
    merged: str = ""
    step: str = ""
    change: str = ""
    check: str = ""
    see: str = ""
    row: str = ""
    verdict: str = ""
    reason: str = ""
    at: str = ""
    who: str = ""
    validation: str = ""
    kind: str = ""
    production: str = ""
    urgency: str = ""
    due: str = ""
    after: str = ""
    write: bool = False
    hold: list[str] | None = None
    image: str = ""
    output: str = ""
    item: str = ""
    request_id: str = ""
    file: str = ""
    from_name: str = ""
    to_name: str = ""
    dry_run: bool = False
    off_item: bool = False
    owner: list[str] | None = None
    matches: str = ""
    unsure: str = ""
    plan: str = ""
    backup: str = ""
    restore: str = ""
    trial: str = ""
    slices: int | None = None


def _list(options: CommandLine) -> Path:
    """The list --list names, else the production's."""
    return Path(options.list).expanduser() if options.list else production_list(options.production)


def _visible_fields(change: str, check: str, see: str) -> Visible:
    change = _words("change", change)
    for name, value in (("check", check), ("see", see)):
        if not value.strip():
            _ = _words(name, value)
    return Visible(change, check.strip(), see.strip())


def _visible_draft(item: Visible) -> ConsoleDraft:
    return ConsoleDraft(f"## {item.change}\n\n{item.check}\n\nYou see: {item.see}", item.change)


def _prepare_change_rewrite(draft: ConsoleDraft) -> ConsoleDraft:
    heading, heading_break, body = draft.text.partition("\n\n")
    steps, result_label, result = body.partition("\n\nYou see: ")
    if (not heading_break or not result_label or "\n\nYou see: " in result
            or not heading.startswith("## ") or heading[3:].strip() != draft.title.strip()):
        raise ValueError("The rewrite needs a change, check steps, and a result.")
    try:
        return _visible_draft(_visible_fields(draft.title, steps, result))
    except ChangeReviewError as error:
        raise ValueError(str(error)) from error


def _visible(options: CommandLine, key: review.QuestionKey) -> Visible:
    """Read the change, check steps, and result from the command line."""
    item = _visible_fields(options.change, options.check, options.see)
    draft = _visible_draft(item)
    try:
        console_text.require(draft.text, "change", identity=key, title=draft.title,
                             refusal=ChangeReviewError, prepare_rewrite=_prepare_change_rewrite)
    except ChangeReviewError as error:
        if not options.request_id:
            raise
        raise ChangeReviewError(f"{error}\nRepeat the add with --request-id {options.request_id}.") from error
    return item


def _register_image(image: str, output: str) -> str:
    """Register an image or rendered output and report store failures."""
    if bool(image) == bool(output):
        raise ChangeReviewError("image needs one of --image or --output")
    try:
        if image_store.IDENTITY.fullmatch(image):
            return _row_image(image, "image")
        return (image_store.register_change(Path(image).expanduser()) if image
                else image_store.register_output(Path(output).expanduser()))
    except (ValueError, subprocess.SubprocessError) as error:
        raise ChangeReviewError(str(error)) from error


def _register_automatic_image(image: str, output: str) -> tuple[str, str]:
    """Return the registered image ID and the retry key for its input."""
    if output:
        source = Path(output).expanduser()
        try:
            capture = image_store.capture_output(source)
        except (ValueError, subprocess.SubprocessError) as error:
            raise ChangeReviewError(str(error)) from error
        return capture.identity, repr((source.resolve(), True, capture.input_digest))
    identity = _register_image(image, output)
    if image_store.IDENTITY.fullmatch(image):
        return identity, image
    digest = image_store.registered_change_digest(identity)
    return identity, repr((Path(image).expanduser().resolve(), False, digest))


@dataclass(frozen=True)
class ReviewRowTarget:
    path: Path
    row: str


@item_changes.session
def show_target(value: str, production: str, review_list: Path | None = None) -> ReviewRowTarget:
    if re.fullmatch(r"L[1-9][0-9]*", value) and item_changes.moved():
        value = item_changes.last_key(value)
        if not value:
            raise RowNotListed("The change is not on a review list.")
    if item_changes.native(value):
        path = item_changes.path_for(lists_directory(), value)
        if path is None or (review_list is not None and path != review_list.expanduser()):
            raise RowNotListed("The change is not on a review list.")
        return ReviewRowTarget(path, value)
    return resolve_row(value, production=production, review_list=review_list)


def _row_option(options: CommandLine) -> ReviewRowTarget:
    """The list and local row ID selected by --row, as /next printed it."""
    return resolve_row(options.row, production=options.production,
                       review_list=Path(options.list) if options.list else None)


@item_changes.session
def resolve_row(value: str, *, production: str = "", review_list: Path | None = None,
                selected_list_only: bool = False) -> ReviewRowTarget:
    """Resolve CLI row inputs with the explicit list or the production's selected list."""
    if item_changes.native(value) and item_changes.moved():
        return show_target(value, production, review_list)
    name, separator, row = value.strip().rpartition("/")
    row = _row_id("row", row)
    if separator and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) is None:
        raise ChangeReviewError(f"--row {value!r} is not a row id such as C3 or production/C3")
    if review_list is not None:
        path = review_list.expanduser()
    else:
        try:
            doc = production_doc(production)
        except ChangeReviewError:
            if production or not separator:
                raise
            path = list_file(name)
        else:
            path = scope_list(doc)
    if not separator:
        return _joined_target(path, row) or ReviewRowTarget(path, row)
    paths = ((path,) if review_list is not None or selected_list_only else tuple(dict.fromkeys((path, list_file(name),
        *sorted(lists_directory().glob(PREFIX + "*.md"))))))
    snapshots = _review_snapshots(paths)
    routing = _routing_from_snapshots(snapshots)
    matches: dict[Path, ReviewRowTarget] = {}
    for candidate, snapshot in snapshots.items():
        for item in (*snapshot.pending, *snapshot.reviewed):
            if item["#"] == row and (name == routing.list_owner(candidate)
                                      or name == routing.owner(item, candidate).tab):
                matches[candidate.resolve()] = ReviewRowTarget(candidate, row)
    if len(matches) == 1:
        return next(iter(matches.values()))
    if matches:
        choices = ", ".join(str(candidate) for candidate in matches)
        raise ChangeReviewError(f"{value} matches several lists; pass --list: {choices}")
    if review_list is not None or selected_list_only:
        raise ChangeReviewError(f"--row {value} differs from --list {path}; no matching row belongs to that showrunner")
    if moved := _joined_target(list_file(name), row):
        return moved
    raise RowNotListed("The change is not on a review list.")


def _joined_target(path: Path, row: str) -> ReviewRowTarget | None:
    """Follow a join for a command written before the join moved its row."""
    if path.exists() and any(item["#"] == row for item in review_rows(path)):
        return None
    if (moved := joined_key(f"{_owner(path)}/{row}", folder=path.parent)) is None:
        return None
    owner, _, current = moved.rpartition("/")
    return ReviewRowTarget(path.with_name(f"{PREFIX}{owner}.md"), current)


def _row_id(name: str, value: str) -> str:
    row = value.strip()
    if _ROW.match(row) is None and not (item_changes.native(row) and item_changes.moved()):
        raise ChangeReviewError(f"--{name} {row!r} is not a row id such as C3")
    return row


def _rank_option(options: CommandLine, destination: Path) -> str:
    """The Urgency cell --urgency, --due and --after give; empty for a normal row."""
    try:
        level = urgency.read(options.urgency, options.due)
    except urgency.UrgencyError as error:
        raise ChangeReviewError(str(error)) from None
    if level.level == urgency.USER:
        level = urgency.mark(datetime.now(user_zone()).replace(tzinfo=None))
    after = ""
    if options.after.strip():
        target = resolve_row(options.after, production=options.production,
                             review_list=Path(options.list) if options.list else None, selected_list_only=True)
        after = target.row if target.path.resolve() == destination.resolve() else f"{_owner(target.path)}/{target.row}"
    return urgency.cell(level, after)


def _run_backfill_items(options: CommandLine) -> None:
    if item_changes.moved():
        print(f"{CHANGES_ON_LIST}, so backfill-items wrote nothing.")
        return
    selected = [Path(options.list).expanduser().absolute()] if options.list else []
    folder = selected[0].parent if selected and not (options.backup or options.restore) else lists_directory()
    paths = selected or sorted(folder.glob(f"{PREFIX}*.md"))
    repo = Path(options.repo).expanduser().resolve()
    if sum((options.dry_run, bool(options.trial), bool(options.restore), bool(options.backup))) > 1:
        raise ChangeReviewError("backfill-items takes one of --dry-run, --trial, --backup or --restore")
    if bool(options.trial) != (options.slices is not None):
        raise ChangeReviewError("backfill-items takes --trial and --slices together")
    if options.write and not options.backup:
        raise ChangeReviewError("backfill-items --write needs --backup DIR")
    if bool(options.plan) != bool(options.backup):
        raise ChangeReviewError("backfill-items takes --plan TSV and --backup DIR together")
    if options.write or options.restore:
        if options.owner or options.matches or options.unsure:
            raise ChangeReviewError("Set --owner, --matches and --unsure when you create the backup.")
        saved = Path(options.restore or options.backup).expanduser()
        backup = _read_backfill_backup(saved)
        journal = saved / "publication.json"
        with _backfill_locks(paths, folder):
            paths = selected or sorted(folder.glob(f"{PREFIX}*.md"))
            if options.restore:
                references = set(paths) | set(folder.glob(f"{PREFIX}*.md"))
                _restore_backfill(backup, journal, _backfill_tables(sorted(references)))
            else:
                approved = _read_backfill_plan(Path(options.plan).expanduser())
                _verify_backfill_plan(backup["rows"], approved)
                _print_backfill(_write_backfill(backup, journal, _backfill_tables(paths)))
        return
    if options.dry_run or options.backup:
        record = staff.snapshot()
        owners = backfill_owners(options.owner or (), record)
        matches = read_matches(Path(options.matches).expanduser()) if options.matches else {}
        unsure = _unsure_changes(Path(options.unsure).expanduser()) if options.unsure else frozenset[str]()
        approved = _read_backfill_plan(Path(options.plan).expanduser()) if options.plan else None
        with _backfill_locks(paths, folder) if options.backup else nullcontext():
            if options.backup and not selected:
                paths = sorted(folder.glob(f"{PREFIX}*.md"))
            rows = _plan_backfill(paths, repo, owners, matches, unsure, record, selected=approved)
            if approved is not None:
                _verify_backfill_plan(rows, approved)
                _save_backfill_backup(Path(options.backup).expanduser(), rows)
        _print_backfill(row["preview"] for row in rows)
        return
    if options.owner or options.matches or options.unsure:
        raise ChangeReviewError("Use --dry-run or --backup to plan with --owner, --matches or --unsure.")
    if options.trial:
        assert options.slices is not None
        report = trial_items(paths, repo, Path(options.trial).expanduser(), options.slices)
    else:
        report = backfill_items(paths, repo)
    for line in report:
        print(line)


def _backfill_targets(options: CommandLine) -> tuple[list[Path], list[Path]]:

    documents = list(showrunners.timer_docs().values())
    lists = [Path(options.list).expanduser()] if options.list else sorted(lists_directory().glob(f"{PREFIX}*.md"))
    return documents, lists


@dataclass(frozen=True)
class BatchWrite:
    """One checked item whose mutation returns its work after the lock."""

    index: int
    path: Path
    row: str
    production: Path
    write: Callable[[list[str]], Callable[[], list[str]]]
    prepare: Callable[[], None]


def _batch_item(value: object, index: int, day: date, review_root: Path,
                cleared_validations: dict[ReviewRowTarget, str], reports: dict[int, Callable[[], None]],
                completions: dict[ReviewRowTarget, tuple[str, str]]) -> BatchWrite:
    if not isinstance(value, dict):
        raise ChangeReviewError("expected an object")
    fields = cast(dict[str, object], value)

    def text(name: str, *, required: bool = False) -> str:
        if required and name not in fields:
            raise ChangeReviewError(f"missing {name}")
        item = fields.get(name, "")
        if not isinstance(item, str):
            raise ChangeReviewError(f"{name} must be text")
        return item

    operation, production, row = text("op", required=True), text("production", required=True), text("row", required=True)
    options = CommandLine(production=production, row=row, list=text("list"))
    target = _row_option(options)
    path = target.path.resolve()
    doc = production_doc(production)
    if operation == "edit":
        options.change, options.check, options.see = text("change"), text("check"), text("see")
        options.image, options.output = text("image"), text("output")
        key = console_text.key_for_identity("change", f"{path}/{target.row}")
        item = (KeepRowText() if (options.image or options.output) and not any((options.change, options.check, options.see))
                else _visible(options, key))
        existing = next((row for row in review_rows(path) if row["#"] == target.row), None)
        if existing is None:
            raise RowNotListed(f"{target.row} is not on the list to review")
        if not _corrects_hidden_words(existing, item):
            _require_row_image(options.image or options.output or existing.get(IMAGE, ""), target.row)

        image = ""

        def prepare_image() -> None:
            nonlocal image
            image = _register_image(options.image, options.output) if options.image or options.output else ""

        def edit(lines: list[str]) -> Callable[[], list[str]]:
            change = _edit_write(path, target.row, item, image)
            written = change.write(lines)
            columns, _, _ = _table(path, lines, SECTION)
            cells = dict(zip(columns, _cells(written)))

            def after() -> list[str]:
                if isinstance(item, Visible):
                    console_text.clear_refusal(key)
                change.after()
                final_columns, _, _ = _table(path, lines, SECTION)
                return [_row(path, final_columns, {**dict.fromkeys(final_columns, ""), **cells})]

            return after

        return BatchWrite(index, path, target.row, doc, edit, prepare_image)
    if operation == "verdict":
        if text("image") or text("output"):
            raise ChangeReviewError("verdict does not accept image or output")
        verdict = _words("verdict", text("verdict", required=True))
        validation_id = text('validation')

        def defer_report(file_report: Callable[[], None]) -> None:
            reports[index] = file_report

        change_verdict = _verdict_write(path, target.row, verdict, day, file_linked_report=True,
                                         defer_report=defer_report, validation_id=validation_id)
        shown = row_display_id(path, target.row)

        def record(lines: list[str]) -> Callable[[], list[str]]:
            delivery = change_routing.delivery_path(review_root, path, target.row)
            slots = _verdict_slots(path, target.row, delivery)
            retry = _saved_validation_retry(delivery, slots, validation_id, path, target.row, verdict, lines=lines)
            if isinstance(retry, VerdictConflict):
                raise ChangeReviewError(f'{target.row} has the verdict "{retry.recorded}" from {retry.day}')
            if isinstance(retry, SavedValidationResult):
                if retry.clear_delivery:
                    cleared_validations[target] = _cleared_validation(delivery, slots, linked=True, completed_attempt=validation_id)
                if not lands(retry.verdict):
                    return lambda: _validation_fault_output(shown)
            if retry is not None:
                return lambda: _verdict_output(path, target.row, shown, verdict, retry, [], validation_retry=item_changes.moved()).lines
            _require_verdict_exchange(slots, verdict, validation_id)
            linked = False
            if slots.validation_requested:
                pending_row = next((row for row in _review_table(path, lines, SECTION) if row["#"] == target.row), None)
                linked = bool(pending_row and pending_row.get(ITEM))
                if pending_row is None and item_changes.moved():
                    linked = any(row.get(ITEM) and row["#"] == target.row for row in _review_table(path, lines, REVIEWED))
                if pending_row is not None and not lands(verdict):
                    cleared_validations[target] = _cleared_validation(delivery, slots, linked=linked)
                    event = _validation_fault_event(doc, verdict)
                    if item_changes.moved():
                        completions[target] = validation_id, verdict
                        event = replace(event, feedback_request_id=LIST_VERDICT_MARK + validation_id)
                    _append_review_log(path, lines, target.row, event)
                    return lambda: _validation_fault_output(shown)
            result = change_verdict.write(lines)
            if isinstance(result, VerdictConflict):
                raise ChangeReviewError(f'{target.row} has the verdict "{result.recorded}" from {result.day}')

            if validation_id and item_changes.moved():
                completions[target] = validation_id, verdict
            if linked or validation_id and item_changes.moved():
                cleared_validations[target] = _cleared_validation(delivery, slots, linked=True,
                                                                  completed_attempt=validation_id)

            def after() -> list[str]:
                change_verdict.after()
                return _verdict_output(path, target.row, shown, verdict, result, []).lines

            return after

        return BatchWrite(index, path, target.row, doc, record, lambda: None)
    raise ChangeReviewError("op must be edit or verdict")


@item_changes.session
def batch(file: Path) -> list[str]:
    """Apply checked items under one folder lock and commit all target lists once."""
    try:
        values = cast(object, json.loads(file.read_text(encoding="utf-8")))
    except ValueError as error:
        raise ChangeReviewError(f"batch: {error}") from error
    if not isinstance(values, list):
        raise ChangeReviewError("batch: expected a JSON array")
    day = today()
    root = change_routing.review_root()
    items: list[BatchWrite] = []
    rows: dict[tuple[Path, str], int] = {}
    errors: list[str] = []
    completions: dict[ReviewRowTarget, tuple[str, str]] = {}
    cleared_validations: dict[ReviewRowTarget, str] = {}
    reports: dict[int, Callable[[], None]] = {}
    for index, value in enumerate(cast(list[object], values)):
        try:
            item = _batch_item(value, index, day, root, cleared_validations, reports, completions)
            key = (item.path, item.row)
            if key in rows:
                raise ChangeReviewError(f"row {item.row} is already item {rows[key]}")
            rows[key] = index
            items.append(item)
        except (ChangeReviewError, OSError, ValueError) as error:
            errors.append(f"batch item {index}: {error}")
    if errors:
        raise ChangeReviewError("\n".join(errors))
    if not items:
        return []
    if len({item.path.parent for item in items}) != 1:
        raise ChangeReviewError("batch: all lists must be in one folder")
    for item in items:
        try:
            item.prepare()
        except (ChangeReviewError, OSError) as error:
            raise ChangeReviewError(f"batch item {item.index}: {error}") from error
    if item_changes.moved():
        root.mkdir(parents=True, exist_ok=True)
        finishes: list[Callable[[], list[str]]] = []
        with review_delivery_lock(root), image_reference_lock(), record_store.list_destination_lock():
            holders = item_changes.index().holders
            keys = [item_changes.row_key(item.path, item.row) for item in items]
            for item, key in zip(items, keys):
                if key not in holders:
                    raise RowNotListed(f"batch item {item.index}: {item.row} is not on the change review list")
            with item_changes.locked_items([holders[key] for key in keys]) as changes:
                current = item_changes.index()
                for identity, locked in changes.items():
                    current.update(replace(current.items[identity], item=locked))
                for item, key in zip(items, keys):
                    identity = holders[key]
                    try:
                        changes[identity], finish = _item_write(item.path, key, changes[identity], item.write)
                        if completion := completions.get(ReviewRowTarget(item.path, item.row)):
                            changes[identity] = item_changes.finish_validation(changes[identity], key, *completion)
                    except (ChangeReviewError, OSError) as error:
                        raise ChangeReviewError(f"batch item {item.index}: {error}") from error
                    finishes.append(finish)
            for index, report in reports.items():
                try:
                    report()
                except (ChangeReviewError, OSError, ValueError) as error:
                    errors.append(f"batch item {index}: {error}")
            for target, cleared in cleared_validations.items():
                delivery = change_routing.delivery_path(root, target.path, target.row)
                try:
                    with clear_change_later(target.path, target.row):
                        write_text_atomic(delivery, cleared)
                except (ChangeReviewError, OSError, ValueError) as error:
                    errors.append(f"batch item {rows[target.path, target.row]}: {error}")
            if errors:
                raise ChangeReviewError("\n".join(errors))
        return [line for finish in finishes for line in finish()]
    items[0].path.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir(parents=True, exist_ok=True)
    after: list[Callable[[], list[str]]] = []
    with review_delivery_lock(root), _list_lock(items[0].path), image_reference_lock():
        original: dict[Path, str] = {}
        lines_by_path: dict[Path, list[str]] = {}
        for item in items:
            try:
                if item.path not in original:
                    original[item.path] = read(item.path)
                    lines_by_path[item.path] = original[item.path].splitlines(keepends=True)
                after.append(item.write(lines_by_path[item.path]))
            except (ChangeReviewError, OSError) as error:
                raise ChangeReviewError(f"batch item {item.index}: {error}") from error
        changed = {path: lines for path, lines in lines_by_path.items()
                   if lines != original[path].splitlines(keepends=True)}
        for path, lines in changed.items():
            _sort(path, lines)
            for production in dict.fromkeys(item.production for item in items if item.path == path):
                _stamp(path, lines, production, day)
        for index, file_report in reports.items():
            try:
                file_report()
            except (ChangeReviewError, OSError, ValueError) as error:
                raise ChangeReviewError(f"batch item {index}: {error}") from error
        for path, lines in changed.items():
            _write_review_table(path, "".join(lines))
        owners: dict[str, int] = {}
        for item in items:
            owner = _owner(item.path)
            owners[owner] = owners.get(owner, 0) + 1
        counts = ", ".join(f"{owner} {count}" for owner, count in owners.items())
        _commit(list(lines_by_path), f"batch {len(items)} writes ({counts})")
        for target, cleared in cleared_validations.items():
            delivery = change_routing.delivery_path(root, target.path, target.row)
            with clear_change_later(target.path, target.row):
                write_text_atomic(delivery, cleared)
    return [line for finish in after for line in finish()]


ACTION_OPTIONS: dict[str, tuple[str, ...]] = {
    "image": ("image", "output"),
    "add": ("repo", "merged", "list", "production", "change", "check", "see", "urgency", "due", "after", "image", "output", "hold", "item",
            "request_id"),
    "batch": ("file",),
    "join-lists": ("from_name", "to_name", "dry_run"),
    "producer-move": ("from_name", "to_name", "write"),
    "move-item": ("list", "production", "row", "from_name", "item"),
    "edit": ("list", "production", "row", "change", "check", "see", "image", "output"),
    "show": ("list", "production", "row"),
    "mark-important": ("list", "production", "row"),
    "set-kind": ("list", "production", "row", "kind"),
    "clear-item": ("list", "row", "item"),
    "verdict": ("list", "production", "row", "verdict", "validation"),
    "withdraw": ("list", "production", "row", "reason", "off_item"),
    "reopen": ("list", "production", "row", "reason"),
    "correct-withdraw-who": ("list", "production", "row", "at", "who"),
    "list-path": ("production",),
    "showrunner": ("production",),
    "backfill-production": ("list", "write"),
    "backfill-items": ("list", "repo", "dry_run", "write", "owner", "matches", "production", "unsure", "plan", "backup", "restore", "trial", "slices"),
    "list-ready": ("repo", "production", "merge_branch", "list"),
    "add-changes": ("repo", "production", "merged"),
    "live": ("repo", "production", "merge_branch", "list", "merged", "step"),
    "check": ("repo", "checkpoint", "previous", "merge_branch"),
}


@admitted
@item_changes.session
def _run(options: CommandLine) -> int:
    for name, value in cast(dict[str, object], vars(options)).items():
        default = "." if name == "repo" else None if name in {"hold", "owner", "slices"} else False if name in {"write", "dry_run", "off_item"} else ""
        if name != "action" and value != default and name not in ACTION_OPTIONS[options.action]:
            raise ChangeReviewError(f"{options.action} does not accept --{name.replace('_', '-')}")
    if options.image and options.output:
        raise ChangeReviewError("image needs one of --image or --output")
    match options.action:
        case "image":
            identity = _register_image(options.image, options.output)
            print(identity)
            print(f"Put `| image {identity}` at the end of the Change-Review line.")
        case "add":
            request_id = options.request_id or uuid4().hex
            if re.fullmatch(r"[0-9a-f]{32}", request_id) is None:
                raise ChangeReviewError("--request-id must contain 32 lowercase hexadecimal digits")
            session = staff.caller_identity()
            record = staff.snapshot()
            caller = record.by_current_session(session) if session else None
            if session and caller is None:
                raise ChangeReviewError("The Change-Review session has no staff row.")
            repo = Path(options.repo).expanduser().resolve()
            merged = options.merged.strip()
            if merged:
                _require_main(repo, merged)
                if item_changes.moved():
                    merged = _git(repo, "rev-parse", merged + "^{commit}").strip()
            path = _list(options)
            refusal_scope = options.request_id or f"caller:{session}"
            key = replace(console_text.key_for_identity("change", f"{path.resolve()}/add"), refusal_scope=refusal_scope)
            item, rank = _visible(options, key), _rank_option(options, path)
            production = production_doc(options.production, record=record)
            requested_item = _work_item(options.item.strip(), "--item") if options.item else NoWorkListItem.UNNAMED
            item = replace(item, work_item=requested_item)
            if merged:
                item = _with_merged_work_item(repo, merged, production, item, record)
            automatic_image = ""
            if options.image or options.output:
                if options.request_id:
                    identity = _register_image(options.image, options.output)
                else:
                    identity, automatic_image = _register_automatic_image(options.image, options.output)
                item = replace(item, image=identity)
            stamp = now()
            rows = append_rows(path, [item], stamp.date(), merged, production, rank,
                               producers=[producer_at(repo, record)], record=record, repo=repo, added_at=stamp,
                               bind_items=True, request_id=request_id, automatic_image=automatic_image,
                               requested_item=requested_item, requester=caller.id if caller else list_exchange.Nate.USER)
            console_text.clear_refusal(key)
            row = row_id(rows[0])
            print(row)
            for line in hold_for_row(path, row, options.hold or []):
                print(line)
        case "batch":
            for line in batch(Path(options.file).expanduser()):
                print(line)
        case "join-lists":
            for line in join_lists(options.from_name, options.to_name, dry_run=options.dry_run):
                print(line)
        case "move-item":
            caller = staff.snapshot().by_current_session(staff.caller_identity())
            if caller is None:
                raise ChangeReviewError("the current session has no staff row")
            if caller.kind != "producer":
                raise ChangeReviewError("the current session must be a producer")
            target = _row_option(options)
            separate = _work_item(options.from_name, "--from")
            work = _work_item(options.item, "--item")
            _move_item(target, separate, work)
            print(f"Moved change from List {separate.identity[1:]} to List {work.identity[1:]}")
        case "producer-move":
            try:
                previous = staff.native_id(_words("from", options.from_name))
            except staff.StaffRefused as error:
                raise ChangeReviewError(str(error)) from error
            target = _words("to", options.to_name)
            record = staff.authority_snapshot()
            if previous in record.rows_by_id:
                raise ChangeReviewError(f"{previous}: --from needs a removed staff id.")
            owners = [row for row in staff.active(record, "showrunner") if target in (row.id, row.name)
                      and not isinstance(row.exited, staff.Exited) and row.id not in record.pending_retire]
            if len(owners) != 1:
                raise ChangeReviewError(f"{target}: --to needs a live showrunner.")
            for line in move_producer(previous, owners[0].id, write=options.write):
                print(line)
        case "edit":
            target = _row_option(options)
            key = console_text.key_for_identity("change", f"{target.path.resolve()}/{target.row}")
            edited_item = (KeepRowText() if (options.image or options.output) and not any((options.change, options.check, options.see))
                           else _visible(options, key))
            image = _register_image(options.image, options.output) if options.image or options.output else ""
            saved = edit_row(target.path, target.row, edited_item, today(), production_doc(options.production), image=image)
            if isinstance(edited_item, Visible):
                console_text.clear_refusal(key)
            print(saved)
        case "show":
            if options.row:
                target = show_target(options.row, options.production, Path(options.list) if options.list else None)
                selected = next((row for row in review_rows(target.path) if row["#"] == target.row), None)
                if selected is None:
                    raise RowNotListed("The change is not on a review list.")
                print(with_reply_row(describe(selected), row_display_id(target.path, target.row)))
                return 0
            # One row only: the user asks for the next one when they want it (user, 2026-10-20).
            if options.list and not options.production:
                waiting = change_queue(_list(options), WholeReviewList.ALL_ROWS)
            else:
                doc = production_doc(options.production)
                path = Path(options.list).expanduser() if options.list else scope_list(doc)
                waiting = change_queue(path, doc)
            shown = urgency.top(waiting.entries, waiting.name)
            if shown is None:
                print("nothing to review")
            else:
                print(with_reply_row(describe(shown.item), shown.item["#"]))
                if len(waiting.entries) > 1:
                    print(f"\n{len(waiting.entries) - 1} more to review")
        case "mark-important":
            target = _row_option(options)
            marked_at = datetime.now(user_zone()).replace(tzinfo=None)
            print(mark_row(target.path, target.row, marked_at, production_doc(options.production)))
        case "set-kind":
            target = _row_option(options)
            print(set_row_kind(target.path, target.row, options.kind, production_doc(options.production)))
        case "clear-item":
            if not options.list:
                raise ChangeReviewError("clear-item needs --list PATH")
            if not re.fullmatch(r"L[1-9][0-9]*", options.item):
                raise ChangeReviewError("clear-item needs --item with a List number such as L42")
            print(_clear_item_link(Path(options.list).expanduser(), _row_id("row", options.row), options.item))
        case "verdict":
            target = _row_option(options)
            result = save_verdict(target.path, target.row, options.verdict, production_doc(options.production),
                                  validation_id=options.validation, file_linked_report=True)
            for warning in result.warnings:
                print(warning, file=sys.stderr)
            if isinstance(result, VerdictRefused):
                print(result.reason, file=sys.stderr)
            for line in result.lines:
                print(line)
            if isinstance(result, VerdictRefused):
                return 1
        case "withdraw":
            target = _row_option(options)
            shown = _target_heading(target)
            written = withdraw_row(target.path, target.row, options.reason, now(), production_doc(options.production),
                                   off_item=options.off_item)
            print(f"{shown} withdrawn" if written else f"{shown} already withdrawn")
            for line in end_row_scratch(target.path, target.row):
                print(line)
        case "reopen":
            target = _row_option(options)
            reopen_row(target.path, target.row, options.reason, now(), production_doc(options.production))
            print(f"{_target_heading(target)} reopened")
        case "correct-withdraw-who":
            target = _row_option(options)
            correct_withdraw_who(target.path, target.row, options.at, options.who, production_doc(options.production))
            print(f"{_target_heading(target)} withdrawal author set to {options.who.strip()}")
        case "list-path":
            print(production_list(options.production))
        case "showrunner":
            print(showrunner_of(production_doc(options.production)))
        case "backfill-production":
            docs, lists = _backfill_targets(options)
            for path in lists:
                candidates = pending(path)
                filled, untraced = _backfill_production(path, list_tree(path, docs), options.write, candidates)
                print(f"{path.name}: {len(filled)} {'filled' if options.write else 'to fill'}, "
                      + f"{len(untraced)} untraced")
                headings = {row["#"]: change_heading(row) for row in candidates}
                for row, name in filled.items():
                    print(f"  {headings[row]}: {name}")
                for row, why in untraced.items():
                    print(f"  {headings[row]}: untraced, {why}")
        case "backfill-items":
            _run_backfill_items(options)

        case "list-ready" | "live":
            selection = (CompletedStep(_words("merged", options.merged), _words("step", options.step))
                         if options.action == "live" else ReadinessScan())
            production = production_doc(options.production)
            branch = options.merge_branch or session_staff.production_merge_git(
                production, production.read_text(encoding="utf-8").splitlines()).branch
            rows = list_ready(Path(options.repo), production, branch,
                              review_list=Path(options.list).expanduser() if options.list else None,
                              selection=selection)
            if rows:
                print("\n".join(rows))
        case "add-changes":
            if not options.merged:
                raise ChangeReviewError("add-changes needs --merged <the tip that goes to main>")
            for row in add_changes(Path(options.repo), production_doc(options.production), "main", options.merged):
                print(row)
        case "check":
            commits = unit_commits(Path(options.repo).resolve(), options.checkpoint, options.previous,
                                   options.merge_branch)
            refused = missing(commits)
            print("\n".join(refused) if refused else f"{len(review_commits(commits))} commit(s) carry their {TRAILER} lines")
            return 1 if refused else 0
        case _:
            pass
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("action", choices=("check", "list-ready", "add-changes", "live", "add", "edit", "show", "verdict", "withdraw", "reopen", "correct-withdraw-who",
                                                   "mark-important", "set-kind", "list-path", "showrunner",
                                                   "backfill-production", "backfill-items", "image", "batch", "join-lists",
                                                   "producer-move", "move-item", "clear-item"))
    _ = parser.add_argument("--repo", default=".")
    for name in ("checkpoint", "previous", "merge-branch", "list", "merged", "step", "change", "check", "see",
                 "row", "verdict", "reason", "at", "who", "validation", "production", "urgency", "due", "after", "kind", "image", "output",
                 "item", "file"):
        _ = parser.add_argument(f"--{name}", default="")
    _ = parser.add_argument("--write", action="store_true")
    _ = parser.add_argument("--request-id", default="")
    _ = parser.add_argument("--from", dest="from_name", default="")
    _ = parser.add_argument("--to", dest="to_name", default="")
    _ = parser.add_argument("--dry-run", action="store_true")
    _ = parser.add_argument("--off-item", action="store_true")
    _ = parser.add_argument("--hold", action="append")
    _ = parser.add_argument("--owner", action="append")
    for name in ("matches", "unsure", "plan", "backup", "restore"):
        _ = parser.add_argument(f"--{name}", default="")
    _ = parser.add_argument("--trial", default="")
    _ = parser.add_argument("--slices", type=int)
    try:
        options = cast(CommandLine, parser.parse_args(argv))
        if options.action in ("check", "list-path", "showrunner"):
            return _run(options)
        return staff.record_command(__file__, argv, lambda _: _run(options))
    except (ChangeReviewError, OSError, Refusal, ValueError, csv.Error) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
