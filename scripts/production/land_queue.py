"""Store checkpoint requests, approvals, and claims in the land line."""
# pyright: reportImportCycles=false
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import re
import secrets
import shlex
import signal
import sys
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass, replace as replace_record
from datetime import datetime, timedelta, timezone
from enum import Enum, StrEnum, auto
from functools import cache, lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.lib import code_pin

RUNS_GROUP = __name__ == "__main__" and sys.argv[1:2] == ["run-group"]
if RUNS_GROUP:
    code_pin.record_run_start("land_queue")

from scripts.production.list_destination import ListDestination
from scripts.aws_target.daily_limit import OUTSIDE_DAILY_LIMIT_FLAG
from scripts.build_queue import placement
from scripts.lib import cancellation, conf, file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.main_push_lock import merge_lock
from scripts.lib.user_zone import shown_time
from scripts.production import land_runs, record_store, staff, list_records, waits_on
from scripts.production.production_doc import Refusal as CheckpointRefusal

if TYPE_CHECKING:
    from scripts.production import merge_bisect, merge_group_record

HASH = re.compile(r"[0-9a-f]{7,40}")
_ITEM_NUMBER = re.compile(r"L?([1-9][0-9]*)")
_ITEM_REFERENCE = re.compile(r"([^/\s]+)/L([1-9][0-9]*)")
_FILING_FAILED = "filing-failed:"
_ANCESTOR_HOLD = "ancestor:"
_BLOCKING_TAG = list_records.Tag("merge blocking")


class Approval(TypedDict):
    by: str
    commit: str
    time: str


class MergeKind(StrEnum):
    USUAL = "usual"
    FIRST = "merge-first"
    BYPASS = "bypass"
    FIX = "fix-main"


class OrderKind(StrEnum):
    FIRST = "merge-first"
    BYPASS = "bypass"


TAKES = {f"take-{kind}": kind for kind in OrderKind}
TITLES = {OrderKind.FIRST: "Merge first", OrderKind.BYPASS: "Bypass"}


class PersonWords(TypedDict):
    """nate's exact words, with the tab, the time and the session that recorded them."""
    words: str
    tab: str
    at: str
    session: str


class UrgentOrder(PersonWords):
    kind: OrderKind


class LineMove(PersonWords):
    """The last move of a row, by the place numbers of `list`."""
    from_place: int
    to_place: int


class LineItem(TypedDict):
    label: str
    batch: str
    commits: list[str]
    added: str
    item: NotRequired[str]
    held_on: NotRequired[list[str]]
    invocation: NotRequired[str]
    destination: NotRequired[str]
    branch: NotRequired[str]
    policy: NotRequired[str]
    order: NotRequired[UrgentOrder]
    moved: NotRequired[LineMove]
    approval: NotRequired[Approval | None]
    claimed_by: NotRequired[str]
    # The time a return-member request asked the claiming group to return this row.
    return_requested: NotRequired[str]
    request_id: NotRequired[str]
    # The List items of the checkpoint, resolved once at add (List 2467 one source).
    items: NotRequired[list[str]]
    # The unit whose next change for the same List item takes this place. Such a row names no commit.
    kept_for: NotRequired[str]
    # The time when a kept place ends. The next read of the line leaves out the row.
    kept_until: NotRequired[str]
    # How many times in sequence a group returned the changes of this place.
    returns: NotRequired[int]


class BlockingCause(StrEnum):
    """The failure that needs a blocking List item."""

    INTERMITTENT = "intermittent"
    MAIN_RED = "main red"


@dataclass(frozen=True)
class FiledBlockingItem:
    destination: ListDestination

    def __post_init__(self) -> None:
        _ = _item_reference(self.destination)


class FilingFailed(Enum):
    STILL_UNFILED = auto()


type FilingResult = FiledBlockingItem | FilingFailed
type RetryFiling = Callable[[str, Path, str, BlockingCause], FilingResult]


class BatchCommit(NamedTuple):
    unit: str
    phase: str
    commit: str


class BatchEntry(NamedTuple):
    row: BatchCommit
    invocation: str
    item: str
    review_trial_refusal: str = ""


@dataclass(frozen=True)
class Claim:
    group_id: str
    batch: Path
    destination: str
    # Why each requested row stays out of the group. The other requested rows continue.
    refused: tuple[str, ...] = ()


class UrgentClaim(TypedDict):
    row: LineItem
    merged: bool
    claim_id: NotRequired[str]
    index: NotRequired[int]
    # The request IDs of the other rows at the claim, in the order of the line.
    line: NotRequired[list[str]]
    returned: NotRequired[LineItem]
    released: NotRequired[bool]
    notices: NotRequired[dict[str, list[str]]]


class NoLine(NamedTuple):
    """No land runner has used the line yet."""


class Place(NamedTuple):
    """A commit's place in the line; 1 lands next. The owner is the batch line's unit and phase, else the label."""

    number: int
    label: str
    owner: str

    @property
    def carrier_name(self) -> str:
        """Use the recorded production for a queue unit's carried work."""
        unit, separator, name = self.owner.partition(" ")
        if unit == "queue" and separator:
            production, labeled, _ = self.label.partition(" ")
            return f"{production} {name}" if labeled and production and production != "queue" else name
        return self.owner or self.label


class LandView(NamedTuple):
    """The lands that run now, the land line, and the newest result of each land.

    A land also takes each commit its listed commit holds that is not on main: carried_running and carried_line.
    """

    running: dict[str, str]
    line: dict[str, Place] | NoLine
    results: dict[str, land_runs.LandResult]
    carried_running: frozenset[str]
    carried_line: dict[str, Place]


class LandRunning(NamedTuple):
    pass


class InLine(NamedTuple):
    """The commit waits at a place; failed is the newest result when that try did not land.

    carried is True when a later commit at that place holds this commit.
    """

    place: Place
    failed: land_runs.LandResult | None
    carried: bool


class LandEnded(NamedTuple):
    result: land_runs.LandResult


class NotInLine(NamedTuple):
    pass


class LineUnused(NamedTuple):
    """No runner uses the line, and the commit has no land result."""


LandState = LandRunning | InLine | LandEnded | NotInLine | LineUnused


class BatchStopped(BaseException):
    """A signal or an order stopped the group."""

class Refusal(Exception):
    pass


def line_path() -> Path:
    return land_runs.state_dir() / "land_queue.json"


def read_items() -> list[LineItem] | NoLine:
    try:
        text = line_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return NoLine()
    rows = cast(object, json.loads(text))
    if not isinstance(rows, list):
        raise ValueError("invalid checkpoint queue: the land queue file holds no list")
    now = datetime.now(timezone.utc)
    items: list[LineItem] = []
    for saved in cast(list[object], rows):
        if not isinstance(saved, dict):
            raise ValueError("invalid land queue row")
        row = cast(LineItem, cast(object, saved))
        if cast(dict[str, object], saved).pop("bump", False) and row.get("invocation"):
            row["invocation"] = shlex.join(_ordinary_words(row))
        if (until := row.get("kept_until")) is None or now < datetime.fromisoformat(until):
            items.append(row)
    return items


def _ordinary_words(row: LineItem) -> list[str]:
    words = shlex.split(row.get("invocation", ""))
    end = words.index("--") if "--" in words else len(words)
    return [word for word in words[:end] if word not in ("--bump", "--tests-after-merge")] + words[end:]


def _request_id(row: LineItem) -> str:
    if request_id := row.get("request_id"):
        return request_id
    # Older lines have unique labels. Use the same ID if recovery reads the line again before a write.
    words = json.dumps([row["label"], row["added"]])
    return "legacy-" + hashlib.sha256(words.encode()).hexdigest()


@contextmanager
def edited(*, skip_unchanged: bool = False) -> Generator[list[LineItem]]:
    """Hold the line lock, yield the items to change, and write them when the block ends."""
    path = line_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_name(path.name + ".lock")):
        read = read_items()
        items = [] if isinstance(read, NoLine) else read
        before = json.dumps(items, indent=1) if skip_unchanged else None
        yield items
        after = json.dumps(items, indent=1)
        if after != before:
            write_text_atomic(path, after + "\n")


def batch_commits(batch: str, *, require_all: bool = False) -> tuple[BatchCommit, ...]:
    """Read the batch commits. For approval, every line must name a commit hash."""
    return tuple(entry.row for entry in _batch_entries(batch, require_all=require_all))


def _batch_entries(batch: str, *, require_all: bool) -> tuple[BatchEntry, ...]:
    if not batch:
        return ()
    try:
        lines = Path(batch).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return ()
    return _parse_batch_entries(lines, require_all=require_all)


def _parse_batch_entries(lines: Iterable[str], *, require_all: bool) -> tuple[BatchEntry, ...]:
    from scripts.production.merge_checkpoint import checkpoint_parser

    parser = checkpoint_parser(batch_item=True, saved_item=True, require_started=False)
    found: list[BatchEntry] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            words = shlex.split(line)
            args = parser.parse_args(words)
        except (CheckpointRefusal, ValueError):
            if require_all:
                return ()
            continue
        values = cast(dict[str, object], vars(args))
        unit, phase, commit = (values[name] for name in ("unit", "phase", "hash"))
        if isinstance(unit, str) and isinstance(phase, str) and isinstance(commit, str) and HASH.fullmatch(commit):
            item = values["list_item"]
            found.append(BatchEntry(BatchCommit(unit, phase, commit), line, item if isinstance(item, str) else ""))
        elif require_all:
            return ()
    return tuple(found)


def places() -> dict[str, Place] | NoLine:
    """The place of each commit in the line; an unreadable line is an empty line."""
    found: dict[str, Place] = {}
    try:
        items = read_items()
        if isinstance(items, NoLine):
            return items
        for number, item in enumerate((row for row in items if not row.get("kept_for")), 1):
            for commit in item["commits"]:
                _ = found.setdefault(commit, Place(number, item["label"], item["label"]))
            for entry in batch_commits(item["batch"]):
                _ = found.setdefault(entry.commit, Place(number, item["label"], f"{entry.unit} {entry.phase}"))
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return found


def place_of(line: dict[str, Place], commit: str) -> Place | None:
    """The first place whose commit names this commit; an item can name a short hash."""
    found = [place for listed, place in line.items() if land_runs.holds(frozenset({listed}), commit)]
    return min(found, key=lambda place: place.number) if found else None


def land_view(repo: Path) -> LandView:
    """Read the lands; one git call for each listed commit finds the commits it carries."""
    running, line = land_runs.running_lands(), places()
    carried_running = frozenset(commit for listed in running for commit in waits_on.carried(repo, listed))
    carried_line: dict[str, Place] = {}
    if not isinstance(line, NoLine):
        for listed, place in sorted(line.items(), key=lambda entry: entry[1].number):
            for commit in waits_on.carried(repo, listed):
                _ = carried_line.setdefault(commit, place)
    return LandView(running, line, land_runs.last_results(), carried_running, carried_line)


def land_state(view: LandView, commit: str) -> LandState:
    """Where a commit is on its way to land: running, at a place in the line, or ended with its newest result."""
    if land_runs.holds(view.running, commit):
        return LandRunning()
    result = land_runs.result_for(view.results, commit)
    failed = result if result is not None and not result["landed"] else None
    place = None if isinstance(view.line, NoLine) else place_of(view.line, commit)
    if place is not None:
        return InLine(place, failed, False)
    if result is not None and result["landed"]:
        return LandEnded(result)
    if land_runs.holds(view.carried_running, commit):
        return LandRunning()
    if (carrier := place_of(view.carried_line, commit)) is not None:
        return InLine(carrier, failed, True)
    if result is not None:
        return LandEnded(result)
    return LineUnused() if isinstance(view.line, NoLine) else NotInLine()


def position(items: list[LineItem], label: str) -> int:
    for index, item in enumerate(items):
        if item["label"] == label:
            return index
    raise Refusal(f"no item {label!r} in the land line")


def check_label(label: str) -> None:
    if not re.fullmatch(r"\S+ \S+", label):
        raise Refusal(f"label {label!r} must contain two words separated by one space")


def check_batch_path(batch: str) -> None:
    if any(character.isspace() for character in batch):
        raise Refusal(f"batch path {batch!r} must have no white space")


def _item_destination(reference: str) -> ListDestination | None:
    match = _ITEM_REFERENCE.fullmatch(reference)
    if match is None or match[1] in (".", "..") or reference.startswith(_FILING_FAILED):
        return None
    return ListDestination(staff.StaffId(match[1]), int(match[2]))


def _item_number(reference: str) -> str:
    """The List item ID of a queue --item, as the trailers and the phase IDs name it: L123."""
    if (match := _ITEM_NUMBER.fullmatch(reference)) is not None:
        return f"L{match[1]}"
    return f"L{destination.number}" if (destination := _item_destination(reference)) is not None else ""


def _item_reference(destination: ListDestination) -> str:
    reference = f"{destination.keeper}/L{destination.number}"
    if _item_destination(reference) is None:
        raise Refusal("Use a List item reference such as keeper/L123.")
    return reference


def _load_list_item(destination: ListDestination) -> list_records.ListItem | None:
    try:
        return list_records.load(destination.keeper, f"L{destination.number}")
    except (OSError, list_records.ListError):
        return None


def _find_list_item(reference: str) -> list_records.ScannedListRow | None:
    if (destination := _item_destination(reference)) is not None:
        identity = f"L{destination.number}"
        if not record_store.saved_path_exists(list_records.folder(destination.keeper) / f"{identity}.md"):
            return None
        try:
            return list_records.ScannedListRow(destination.keeper, list_records.load(destination.keeper, identity))
        except RecursionError as error:
            raise list_records.IncompleteListScan(f"{reference}: {error}") from error
    if (number := _ITEM_NUMBER.fullmatch(reference)) is None:
        return None
    matches = list_records.scan_list_records(only_items=frozenset({f"L{number[1]}"}))
    return matches[0] if len(matches) == 1 else None


def order_producer(item: str) -> str:
    try:
        if not item:
            return staff.list_keeper_id()
        found = _find_list_item(item)
        if found is not None:
            return found.item.producer
        print(f"No unique List item for {item}.", file=sys.stderr)
    except (OSError, ValueError, staff.StaffRefused, list_records.IncompleteListScan) as error:
        print(f"Cannot find the producer for {item}: {error}", file=sys.stderr)
    return ""


def _open_blocking(row: list_records.ScannedListRow | None) -> bool:
    return row is not None and row.item.state != list_records.ItemState.CLOSED and _BLOCKING_TAG in row.item.tags


def _red_fix(row: LineItem) -> bool:
    """A row whose List item is an open merge blocking item fixes a red main."""
    item: str = row.get("item", "")
    return not row.get("order") and bool(item) and _open_blocking(_find_list_item(item))


@lru_cache(maxsize=256)
def _invocation_entry(invocation: str) -> BatchEntry:
    from scripts.production import merge_checkpoint

    if len(invocation.splitlines()) != 1 or invocation.endswith(("\n", "\r")):
        raise Refusal("Give one line of checkpoint arguments.")
    try:
        parser = merge_checkpoint.checkpoint_parser(batch_item=True, saved_item=True)
        words = shlex.split(invocation)
        args = parser.parse_args(words)
        merge_checkpoint.require_unit_arguments(parser, args)
    except CheckpointRefusal as error:
        raise Refusal(str(error)) from error
    values = cast(dict[str, object], vars(args))
    unit, phase, commit = (values[name] for name in ("unit", "phase", "hash"))
    if not (isinstance(unit, str) and isinstance(phase, str) and isinstance(commit, str)
            and len(commit) == 40 and HASH.fullmatch(commit)):
        raise Refusal("Give the unit, phase, and exact checkpoint hash in the invocation.")
    if values["from_child"] or values["checkpoint"] or values["root_self"]:
        raise Refusal("Use the single command for child handoffs.")
    if values["tests_after_merge"]:
        raise Refusal("Use merge-first or bypass on the saved row.")
    item = values["list_item"]
    refusal = ""
    if isinstance(trial := values["review_trial"], str):
        try:
            _ = merge_checkpoint.review_numbers(trial)
        except CheckpointRefusal as error:
            refusal = str(error)
    return BatchEntry(BatchCommit(unit, phase, commit), shlex.join(words), item if isinstance(item, str) else "", refusal)


def _new_invocation_entry(invocation: str) -> BatchEntry:
    entry = _invocation_entry(invocation)
    if entry.review_trial_refusal:
        raise Refusal(entry.review_trial_refusal)
    return entry


def _request_entry(row: LineItem) -> BatchEntry | None:
    invocation = row.get("invocation", "")
    if not invocation:
        return None
    try:
        if "--bump" in invocation:
            invocation = shlex.join(_ordinary_words(row))
        return _invocation_entry(invocation)
    except (Refusal, ValueError):
        return None


def _request_row(row: LineItem) -> BatchCommit | None:
    entry = _request_entry(row)
    return entry.row if entry is not None else None


def _target(row: LineItem) -> tuple[str, str, str]:
    return row.get("destination", ""), row.get("branch", ""), row.get("policy", "")


def _free(row: LineItem) -> None:
    if group_id := row.get("claimed_by"):
        raise Refusal(f"Group {group_id} claims {row['label']}.")


def _check_change(row: LineItem) -> None:
    if unit := row.get("kept_for"):
        raise Refusal(f"No change waits at {row['label']}. The place is kept for the next change of {unit}.")


def _item_numbers(row: LineItem) -> set[str]:
    return {number for item in row.get("items") or [row.get("item", "")] if (number := _item_number(item))}


def _kept_place(row: LineItem, returned: str) -> tuple[LineItem, ...]:
    """The row that keeps the place of a returned change, or no row when the change has no kept place.

    A second return in sequence and a return that the line asked for keep no place (nate, Dec 23, List 408).
    The time limit starts at the return.
    """
    settings = conf.read("build_admission")
    keys = "replace_after_fail.max_times", "replace_after_fail.time_limit_minutes"
    # Without the two keys no place is kept, as in the build line.
    limit, minutes = (map(settings.whole, keys) if settings.values().keys() >= set(map(settings.effective_key, keys))
                      else (0, 0))
    returns = row.get("returns", 0) + 1
    if row.get("return_requested") or returns > limit or (request := _request_row(row)) is None:
        return ()
    until = datetime.fromisoformat(returned) + timedelta(minutes=minutes)
    if until <= datetime.now(timezone.utc):
        return ()
    destination, branch, policy = _target(row)
    kept = LineItem(label=row["label"], batch="", commits=[], added=row["added"], item=row.get("item", ""),
                    items=row.get("items", []), request_id=uuid4().hex, destination=destination, branch=branch,
                    policy=policy, kept_for=request.unit, returns=returns,
                    kept_until=until.isoformat(timespec="seconds"))
    if moved := row.get("moved"):
        kept["moved"] = moved
    return (kept,)


def _can_take(kept: LineItem, new: LineItem, unit: str) -> bool:
    return kept.get("kept_for") == unit and _target(kept)[:2] == _target(new)[:2]


def _own_kept_place(items: list[LineItem], new: LineItem, unit: str) -> int | None:
    """The kept place that a new row takes: the place of its own label first, then of its unit and List item."""
    owned = [index for index, row in enumerate(items) if _can_take(row, new, unit)]
    same_item = (index for index in owned if _item_numbers(items[index]) & _item_numbers(new))
    return next((index for index in owned if items[index]["label"] == new["label"]), next(same_item, None))


def add(label: str, *, batch: str = "", commits: list[str] | None = None, item: str = "",
        invocation: str = "", destination: str = "", branch: str = "", policy: str = "", replace: bool = False,
        approved_by: str | None = None) -> None:
    check_label(label)
    commits = [] if commits is None else commits
    request = None
    row_items: tuple[str, ...] = ()
    if item:
        if (match := _ITEM_NUMBER.fullmatch(item)) is not None:
            item = f"L{match[1]}"
        elif _item_destination(item) is None:
            raise Refusal("Use a List item reference such as L123 or keeper/L123.")
    if invocation:
        entry = _new_invocation_entry(invocation)
        request = entry.row
        if not all(value.strip() for value in (destination, branch, policy)) or batch:
            raise Refusal("Give destination, branch, and policy with an invocation. Use one checkpoint per row.")
        if commits and commits != [request.commit]:
            raise Refusal("The row commit must match the invocation.")
        commits = [request.commit]
        invocation = entry.invocation
        row_items = _resolve_row_items(destination, branch, entry, item)
    elif destination or branch or policy or replace:
        raise Refusal("Give --invocation for a checkpoint request.")
    check_batch_path(batch)
    batch_path = str(Path(batch).resolve()) if batch else ""
    check_batch_path(batch_path)
    if batch_path and not batch_commits(batch_path):
        raise Refusal(f"batch file {batch} names no commit")
    if not batch_path and not commits:
        raise Refusal("give --batch or --commit")
    bad = [commit for commit in commits if not HASH.fullmatch(commit)]
    if bad:
        raise Refusal(f"not a commit hash: {', '.join(bad)}")
    row: LineItem = {"label": label, "batch": batch_path, "commits": commits, "held_on": [], "request_id": uuid4().hex,
                     "added": datetime.now(timezone.utc).isoformat(timespec="seconds"), "item": "",
                     "invocation": invocation, "destination": destination, "branch": branch, "policy": policy,
                     "approval": None, "claimed_by": ""}
    if row_items:
        row["items"] = list(row_items)
    if approved_by is not None:
        _store_approval(row, approved_by)
    ended_bypass = False
    with _reconciled() as (items, _groups):
        if replace:
            _reopen_claim(items, label)
        pending = pending_urgents()
        _check_urgent_owner(pending, destination, branch, request)
        if any(item["label"] == label for item in pending):
            raise Refusal(f"The urgent claim already owns {label}.")
        found = _find_list_item(item) if item else None
        if item:
            row["item"] = _item_reference(found.destination) if found is not None else item
        if not replace:
            # A kept place holds back no other row, so a place that this row cannot take gives up its label.
            unit = request.unit if request is not None else ""
            for entry in [entry for entry in items if entry["label"] == label and entry.get("kept_for")
                          and not _can_take(entry, row, unit)]:
                _remove_request(items, entry, "withdraw")
        previous = (position(items, label) if replace else
                    _own_kept_place(items, row, request.unit) if request is not None else None)
        if previous is not None:
            replaced = items[previous]
            _free(replaced)
            if returns := replaced.get("returns"):
                row["returns"] = returns
            if moved := replaced.get("moved"):
                row["moved"] = moved
            same_commit = _row_commits(replaced, require_all=False) == set(commits)
            if proof := replaced.get("order"):
                # nate named the change for Merge first, and one exact commit for a bypass.
                if same_commit or proof["kind"] == OrderKind.FIRST:
                    _check_order(row)
                    row["order"] = proof
                else:
                    ended_bypass = True
            row["held_on"] = [hold for hold in replaced.get("held_on", [])
                              if same_commit or not hold.startswith(_ANCESTOR_HOLD)]
        if any(entry["label"] == label and index != previous for index, entry in enumerate(items)):
            raise Refusal(f"item {label!r} is already in the land line")
        if request is not None and any(index != previous and _target(entry)[:2] == (destination, branch)
                              and _request_row(entry) == request for index, entry in enumerate(items)):
            raise Refusal("This checkpoint already has a row for the destination branch.")
        if previous is not None and not replace and _open_blocking(found):
            # The row gets a place of its own, so the kept place ends.
            _remove_request(items, items[previous], "withdraw")
            _ = row.pop("moved", None)
            previous = None
        if previous is None and _open_blocking(found):
            fixes: list[LineItem] = []
            others: list[LineItem] = []
            for entry in items:
                (fixes if _open_blocking(_find_list_item(entry.get("item", ""))) else others).append(entry)
            items[:] = [*fixes, row, *others]
        elif previous is None:
            items.append(row)
        else:
            _remove_request(items, items[previous], "replace", (row,))
    if ended_bypass:
        print(f"The bypass order of {label} was for the replaced commit, so it ended. nate must say it again for the new commit.",
              file=sys.stderr)
    _wake_order(row)


def _person_words(words: str, tab: str, at: str) -> PersonWords:
    session = staff.caller_identity()
    if not all(value.strip() for value in (words, tab, at, session)):
        raise Refusal("Give the exact words, tab and time from an identified session.")
    return PersonWords(words=words, tab=tab, at=at, session=session)


def move(label: str, *, place: int, words: str, tab: str, at: str) -> None:
    """Move a free row to a place of `list`. Only nate's words move a row (List 408)."""
    proof = _person_words(words, tab, at)
    if place < 1:
        raise Refusal("Give a place from 1.")
    with _reconciled() as (items, _groups):
        index = position(items, label)
        item = items[index]
        _free(item)
        _check_change(item)
        from_place = sum(1 for row in items[:index] if not row.get("kept_for")) + 1
        _ = items.pop(index)
        # A kept place has no number.
        numbered = [other for other, row in enumerate(items) if not row.get("kept_for")]
        to_place = min(place, len(numbered) + 1)
        item["moved"] = LineMove(**proof, from_place=from_place, to_place=to_place)
        items.insert(numbered[to_place - 1] if to_place <= len(numbered) else len(items), item)


def withdraw(label: str) -> None:
    with _reconciled() as (items, _groups):
        _reopen_claim(items, label)
        index = position(items, label)
        _free(items[index])
        _remove_request(items, items[index], "withdraw")


def remove(label: str) -> None:
    withdraw(label)


def revert_commands(row: LineItem, merge: str, unit: str, phase: str, item: str) -> str:
    destination, branch, policy = _target(row)
    ref = f"revert-{merge[:12]}"
    label = f"{unit} {ref}"
    queue = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/land_queue.py"'
    invocation = [unit, phase]
    add = ["add", label, "--destination", destination, "--branch", branch, "--policy", policy]
    if item:
        add.extend(("--item", item))
    return "\n".join((
        "# Use a clean unit checkout. Set REVIEW_TRIAL from the new review.",
        "# Set WORDS, TAB and AT from a new bypass order.",
        "git fetch origin",
        shlex.join(["git", "switch", "-c", ref, f"origin/{branch}"]),
        shlex.join(["git", "revert", "--no-edit", "-m", "1", merge]),
        shlex.join(["git", "push", "origin", f"HEAD:refs/heads/{ref}"]),
        'hash=$(git rev-parse HEAD)',
        'started=$(date -u +%FT%TZ)',
        '''invocation=$("$HOME/.claude/scripts/lib/py" -c 'import shlex,sys; print(shlex.join(sys.argv[1:]))' '''
        + f'{shlex.join(invocation)} "$hash" --started "$started" --review-trial "${{REVIEW_TRIAL:?}}" --delivers "Revert {merge}")',
        f'{queue} {shlex.join(add)} --invocation "$invocation"',
        f'{queue} {OrderKind.BYPASS} {shlex.quote(label)} '
        + '--words "${WORDS:?}" --tab "${TAB:?}" --at "${AT:?}"',
    ))


def urgent_label(row: LineItem) -> str:
    if not (proof := row.get("order")):
        return f"the fix of main {row['label']}"
    title = TITLES[proof["kind"]]
    return f"{title} of {row['label']}"


def _check_order(row: LineItem) -> None:
    from scripts.production import merge_checkpoint

    entry = _claim_request(row)
    if entry is None or entry.review_trial_refusal:
        raise Refusal("Order one checkpoint with a valid saved invocation.")
    args = merge_checkpoint.checkpoint_parser(batch_item=True, saved_item=True).parse_args(shlex.split(entry.invocation))
    if (cast(bool, args.shrink) or cast(bool, args.as_built) or not cast(str, args.review_trial)
            or not (cast(str, args.delivers) or "").strip()):
        raise Refusal("An order needs a code checkpoint with a review trial and a delivery.")


def order(label: str, kind: OrderKind, words: str, tab: str, at: str) -> None:
    proof = _person_words(words, tab, at)
    with _reconciled(skip_unchanged=True) as (items, groups):
        _reopen_claim(items, label)
        row = items[position(items, label)]
        _check_change(row)
        _check_order(row)
        if group_id := row.get("claimed_by"):
            group = groups[group_id]
            if _publishing(group):
                raise Refusal(f"Group {group_id} pushes now and cannot return {label}.")
        row["order"] = UrgentOrder(**proof, kind=kind)
    _wake_order(row)


def _wake_order(row: LineItem) -> None:
    if (proof := row.get("order")) and ready_order(row):
        wake_merge_units({_target(row)[0]}, urgent_label(row), key=f"merge-order-{_request_id(row)}",
                         instruction=f"Run take-{proof['kind']} now, also while your group runs.")


def return_member(label: str) -> str:
    """Ask the group that claims the row to return it at its next step, and give the group ID (group 8, Dec 12).

    A group in its first test run or push validation stops it and returns the row at once (List 5821).
    A group that publishes the row now cannot return it.
    """
    with _reconciled() as (items, groups):
        row = items[position(items, label)]
        if not (group_id := row.get("claimed_by")):
            raise Refusal(f"No group claims {label}. Use withdraw.")
        if (group := groups.get(group_id)) is not None and _publishes(group, _group_line_rows(items, group), row):
            raise Refusal(f"Group {group_id} publishes {label} now and cannot return it.")
        row["return_requested"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return group_id


def return_requests(group: merge_group_record.GroupRecord) -> frozenset[BatchCommit]:
    """The members of the group that the line asks it to return."""
    items = read_items()
    if isinstance(items, NoLine):
        return frozenset()
    return frozenset(member for member, row in _group_line_rows(items, group).items() if row.get("return_requested"))


def _publishing(group: merge_group_record.GroupRecord) -> bool:
    from scripts.production.merge_group_record import Step

    return group.step in (Step.PUSHING, Step.PUSHED, Step.PROMOTING, Step.PROMOTED, Step.COMPLETING)


def _publishes(group: merge_group_record.GroupRecord, claimed: Mapping[BatchCommit, LineItem], row: LineItem) -> bool:
    """Whether the group is past the last step that can return this row."""
    from scripts.production import merge_bisect

    if not _publishing(group):
        return False
    action = None if group.plan is None else merge_bisect.next_action(group.plan)
    if not isinstance(action, merge_bisect.Publish):
        return True
    return any(claimed.get(member.row) is row for member in group.members_for_run_rows(action.rows))


@contextmanager
def publication_without_returns(group: merge_group_record.GroupRecord, rows: frozenset[BatchCommit]
                                ) -> Generator[frozenset[BatchCommit]]:
    """Give the rows that the line asks back, and keep new requests out while the caller saves its publishing step."""
    with edited(skip_unchanged=True) as items:
        if open_order(items, group.pinned.production, group.pinned.merge_branch):
            raise BatchStopped()
        yield frozenset(member for member, row in _group_line_rows(items, group).items()
                        if member in rows and row.get("return_requested"))


def _row_commits(row: LineItem, *, require_all: bool = True) -> set[str]:
    batch = row["batch"]
    entries = batch_commits(batch, require_all=require_all)
    if require_all and batch and not entries:
        return set()
    return {*row["commits"], *(entry.commit for entry in entries)}


def _store_approval(row: LineItem, by: str, *, commit: str | None = None) -> None:
    if not by.strip():
        raise Refusal("Name the producer who gave the go.")
    commits = _row_commits(row)
    if len(commits) != 1 or (commit is not None and commit not in commits):
        raise Refusal(f"The approval commit must match the exact commit of {row['label']}.")
    checkpoint, = commits
    if (prior := row.get("approval")) is None or (prior["by"], prior["commit"]) != (by, checkpoint):
        row["approval"] = {"by": by, "commit": checkpoint, "time": datetime.now(timezone.utc).isoformat()}


def approve(label: str, commit: str, by: str) -> None:
    """Store the producer's go for the exact checkpoint hash."""
    with _reconciled() as (items, _groups):
        row = items[position(items, label)]
        _free(row)
        _check_change(row)
        pending = pending_urgents()
        destination, branch, _ = _target(row)
        _check_urgent_owner(pending, destination, branch, _request_row(row))
        if not row.get("invocation"):
            for urgent in pending:
                target, target_branch, _ = _target(urgent)
                if (destination in ("", target) and branch in ("", target_branch)
                        and any(land_runs.holds(urgent["commits"], saved) for saved in _row_commits(row))):
                    raise Refusal(f"The urgent claim already owns a checkpoint of {label}.")
        _store_approval(row, by, commit=commit)


def _expand_checkpoint(entry: BatchEntry, checkout: Path) -> str:
    from scripts.production.merge_checkpoint import checkpoint_parser, git

    short = entry.row.commit
    result = git(checkout, "rev-parse", "--verify", f"{short}^{{commit}}")
    exact = result.stdout.strip()
    if result.returncode or len(exact) != 40 or not exact.startswith(short):
        raise Refusal(f"Use the full hash for {short} in the old batch file.")
    words = shlex.split(entry.invocation)
    parser = checkpoint_parser(batch_item=True, saved_item=True)
    expected = vars(parser.parse_args(words)) | {"hash": exact}
    for index, word in enumerate(words):
        if word == short:
            updated = [*words[:index], exact, *words[index + 1:]]
            if vars(parser.parse_args(updated)) == expected:
                return shlex.join(updated)
    raise Refusal(f"Use the full hash for {short} in the old batch file.")


def migrate(label: str, *, destination: str, branch: str, policy: str, invocation: str = "") -> None:
    """Convert one free legacy row to exact checkpoint requests."""
    if not all(value.strip() for value in (destination, branch, policy)):
        raise Refusal("Give the destination, branch, and policy for the old row.")
    with _reconciled(skip_unchanged=True) as (items, _groups):
        index = position(items, label)
        row = items[index]
        if row.get("invocation"):
            _check_urgent_owner(pending_urgents(), *_target(row)[:2], _request_row(row))
            return
        _free(row)
        _check_change(row)
        check_label(label)
        if row["batch"]:
            if invocation:
                raise Refusal("Put each invocation in the old batch file.")
            batch = _batch_entries(row["batch"], require_all=True)
            if not batch:
                raise Refusal("The old batch needs a readable invocation for every commit.")
            checkout = None
            if any(len(entry.row.commit) < 40 for entry in batch):
                from scripts.production.production_doc import read_production

                try:
                    production = read_production(destination)
                except (CheckpointRefusal, staff.StaffRefused) as error:
                    raise Refusal(str(error)) from error
                if production.merge_branch != branch:
                    raise Refusal(f"The destination branch is {production.merge_branch}.")
                checkout = production.checkout
            entries = tuple(_new_invocation_entry(
                _expand_checkpoint(entry, checkout) if checkout is not None and len(entry.row.commit) < 40
                else entry.invocation.strip()) for entry in batch)
        else:
            if not invocation or len(set(row["commits"])) != 1:
                raise Refusal("Supply --invocation for a legacy row with one commit.")
            entries = (_new_invocation_entry(invocation),)
        commits = {entry.row.commit for entry in entries}
        if len(commits) != len(entries):
            raise Refusal("The old batch must contain one invocation per commit.")
        for commit in row["commits"]:
            if not HASH.fullmatch(commit) or sum(full.startswith(commit) for full in commits) != 1:
                raise Refusal(f"The old row needs an invocation for {commit}.")

        pending = pending_urgents()
        labels = {item["label"] for item in items}
        labels.update(item["label"] for item in pending)
        queued = {_request_row(item) for item in items if _target(item)[:2] == (destination, branch)}
        converted: list[LineItem] = []
        for number, entry in enumerate(entries, 1):
            request = entry.row
            _check_urgent_owner(pending, destination, branch, request)
            new_label = label if number == 1 else f"{label}-{number}"
            if number > 1 and new_label in labels:
                raise Refusal(f"Item {new_label!r} is already in the land line.")
            if request in queued:
                raise Refusal(f"Checkpoint {request.commit} already has a row for the destination branch.")
            converted.append({**row, "label": new_label, "batch": "", "commits": [request.commit],
                              "request_id": uuid4().hex,
                              "invocation": entry.invocation, "destination": destination, "branch": branch,
                              "policy": policy, "approval": None, "claimed_by": "",
                              "item": entry.item or row.get("item", "")})
        _remove_request(items, row, "migrate", tuple(converted))


def _groups() -> dict[str, merge_group_record.GroupRecord]:
    from scripts.production import merge_group_record

    return merge_group_record.active()


def _remove_request(items: list[LineItem], row: LineItem, action: str, replacement: tuple[LineItem, ...] = ()) -> None:
    _remove_recorded_rows(items, {_request_id(row): replacement}, action=action)


def _remove_recorded_rows(items: list[LineItem], changes: Mapping[str, tuple[LineItem, ...]], *,
                          action: str) -> None:
    """Save the disposition before removing or replacing any row."""
    if not changes:
        return
    affected: list[tuple[LineItem, str, tuple[LineItem, ...]]] = []
    kept: list[LineItem] = []
    with cancellation.deferred_stops():
        for row in items:
            cancellation.check()
            request_id = _request_id(row)
            replacement = changes.get(request_id)
            if replacement is None:
                kept.append(row)
            else:
                affected.append((row, request_id, replacement))
                kept.extend(replacement)
        if not affected:
            return
        if action:
            receipt = json.dumps(
                {"action": action, "rows": [
                    {"removed": {**row, "request_id": request_id}, "request_ids": [request_id],
                     "batch_members": batch_commits(row["batch"]),
                     "replacement": replacement} for row, request_id, replacement in affected
                ]}, sort_keys=True,
            ) + "\n"
            digest = hashlib.sha256(receipt.encode()).hexdigest()
            write_text_atomic(land_runs.state_dir() / "queue-dispositions" / f"{digest}.json", receipt)
    items[:] = kept


def _remove_completed_rows(items: list[LineItem], group: merge_group_record.GroupRecord, *, preview: bool) -> None:
    from scripts.production import merge_bisect

    sent_back = (merge_bisect.Outcome.SENT_BACK, merge_bisect.Outcome.NEEDS_REBASE)
    returned = {member.row for member in group.members if member.outcome in sent_back}
    times = {entry.row: entry.time for entry in group.returns}
    changes: dict[str, tuple[LineItem, ...]] = {
        member.request_id: () for member in group.members
        if member.request_id and member.outcome in (merge_bisect.Outcome.MERGED, *sent_back)}
    for member, row in _group_line_rows(items, group).items():
        if member not in returned:
            continue
        if row.get("order"):
            row["request_id"] = uuid4().hex
            row["claimed_by"] = ""
            _ = row.pop("return_requested", None)
        else:
            changes[_request_id(row)] = _kept_place(row, times.get(member) or datetime.now(timezone.utc).isoformat())
    _remove_recorded_rows(items, changes, action="" if preview else group.group_id)


def _group_line_rows(items: list[LineItem], group: merge_group_record.GroupRecord) -> dict[BatchCommit, LineItem]:
    members = {member.request_id: member.row for member in group.members if member.request_id}
    return {members[request_id]: row for row in items if (request_id := _request_id(row)) in members}


def _save_ancestor_hold(row: LineItem, ancestor: str) -> None:
    row["held_on"] = list(dict.fromkeys((*row.get("held_on", ()), f"{_ANCESTOR_HOLD}{ancestor}")))


def _retain_group_rows(items: list[LineItem], group: merge_group_record.GroupRecord) -> bool:
    from scripts.production import merge_bisect

    retained = _group_line_rows(items, group)
    if any(member.row not in retained for member in group.members if member.outcome is merge_bisect.Outcome.PENDING):
        return False
    plan = group.plan
    held = {member.row for member in group.members if member.outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR}
    if not held:
        return True
    if plan is None:
        return False
    ancestors = {plan.row_commits[decision.row]: plan.row_commits[decision.with_rows[0]]
                 for decision in plan.decided if decision.outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR}
    for row in held:
        if row not in retained or (ancestor := ancestors.get(row.commit)) is None:
            return False
        _save_ancestor_hold(retained[row], ancestor)
    return True


def _reconcile(items: list[LineItem], groups: dict[str, merge_group_record.GroupRecord], *, preview: bool = False) -> None:
    from scripts.production import merge_bisect, merge_group_record

    # The cached group ID locates archived records. The saved request ID proves ownership.
    for group_id in {owner for row in items if (owner := row.get("claimed_by"))} - groups.keys():
        try:
            groups[group_id] = merge_group_record.load(group_id)
        except FileNotFoundError:
            continue
    for group in groups.values():
        _remove_completed_rows(items, group, preview=preview)
    owners = {member.request_id: group.group_id
              for group in groups.values() if group.step is not merge_group_record.Step.DONE
              for member in group.members if member.request_id and member.outcome in (
                  merge_bisect.Outcome.PENDING, merge_bisect.Outcome.HELD_WITH_ANCESTOR)}
    for row in items:
        request_id = _request_id(row)
        owner = owners.get(request_id, "")
        if owner or row.get("claimed_by"):
            row["claimed_by"] = owner
        if owner:
            row["request_id"] = request_id


def preview_groups(items: list[LineItem], groups: dict[str, merge_group_record.GroupRecord]) -> None:
    """Update the display data without writes."""
    _reconcile(items, groups, preview=True)


@contextmanager
def _reconciled(*, skip_unchanged: bool = False) -> Generator[tuple[list[LineItem], dict[str, merge_group_record.GroupRecord]]]:
    refusal: Refusal | None = None
    with edited(skip_unchanged=skip_unchanged) as items:
        _reconcile_urgent(items)
        groups = _groups()
        _reconcile(items, groups)
        for row in items:
            if (row.get("held_on") and (proof := row.get("order"))
                    and proof["kind"] == OrderKind.FIRST and ready_order(row)):
                row["held_on"] = []
                _wake_order(row)
        try:
            yield items, groups
        except Refusal as error:
            refusal = error
    if refusal is not None:
        raise refusal


def _approved(row: LineItem) -> bool:
    approval = row.get("approval")
    return (approval is not None and bool(approval["by"].strip()) and not row.get("claimed_by")
            and _row_commits(row) == {approval["commit"]})


def _ready(row: LineItem) -> bool:
    """nate, Dec 11 (List 2467): no row waits for a producer go before its claim and test run."""
    return not row.get("claimed_by") and not row.get("kept_for")


def _claim_request(row: LineItem) -> BatchEntry | None:
    entry = _request_entry(row)
    if (entry is not None and not row["batch"] and row["commits"] == [entry.row.commit]
            and all(value.strip() for value in _target(row))):
        return entry
    return None


class _ClaimEntry(NamedTuple):
    entry: BatchEntry
    # The saved List items of the row. A row from before List 2467 one source gets them here once.
    items: tuple[str, ...]


def _checked_claim_request(row: LineItem) -> _ClaimEntry | str:
    """The claim entry of a row, or why the row stays out of every group."""
    from scripts.production.merge_checkpoint import check_queued_checkpoint, validate_queued_checkpoint

    entry = _claim_request(row)
    if entry is None:
        return "invalid checkpoint request or missing destination, branch, or policy"
    if entry.review_trial_refusal:
        return entry.review_trial_refusal
    if row.get("order"):
        return _ClaimEntry(entry, ())
    destination, branch, _ = _target(row)
    try:
        if saved := tuple(row.get("items", ())):
            _ = check_queued_checkpoint(entry.row.unit, destination, branch, entry.invocation)
            return _ClaimEntry(entry, saved)
        return _ClaimEntry(entry, validate_queued_checkpoint(entry.row.unit, destination, branch, entry.invocation,
                                                             list_item=_item_number(row.get("item", ""))))
    except (CheckpointRefusal, OSError, ValueError, staff.StaffRefused) as error:
        return f"{entry.row.unit}: {error}"


def _resolve_row_items(destination: str, branch: str, entry: BatchEntry, item: str) -> tuple[str, ...]:
    """Fetch the commit of a new row and resolve its List items once, with the queue --item.

    Raise Refusal when they are not clear.
    """
    from scripts.production.merge_checkpoint import fetch_queued_commit, validate_queued_checkpoint

    _ = fetch_queued_commit(destination, entry.invocation)
    try:
        return validate_queued_checkpoint(entry.row.unit, destination, branch, entry.invocation,
                                          list_item=_item_number(item))
    except (CheckpointRefusal, OSError, ValueError, staff.StaffRefused) as error:
        raise Refusal(f"{entry.row.unit}: {error}") from error


def _return_bad_review_trial(items: list[LineItem], row: LineItem, entry: BatchEntry) -> None:
    unit, phase, commit = entry.row
    reason = entry.review_trial_refusal
    land_runs.record_result(commit=commit, production=_target(row)[0], unit=unit, phase=phase,
                            landed=False, step="input", state="returned", detail=reason)
    _remove_request(items, row, "withdraw")
    print(f"send {unit}: phase {phase} ({commit[:12]}): {reason}", file=sys.stderr, flush=True)


def _claim_file(destination: str, branch: str, lines: str) -> Path:
    digest = hashlib.sha256(json.dumps([destination, branch, lines]).encode()).hexdigest()
    return land_runs.state_dir().absolute() / "groups" / "claims" / f"{digest}.txt"


def _saved_claim(group: merge_group_record.GroupRecord) -> Claim:
    """Restore the batch from the saved group under the queue lock."""
    lines = "".join(f"{member.line}\n" for member in group.members)
    path = _claim_file(group.pinned.production, group.pinned.merge_branch, lines)
    try:
        saved = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        write_text_atomic(path, lines)
    else:
        if saved != lines:
            raise Refusal(f"The batch file differs from the saved members of {group.group_id}.")
    return Claim(group.group_id, path, group.pinned.production)


def _fetch_queued_commits(serves: Callable[[str], bool]) -> None:
    """Fetch the missing unit commits of ready rows before the claim takes the queue lock.

    A failed fetch changes nothing here: the row check under the lock then refuses that row alone.
    """
    from scripts.production.merge_checkpoint import fetch_queued_commit

    read = read_items()
    if isinstance(read, NoLine):
        return
    for row in read:
        if (_ready(row) and not row.get("order") and serves(_target(row)[0])
                and (entry := _claim_request(row)) is not None):
            _ = fetch_queued_commit(_target(row)[0], entry.invocation)


def claim_group(*, retry_filing: RetryFiling | None = None, destination: tuple[str, str] | None = None,
                requested: Collection[BatchCommit] = (), announce: bool = False) -> Claim | None:
    """Claim compatible ready rows in line order for the productions the caller serves.

    With a destination, the claim reads only the rows of that destination and branch.
    """
    from scripts.production import merge_group_record

    serves = _caller_serves()
    _fetch_queued_commits(serves)
    with _reconciled() as (items, groups):
        _release_finished_groups(items, groups, retry_filing=retry_filing)
        # A group stopped by a remote with no connection runs again at the next line pass, with no hand step (List 2831).
        if destination is None and not requested and (rerun := _rerun_group(groups, serves)) is not None:
            if _defer(items, (rerun.pinned.production, rerun.pinned.merge_branch), announce):
                return None
            return _saved_claim(rerun)
        pending = pending_urgents()
        eligible: list[tuple[LineItem, _ClaimEntry]] = []
        refusals: dict[BatchCommit, str] = {}
        returned: set[BatchCommit] = set()
        with _check_holds(items, retry_filing) as held:
            for row in tuple(items):
                if (not serves(_target(row)[0]) or not _ready(row) or held(row)
                        or row.get("order") or _red_fix(row)):
                    continue
                entry = _claim_request(row)
                if entry is not None and entry.review_trial_refusal:
                    if not _urgent_owns(pending, *_target(row)[:2], entry.row):
                        _return_bad_review_trial(items, row, entry)
                        if destination == _target(row)[:2]:
                            returned.add(entry.row)
                    continue
                claim = _checked_claim_request(row)
                if isinstance(claim, str):
                    if entry is not None:
                        refusals[entry.row] = claim
                elif not _urgent_owns(pending, *_target(row)[:2], claim.entry.row):
                    eligible.append((row, claim))
        # Each destination claims its own first eligible rows; a row of another destination holds none of them.
        candidates = [(row, claim) for row, claim in eligible if destination is None or _target(row)[:2] == destination]
        if destination is None:
            # A destination with an open group holds only its own rows; the claim takes the next destination (group 52, Dec 14).
            blocked = {place for place in {_target(row)[:2] for row, _ in candidates}
                       if _recoverable_group(groups, place) is not None}
            candidates = [(row, claim) for row, claim in candidates if _target(row)[:2] not in blocked] or candidates
        target = _target(candidates[0][0]) if candidates else ("", "", "")
        if candidates and _defer(items, target[:2], announce):
            return None
        if not candidates and announce:
            _announce_order(items, serves)
        rows = [(row, claim) for row, claim in candidates if _target(row) == target]
        selected: set[BatchCommit] = {claim.entry.row for _, claim in rows} if destination == target[:2] else set()
        # A requested row that fails its own check stays in the line with its reason. It holds no other row.
        refused = tuple(refusals[request] for request in requested if request not in selected and request in refusals)
        if missing := [request.commit for request in requested
                       if request not in selected and request not in refusals and request not in returned]:
            raise Refusal(f"Checkpoints outside the next group: {', '.join(missing)}.")
        if not rows or (requested and destination != target[:2]):
            if refused:
                raise Refusal("; ".join(refused))
            return None
        # A group of another destination does not hold this claim (List 2467).
        if recovery := _recoverable_group(groups, target[:2]):
            raise Refusal(f"Run group {recovery.group_id} before claiming another group.")
        members: list[merge_group_record.Member] = []
        for row, claim in rows:
            approval = row.get("approval") if _approved(row) else None
            by, commit = (approval["by"], approval["commit"]) if approval is not None else ("", "")
            # A row from before List 2467 one source keeps the items that the claim resolved for it.
            if claim.items and not row.get("items"):
                row["items"] = list(claim.items)
            entry = claim.entry
            item = entry.item or row.get("item", "")
            members.append(merge_group_record.Member(entry.row, entry.invocation, item, row["label"],
                                                     by, commit, request_id=_request_id(row), items=claim.items))
        lines = "".join(f"{member.line}\n" for member in members)
        production, branch, policy = target
        batch = _claim_file(production, branch, lines)
        write_text_atomic(batch, lines)
        pinned = merge_group_record.Pinned(branch, production, policy, "", "")
        group = merge_group_record.create(members, pinned)
        groups[group.group_id] = group
        _reconcile(items, groups)
        return Claim(group.group_id, batch, production, refused)


def _urgent_path() -> Path:
    return land_runs.state_dir() / "bump-claim.json"


def _read_urgents() -> dict[str, UrgentClaim]:
    try:
        saved = cast(Mapping[str, object], json.loads(_urgent_path().read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    # Older queues stored one claim directly.
    if "row" in saved:
        claim = cast(UrgentClaim, saved)
        return {} if claim["merged"] or claim.get("released") else {_urgent_id(claim): claim}
    return cast(dict[str, UrgentClaim], saved)


def _active_urgents() -> dict[str, UrgentClaim]:
    return {key: claim for key, claim in _read_urgents().items() if "returned" not in claim}


def pending_urgents() -> list[LineItem]:
    return [claim["row"] for claim in _active_urgents().values()]


def _waiting_urgents() -> list[UrgentClaim]:
    """The active claims without a Kill. The line does not wait for a killed claim."""
    return [claim for claim in _active_urgents().values() if not killed(_urgent_id(claim))]


def pending_urgent(destination: str) -> LineItem | None:
    return next((row for claim in _waiting_urgents() if _target(row := claim["row"])[0] == destination), None)


def _urgent_owns(pending: Collection[LineItem], destination: str, branch: str, request: BatchCommit | None) -> bool:
    return request is not None and any(_target(row)[:2] == (destination, branch) and _request_row(row) == request
                                       for row in pending)


def _check_urgent_owner(pending: Collection[LineItem], destination: str, branch: str, request: BatchCommit | None) -> None:
    if request is not None and _urgent_owns(pending, destination, branch, request):
        raise Refusal(f"The urgent claim already owns checkpoint {request.commit}.")


def _urgent_id(claim: UrgentClaim) -> str:
    # Preserve the arguments of a claim that an older command emitted.
    return claim.get("claim_id") or hashlib.sha256(json.dumps(claim["row"], sort_keys=True).encode()).hexdigest()


def _merge_kind(row: LineItem) -> MergeKind:
    return MergeKind(proof["kind"]) if (proof := row.get("order")) else MergeKind.FIX


def _claim_kind(row: LineItem) -> OrderKind:
    return OrderKind.FIRST if _merge_kind(row) == MergeKind.FIRST else OrderKind.BYPASS


def _urgent_words(claim: UrgentClaim) -> list[str]:
    row = claim["row"]
    words = _ordinary_words(row)
    options_end = words.index("--") if "--" in words else len(words)
    if _claim_kind(row) == OrderKind.BYPASS:
        words.insert(options_end, "--tests-after-merge")
    return ["--production", row.get("destination", ""), "--claim", _urgent_id(claim), *words]


def _save_urgent(claim: UrgentClaim) -> None:
    claims = _read_urgents()
    key = _urgent_id(claim)
    if claim["merged"] or claim.get("released"):
        del claims[key]
    else:
        claims[key] = claim
    write_text_atomic(_urgent_path(), json.dumps(claims) + "\n")


def _reconcile_urgent(items: list[LineItem]) -> None:
    for claim in _read_urgents().values():
        _reconcile_claim(items, claim)


def _claim_place(items: list[LineItem], claim: UrgentClaim) -> int:
    """The place before the next row that was behind the claimed row, else after the last row that was before it."""
    index = claim.get("index", 0)
    if (line := claim.get("line")) is None:
        # An older command saved the claim.
        return index
    places = {_request_id(row): place for place, row in enumerate(items)}
    behind = next((places[request_id] for request_id in line[index:] if request_id in places), None)
    if behind is not None:
        return behind
    return next((places[request_id] + 1 for request_id in reversed(line[:index]) if request_id in places), 0)


def _reconcile_claim(items: list[LineItem], claim: UrgentClaim) -> None:
    if (returned := claim.get("returned")) is None:
        _remove_request(items, claim["row"], f"urgent {_urgent_id(claim)}")
        return
    request_id = _request_id(claim["row"])
    if all(_request_id(row) != request_id for row in items):
        returned["request_id"] = request_id
        items.insert(_claim_place(items, claim), returned)
        write_text_atomic(line_path(), json.dumps(items, indent=1) + "\n")
    _save_urgent({**claim, "released": True})


def _put_back(items: list[LineItem], claim: UrgentClaim, *, keep_order: bool) -> None:
    """Return the row of a claim to its place in the line."""
    row = claim["row"]
    returned: LineItem = {**row, "request_id": _request_id(row), "approval": None}
    if not keep_order:
        _ = returned.pop("order", None)
    returned["invocation"] = shlex.join(_ordinary_words(row))
    if any(item["label"] == row["label"] for item in items):
        returned["label"] = f"{row['label']}-{_urgent_id(claim)}"
    _save_urgent({**claim, "returned": returned})
    _reconcile_urgent(items)


def _claim_runs(row: LineItem) -> bool:
    destination = _target(row)[0]
    running = land_runs.running_lands(destination=destination)
    return (file_lock.probe_existing_exclusive(_urgent_execution_lock(destination)) is file_lock.LockAvailability.HELD
            or any(land_runs.holds(running, commit) for commit in row["commits"]))


def _reopen_claim(items: list[LineItem], label: str) -> None:
    """Return a claimed row that no worker runs, so that its owner can change it."""
    for claim in _active_urgents().values():
        if claim["row"]["label"] == label:
            _check_killed(_urgent_id(claim))
            if _claim_runs(claim["row"]):
                raise Refusal(f"{urgent_label(claim['row'])} runs now.")
            _put_back(items, claim, keep_order=True)
            return


def _tell_owners(row: LineItem, text: str, key: str) -> None:
    """Send one notice each to the unit of a change, its showrunner and the producer of its item."""
    owners: set[str] = set()
    try:
        record = staff.snapshot()
    except _UNREADABLE as error:
        print(f"land_queue: no notice for {row['label']}: {error}", file=sys.stderr)
        return
    request = _request_row(row)
    unit = record.resolve_member_reference(request.unit) if request is not None else None
    if isinstance(unit, staff.StaffRow):
        owners.add(unit.id)
        if parent := record.parent_of(unit):
            owners.add(parent.id)
    else:
        print(f"Cannot find the unit of {row['label']}.", file=sys.stderr)
    owners.update(order_producer(item) for item in row.get("items") or [row.get("item", "")] if item)
    for owner in sorted(owners - {""}):
        _ = send_merge_wake(staff.StaffId(owner), text, key=f"{key}-{owner}")


def start_push() -> None:
    """Save that this process pushes. A ready bypass stops a Merge first run at its last step before the push."""
    if not (claim_id := land_runs.own_claim()):
        return
    with edited(skip_unchanged=True) as items:
        claim = _active_urgents().get(claim_id)
        if claim is not None and _claim_kind(claim["row"]) == OrderKind.FIRST:
            waiting = open_order(items, *_target(claim["row"])[:2])
            if waiting is not None and _claim_kind(waiting) == OrderKind.BYPASS:
                print(f"{urgent_label(claim['row'])} stops for {urgent_label(waiting)}.", flush=True)
                raise BatchStopped()
        land_runs.note_push()


@dataclass(frozen=True)
class UrgentExecution:
    claim_id: str
    row: LineItem

    @property
    def kind(self) -> MergeKind:
        return _merge_kind(self.row)

    @property
    def first_place(self) -> placement.MergeFirst | placement.NotMergeFirst:
        """The order that puts the tests of this claim at place 1 of the build line."""
        if self.kind != MergeKind.FIRST or not (proof := self.row.get("order")):
            return placement.NotMergeFirst()
        return placement.MergeFirst(proof["words"], proof["session"])

    def check_target(self, destination: str, branch: str) -> None:
        if _target(self.row)[:2] != (destination, branch):
            raise Refusal("The destination branch of the urgent claim changed.")

    def refuse(self, reason: str) -> None:
        """End the claim and its order because of the change itself, and tell its owners once."""
        self.finish(refused=True)
        if self.row.get("order"):
            _tell_owners(self.row, f"The order {urgent_label(self.row)} ended: {' '.join(reason.split())}. "
                         + "The change waits in the merge line without the order. A new order needs new words from nate.",
                         f"merge-order-ended-{self.claim_id}")

    def finish(self, *, refused: bool = False) -> None:
        with _reconciled(skip_unchanged=True) as (items, _groups):
            claim = _active_urgents().get(self.claim_id)
            if claim is None:
                raise Refusal("The urgent claim changed before completion.")
            if not refused:
                _save_urgent({**claim, "merged": True})
                return
            # A refused row waits in the line as an ordinary row, so take-bypass does not run it again at once.
            _put_back(items, claim, keep_order=False)


def _red_fix_path() -> Path:
    return land_runs.state_dir() / "red-fix-gates.json"


def _read_red_fixes() -> dict[str, str]:
    try:
        return cast(dict[str, str], json.loads(_red_fix_path().read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}


def _open_red_fixes() -> dict[str, str]:
    """Read prior red fixes and keep those that still block merges."""
    return {key: reference for key, reference in _read_red_fixes().items()
            if _open_blocking(_find_list_item(reference))}


def _red_fix_key(destination: str, commit: str) -> str:
    return f"{destination}:{commit}"


def release_red_fix_holds(destination: str, commit: str) -> str:
    """Release the holds on the List item of a red fix after its green after-merge gate. Return the item, or "".

    List 2467: rows held on a main-red item waited until a producer closed the item,
    after the fix had merged and its gate was green. The item stays open for its producer.
    """
    key = _red_fix_key(destination, commit)
    fixes = _read_red_fixes()
    if key not in fixes and commit not in fixes:
        return ""
    released: list[LineItem] = []
    with edited(skip_unchanged=True) as items:
        fixes = _read_red_fixes()
        # Older gates saved only the commit.
        if not (item := fixes.pop(key if key in fixes else commit, "")):
            return ""
        number = _item_number(item)
        for row in items:
            if holds := row.get("held_on"):
                row["held_on"] = [hold for hold in holds if not number or _item_number(hold) != number]
                if len(row["held_on"]) < len(holds):
                    released.append(row)
        write_text_atomic(_red_fix_path(), json.dumps(fixes, indent=1) + "\n")
    for row in released:
        _wake_order(row)
    return item


@contextmanager
def _legacy_urgent_lock() -> Generator[file_lock.LockResult]:
    """Older workers take this lock exclusively. New workers share it across productions."""
    path = land_runs.state_dir() / "bump-execution.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.open_lock_file(path) as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield file_lock.LockResult.BUSY
            return
        with file_lock.recorded(stream.fileno(), path):
            yield file_lock.LockResult.ACQUIRED


def _urgent_execution_lock(destination: str) -> Path:
    key = hashlib.sha256(destination.encode()).hexdigest()
    return _urgent_path().with_name(f"bump-execution-{key}.lock")


@contextmanager
def run_urgent_claim(claim_id: str, arguments: list[str]) -> Generator[UrgentExecution]:
    """Keep one worker in control of the claim through validation and completion."""
    if len(arguments) < 2 or arguments[0] != "--production":
        raise Refusal("The urgent arguments do not match a live urgent claim. Repeat the claim command.")
    with (_legacy_urgent_lock() as legacy,
          file_lock.exclusive(_urgent_execution_lock(arguments[1]), wait=False) as lock):
        if file_lock.LockResult.BUSY in (legacy, lock):
            raise Refusal("A worker already runs the urgent claim.")
        with _reconciled(skip_unchanged=True):
            claim = _active_urgents().get(claim_id)
            if claim is None or _urgent_words(claim) != arguments:
                raise Refusal("The urgent arguments do not match a live urgent claim. Repeat the claim command.")
            _check_killed(claim_id)
        yield UrgentExecution(claim_id, claim["row"])


def take_urgent(kind: OrderKind = OrderKind.BYPASS, *, retry_filing: RetryFiling | None = None) -> str:
    """Recover or start a claim for a production the caller serves."""
    serves = _caller_serves()
    with _legacy_urgent_lock() as legacy:
        if legacy is file_lock.LockResult.BUSY:
            print("An older merge worker holds the merge line. Repeat the claim command.", file=sys.stderr)
            return ""
        result = _take_urgent(kind, serves, retry_filing)
        if isinstance(result, RunStop):
            _stop_run(result)
            result = _take_urgent(kind, serves, retry_filing)
            if isinstance(result, RunStop):
                raise Refusal("Another merge run started. Repeat the claim command.")
        return result


@dataclass(frozen=True)
class RunStop:
    """The run of a group or of a Merge first claim that an order stops."""

    title: str
    # No text for the run of a claim.
    group_id: str
    place: tuple[str, str]
    land: land_runs.LandRecord
    reason: str
    record: Path


_UNREADABLE = (CheckpointRefusal, OSError, ValueError, LookupError, staff.StaffRefused)


def _same_unit(destination: str, other: str) -> bool:
    if destination == other:
        return True
    try:
        record = staff.snapshot()
        with staff.supplied_snapshot(record):
            unit = merge_unit_of(destination, record)
            return unit is not None and merge_unit_of(other, record) == unit
    except _UNREADABLE as error:
        print(f"land_queue: skipping {destination} for {other}: {error}", file=sys.stderr)
        return False


def _run_record(land: land_runs.LandRecord) -> Path:
    from scripts.build_queue.scope_activity import environment_values

    values = environment_values(Path("/proc") / str(land["pid"]) / "environ", ("UNIT_DETACHED_RECORD",))
    if not (name := values.get("UNIT_DETACHED_RECORD")):
        raise Refusal(f"The merge run {land['pid']} has no detached run record.")
    return Path(name)


def _group_pushes(group_id: str) -> bool:
    from scripts.production import merge_group_record

    return bool(group_id) and _publishing(merge_group_record.load(group_id))


def _land_owns_record(land: land_runs.LandRecord, record: Path) -> bool:
    """Whether the detached run record holds this live merge run."""
    from scripts.agents import detached_runs
    from scripts.lib import process_lineage

    command = detached_runs.command_group(record)
    lineage = process_lineage.read_caller_lineage(Path("/proc"), land["pid"], land["start"])
    return (command is not None and isinstance(lineage, process_lineage.ConfirmedCallerLineage)
            and process_lineage.ProcessIdentity(command.group, command.started) in lineage.processes)


def land_pushes(land: land_runs.LandRecord) -> bool:
    """Whether the push of a merge run started, or its record cannot show that."""
    group_id = land.get("group_id", "")
    try:
        return not (group_id or land.get("claim_id")) or land.get("pushing", False) or _group_pushes(group_id)
    except _UNREADABLE:
        return True


def land_can_stop(land: land_runs.LandRecord, record: Path) -> bool:
    """Whether a Kill can stop this merge run through its detached run record."""
    return _land_owns_record(land, record) and not land_pushes(land)


def _stop_run(stop: RunStop) -> None:
    from scripts.agents import detached_runs

    land = stop.land

    def pushes() -> bool:
        return _group_pushes(stop.group_id)

    def matches() -> bool:
        # A claim saves the start of its push in the land record, so the record no longer matches then.
        return _land_owns_record(land, stop.record) and land in land_runs.running_land_records() and not pushes()

    if not matches():
        raise Refusal(f"Cannot verify the detached run of {stop.title}. Repeat the claim command.")
    with edited(skip_unchanged=True) as items:
        if pushes():
            raise Refusal(f"{stop.reason} waits for the push of {stop.title}.")
        order = open_order(items, *stop.place)
        if not order or urgent_label(order) != stop.reason:
            raise Refusal("The order changed before the stop.")
    if not detached_runs.stop_command(stop.record, stop.reason, check=matches):
        raise Refusal(f"Cannot confirm the stop of {stop.title}. Repeat the claim command.")


def _owner_notices(row: LineItem, groups: Mapping[str, merge_group_record.GroupRecord]) -> dict[str, list[str]]:
    from scripts.production.merge_group_record import Step

    notices: dict[str, list[str]] = {}
    if not row.get("order"):
        return notices
    for group in groups.values():
        if group.step == Step.DONE or not same_destination(row, group.pinned.production, group.pinned.merge_branch):
            continue
        if row.get("claimed_by") and group.group_id != row.get("claimed_by"):
            continue
        record = staff.snapshot()
        owners: set[str] = set()
        for member in group.members:
            unit = record.resolve_member_reference(member.row.unit)
            if isinstance(unit, staff.StaffRow):
                owners.add(unit.id)
            else:
                print(f"Cannot find the owner of {member.title}.", file=sys.stderr)
        notices[group.group_id] = sorted(owners)
    return notices


def _deliver_claim(claim: UrgentClaim) -> str:
    for group_id, owners in claim.get("notices", {}).items():
        for owner in tuple(owners):
            text = f"Group {group_id} stopped for {urgent_label(claim['row'])}. The group continues after the order."
            if send_merge_wake(staff.StaffId(owner), text, key=f"merge-stop-{_urgent_id(claim)}-{owner}") is False:
                return ""
            owners.remove(owner)
            _save_urgent(claim)
    return shlex.join(_urgent_words(claim))


class FirstClaim(Enum):
    """The state of the Merge first claim of a place."""

    ABSENT = auto()
    RUNS = auto()


def _displace_first(items: list[LineItem], row: LineItem) -> RunStop | FirstClaim:
    """Make an open Merge first claim of the same place give way to this row. Print the reason when the row must wait."""
    for claim in _waiting_urgents():
        first = claim["row"]
        if _claim_kind(first) != OrderKind.FIRST or not same_destination(row, *_target(first)[:2]):
            continue
        name = urgent_label(first)
        for land in land_runs.running_land_records():
            if land.get("claim_id") != _urgent_id(claim):
                continue
            if land.get("pushing"):
                print(f"{urgent_label(row)} waits for the push of {name}.", file=sys.stderr)
                return FirstClaim.RUNS
            if not row.get("order"):
                # nate, Dec 11: a fix for a red main without an order stops no run.
                print(f"{urgent_label(row)} waits for the end of {name}. It has no order, so it stops no run.", file=sys.stderr)
                return FirstClaim.RUNS
            return RunStop(name, "", _target(first)[:2], land, urgent_label(row), _run_record(land))
        if _claim_runs(first):
            print(f"{urgent_label(row)} waits: {name} starts or ends now. Repeat the claim command.", file=sys.stderr)
            return FirstClaim.RUNS
        _put_back(items, claim, keep_order=True)
        _tell_owners(first, f"{name} waits for {urgent_label(row)}. Its order stays, and it runs after that change.",
                     f"merge-first-waits-{_urgent_id(claim)}")
        break
    return FirstClaim.ABSENT


def _take_urgent(kind: OrderKind, serves: Callable[[str], bool], retry_filing: RetryFiling | None) -> str | RunStop:
    from scripts.production import merge_bisect, merge_group_record

    with _reconciled() as (items, groups), _check_holds(items, retry_filing) as held:
        claims = [claim for claim in _waiting_urgents() if serves(_target(claim["row"])[0])]
        if kind == OrderKind.FIRST and any(_claim_kind(claim["row"]) != kind for claim in claims):
            print("take-bypass comes first.", file=sys.stderr)
            return ""
        pending = next((claim for claim in claims if _claim_kind(claim["row"]) == kind), None)
        if pending is not None and _claim_runs(pending["row"]):
            print(f"{urgent_label(pending['row'])} runs now.", file=sys.stderr)
            return ""
        if pending is not None and kind == OrderKind.BYPASS:
            return _deliver_claim(pending)
        active_checkpoints = {(group.pinned.production, group.pinned.merge_branch, member.row)
                              for group in groups.values() if group.step is not merge_group_record.Step.DONE
                              for member in group.members if member.outcome in (
                                  merge_bisect.Outcome.PENDING, merge_bisect.Outcome.HELD_WITH_ANCESTOR)}
        # nate, Dec 11: the merge unit takes a fix for a red main first, with no order and no stop of a group.
        candidates = ((_red_fix(row), row) for row in items if serves(_target(row)[0]))
        ordered = sorted(candidates, key=lambda entry: (not entry[0], _claim_kind(entry[1]) == OrderKind.FIRST))
        for red_fix, row in ordered:
            proof = row.get("order")
            if not (proof or red_fix) or (entry := _claim_request(row)) is None:
                continue
            if (proof and not ready_order(row)) or (red_fix and held(row)):
                continue
            wanted = OrderKind.BYPASS if red_fix else _claim_kind(row)
            if wanted != kind:
                if kind == OrderKind.FIRST:
                    if red_fix and (not _ready(row) or (*_target(row)[:2], entry.row) in active_checkpoints):
                        continue
                    print("take-bypass comes first.", file=sys.stderr)
                    return ""
                continue
            if pending is not None:
                break
            if kind == OrderKind.BYPASS:
                first = _displace_first(items, row)
                if isinstance(first, RunStop):
                    return first
                if first is FirstClaim.RUNS:
                    return ""
            if proof:
                for land in land_runs.running_land_records():
                    if not (group_id := land.get("group_id")) or group_id not in groups:
                        continue
                    group = groups[group_id]
                    if row.get("claimed_by") and row.get("claimed_by") != group_id:
                        continue
                    if not same_destination(row, group.pinned.production, group.pinned.merge_branch):
                        continue
                    if _publishing(group):
                        print(f"{urgent_label(row)} waits for the push of group {group_id}.", file=sys.stderr)
                        return ""
                    return RunStop(f"group {group_id}", group_id, (group.pinned.production, group.pinned.merge_branch), land,
                                   urgent_label(row), _run_record(land))
            notices = _owner_notices(row, groups)
            if proof and (owner := row.get("claimed_by")):
                from scripts.production import merge_checkpoint

                group = groups[owner]
                if _publishing(group):
                    raise Refusal(f"The order waits for the push of group {owner}.")
                returned = merge_checkpoint.return_ordered_member(group, _saved_claim(group), entry.row, urgent_label(row))
                _remove_completed_rows(items, returned, preview=False)
                write_text_atomic(line_path(), json.dumps(items, indent=1) + "\n")
                active_checkpoints.discard((*_target(row)[:2], entry.row))
            if _ready(row) and (*_target(row)[:2], entry.row) not in active_checkpoints:
                fixes = _open_red_fixes() if red_fix else {}
                index = next(place for place, entry in enumerate(items) if entry is row)
                line = [_request_id(entry) for entry in items if entry is not row]
                claim = UrgentClaim(row=row, merged=False, index=index, line=line, claim_id=secrets.token_hex(32),
                                    notices=notices)
                _save_urgent(claim)
                if red_fix:
                    fixes[_red_fix_key(_target(row)[0], entry.row.commit)] = row.get("item", "")
                    write_text_atomic(_red_fix_path(), json.dumps(fixes, indent=1) + "\n")
                _remove_request(items, row, f"urgent {_urgent_id(claim)}")
                return _deliver_claim(claim)
            print(f"{urgent_label(row)} waits: a merge group still holds this change.", file=sys.stderr)
        # An open Merge first claim continues only when no bypass and no fix for a red main waits.
        return _deliver_claim(pending) if pending is not None else ""


def _running(group: merge_group_record.GroupRecord, running: dict[str, str]) -> bool:
    return any(land_runs.holds(running, member.row.commit) for member in group.members)


def _file_final_receipts(group: merge_group_record.GroupRecord,
                         retry_filing: RetryFiling | None) -> merge_group_record.GroupRecord:
    """Keep unfiled receipts pending for the next queue operation."""
    from scripts.production import merge_bisect, merge_checkpoint, merge_group_record

    missing = group.missing_final_failure_items
    if not missing:
        return group
    runs = {run.subset_id: run for run in group.evidence}
    events = merge_bisect.results(replace_record(group.plan, hold=None)).events if group.plan is not None else ()
    main_red = {merge_checkpoint._group_failure_key(group, event) for event in events  # pyright: ignore[reportPrivateUsage]
                if event.main_red}
    for key in sorted(missing, key=lambda key: (key.run_id, key.command, key.name)):
        run = runs[key.run_id]
        log = merge_checkpoint._group_log(group, key.run_id)  # pyright: ignore[reportPrivateUsage]
        cause = merge_checkpoint._group_filing_cause(key, run, main_red=key in main_red)  # pyright: ignore[reportPrivateUsage]
        try:
            filed = (retry_filing(key.name, log, group.group_id, cause) if retry_filing is not None
                     else merge_checkpoint.file_blocking(key.name, log, group.group_id, cause, tested_tip=run.commit))
        except (CheckpointRefusal, OSError, ValueError):
            break
        if isinstance(filed, FilingFailed):
            break
        receipt = merge_group_record.FailureItem(key, _item_reference(filed.destination))
        group = group.update(failure_items=(*group.failure_items, receipt))
    return group


def _plan_after_deferred_review(group: merge_group_record.GroupRecord) -> merge_bisect.Plan | None:
    """Find an older group that saved its completion receipts before the review scan."""
    from scripts.production import merge_bisect, merge_group_record

    plan = group.plan
    if (group.step is not merge_group_record.Step.COMPLETING or group.counts.pending or group.hold is not None
            or plan is None or not isinstance(action := merge_bisect.next_action(plan), merge_bisect.Publish)):
        return None
    members = group.members_for_run_rows(action.rows)
    if not members or any(member.outcome is not merge_bisect.Outcome.MERGED or member.published_tip != group.tip
                          or not member.completion_receipt for member in members):
        return None
    finished = merge_bisect.published(plan, action, group.tip)
    if finished.stop is merge_bisect.Hold.DONE and not replace_record(group, plan=finished).missing_final_failure_items:
        return finished
    return None


def _release_finished_groups(items: list[LineItem], groups: dict[str, merge_group_record.GroupRecord], *,
                             retry_filing: RetryFiling | None = None) -> None:
    from scripts.production import merge_bisect, merge_group_record

    running = land_runs.running_lands()
    for group_id, group in groups.items():
        if group.step is merge_group_record.Step.DONE or _running(group, running):
            continue
        hold = group.hold
        if (plan := _plan_after_deferred_review(group)) is not None and _retain_group_rows(items, group):
            if any(member.outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR for member in group.members):
                write_text_atomic(line_path(), json.dumps(items, indent=1) + "\n")
            group = group.begin(merge_group_record.Step.DONE, plan=plan, upstream_commit=group.tip)
            groups[group_id] = group.close()
            print(f"change review: deferred — Group {group_id}. The next scan for this branch adds the remaining rows.",
                  file=sys.stderr)
            continue
        if hold is None or not hold.items or hold.release is not merge_group_record.Release.ITEMS_CLOSED:
            continue
        group = groups[group_id] = _file_final_receipts(group, retry_filing)
        if group.missing_final_failure_items or not _retain_group_rows(items, group):
            continue
        for row in _group_line_rows(items, group).values():
            row["held_on"] = list(dict.fromkeys((*row.get("held_on", ()), *hold.items)))
        # Keep the blockers in the line if the process ends after it archives the group.
        write_text_atomic(line_path(), json.dumps(items, indent=1) + "\n")
        groups[group_id] = group.close()
    _release_ended_kills(groups)
    _reconcile(items, groups)


def release_group(group_id: str, *, refused: bool = False) -> None:
    """Release rows from finished groups and refused claims that have no saved work."""
    from scripts.production import merge_group_record

    with _reconciled() as (items, groups):
        group = merge_group_record.load(group_id)
        if (refused and group.step is merge_group_record.Step.CLAIMED and not group.pinned.start_tip
                and group.counts.pending == group.counts.changes and _retain_group_rows(items, group)):
            group = group.close()
        groups[group_id] = group
        _release_finished_groups(items, groups)
        ended = groups[group_id].step is merge_group_record.Step.DONE
        waiting = {_target(row)[0] for row in items if _ready(row)}
    if ended:
        # The group run already tells its own merge unit.
        wake_merge_units(waiting, f"group {group_id} ended", skip=group.pinned.production)


def wake_merge_units(destinations: Collection[str], reason: str, *, skip: str = "", key: str = "",
                     instruction: str = "When no group runs, check take-bypass, take-merge-first, recover-group and claim-group in that order.") -> None:
    """Wake the line owner and each serving unit once."""
    waiting = sorted(set(destinations) - {"", skip})
    if not waiting:
        return
    recipients: dict[staff.StaffId, list[str]] = {}
    if owner := _merge_unit_to_wake(skip=skip):
        recipients[owner] = waiting
    for destination in waiting:
        member = _merge_unit_to_wake(published=destination, skip=skip)
        if member and member != owner:
            recipients.setdefault(member, []).append(destination)
    for member, rows in recipients.items():
        _ = send_merge_wake(member, f"merge line: {reason}. Rows wait for {', '.join(rows)}. "
                        + instruction, key=f"{key}-{member}" if key else "")


def wake_published(production: str, branch: str, group_id: str, tip: str) -> None:
    """Tell the merge unit of a production that a group published to its branch.

    A group that another merge unit claimed published to cargo-liner-merges-integration, and the CI and land of
    that branch started 54 minutes late (List 2467, Dec 14). A merge unit that publishes itself gets no notice.
    """
    if production and (member := _merge_unit_to_wake(published=production)):
        _ = send_merge_wake(member, f"merge line: group {group_id} published {tip[:10]} to {branch} of {production}. "
                        + "Run the CI and land of that branch.", key=f"merge-published-{member}")


def _merge_unit_to_wake(*, published: str = "", skip: str = "") -> staff.StaffId | None:
    """Find the line owner or the unit that serves a destination."""
    try:
        record = staff.snapshot()
        identity = staff.caller_identity()
        caller = record.by_current_session(identity) if identity else None
        with staff.supplied_snapshot(record):
            if published:
                unit = merge_unit_of(published, record)
            else:
                # The parent of the configured land unit owns the line.
                configured = land_runs.merge_unit(members=record)
                owner = record.parent_of(configured) if configured else None
                unit = staff.serving_merge_unit(owner.id, record) if owner else None
            if unit is None or (caller and caller.id == unit.id):
                return None
            try:
                skipped = merge_unit_of(skip, record) if skip else None
            except _UNREADABLE:
                skipped = None
            return None if skipped and skipped.id == unit.id else unit.id
    except staff.StaffAbsent:
        return None
    except _UNREADABLE as error:
        print(f"land_queue: no merge wake: {error}", file=sys.stderr)
        return None


def merge_unit_of(destination: str, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Find the merge unit that serves the production of a destination."""
    from scripts.production.production_doc import read_production

    return staff.serving_merge_unit(read_production(destination, record).owner.id)


def send_merge_wake(member: staff.StaffId, text: str, *, key: str = "") -> bool:
    """Send one urgent merge wake to the fixed staff id. Print a failure and continue.

    The key collapses an unread earlier wake of the same kind to the same unit, so repeats do not pile up.
    """
    import subprocess

    from scripts.lib.process_failure import failure_detail
    from scripts.message import session_send

    try:
        command = session_send.session_send_argv(member, "--key", key or f"merge-line-{member}",
                                                 urgent=True, sender="land_queue")
        result = subprocess.run(command, input=text, capture_output=True, text=True, check=False,
                                env=session_send.notice_environment())
    except OSError as error:
        print(f"land_queue: merge wake for {member} failed: {error}", file=sys.stderr)
        return False
    if result.returncode:
        print(f"land_queue: merge wake for {member} failed: {failure_detail(result)}", file=sys.stderr)
        return False
    return True


def hold_group_descendant(group: merge_group_record.GroupRecord, member: BatchCommit, ancestor: str) -> None:
    """Save the ancestor hold on the exact row that the group owns."""
    with _reconciled(skip_unchanged=True) as (items, _groups):
        if (row := _group_line_rows(items, group).get(member)) is not None:
            _save_ancestor_hold(row, ancestor)


def clear_group_ancestor_hold(member: merge_group_record.Member, ancestor: str) -> None:
    if not member.request_id:
        return
    with edited(skip_unchanged=True) as items, cancellation.deferred_stops():
        for row in items:
            cancellation.check()
            if _request_id(row) == member.request_id and (holds := row.get("held_on")):
                row["held_on"] = [hold for hold in holds if hold != f"{_ANCESTOR_HOLD}{ancestor}"]
                if len(row["held_on"]) < len(holds):
                    _wake_order(row)


def close_group(group: merge_group_record.GroupRecord) -> merge_group_record.GroupRecord:
    """Archive a finished group after checking the rows it must keep."""
    from scripts.production import merge_bisect

    with _reconciled(skip_unchanged=True) as (items, _groups):
        if not _retain_group_rows(items, group):
            raise Refusal(f"Group {group.group_id} still needs its held checkpoints in the land line.")
        if any(member.outcome is merge_bisect.Outcome.HELD_WITH_ANCESTOR for member in group.members):
            write_text_atomic(line_path(), json.dumps(items, indent=1) + "\n")
        return group.close()


def _rerun_path(group_id: str) -> Path:
    return land_runs.state_dir() / "groups" / "rerun" / group_id


def request_rerun(group_id: str) -> None:
    """Make the next claim-group return this open group: its last run opened no connection to the remote (List 2831)."""
    path = _rerun_path(group_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, "")


def ready_order(row: LineItem) -> bool:
    proof = row.get("order")
    return bool(proof and _claim_request(row) and (proof["kind"] == OrderKind.BYPASS
                or all(_closed_item(hold) for hold in row.get("held_on", ()))))


def same_destination(row: LineItem, production: str, branch: str) -> bool:
    return row.get("branch") == branch and _same_unit(row.get("destination", ""), production)


def queued_commits(production: str, branch: str) -> frozenset[str]:
    """The commit of each row in the line for one destination and branch, also of a row that a group claims."""
    items = read_items()
    if isinstance(items, NoLine):
        return frozenset()
    return frozenset(commit for row in items if same_destination(row, production, branch) for commit in row["commits"])


def open_order(items: list[LineItem], production: str, branch: str) -> LineItem | None:
    """The next order of a place: a bypass before Merge first, and an open claim before a row of the same kind."""
    first = None
    for row in (*(claim["row"] for claim in _waiting_urgents()), *(row for row in items if ready_order(row))):
        if row.get("order") and same_destination(row, production, branch):
            if _claim_kind(row) == OrderKind.BYPASS:
                return row
            first = first or row
    return first


def _announce_order(items: list[LineItem], serves: Callable[[str], bool]) -> None:
    for row in (*(claim["row"] for claim in _waiting_urgents()), *items):
        if row.get("order") and serves(_target(row)[0]) and _defer(items, _target(row)[:2], True):
            return


def interruption(group_id: str) -> str:
    from scripts.production import merge_group_record

    try:
        group = merge_group_record.load(group_id)
    except (OSError, ValueError):
        # With no readable record, the caller still reports the stop.
        return ""
    if _publishing(group):
        return ""
    if killed(group_id):
        return KILLED_WORDS
    with edited(skip_unchanged=True) as items:
        row = open_order(items, group.pinned.production, group.pinned.merge_branch)
        return urgent_label(row) if row else ""


def _defer(items: list[LineItem], place: tuple[str, str], announce: bool) -> bool:
    row = open_order(items, *place)
    if row and announce:
        print(f"take-{_claim_kind(row)}")
    return row is not None


KILLED_WORDS = "Killed from the Builds page"


def _killed_folder() -> Path:
    return land_runs.state_dir() / "groups" / "killed"


def killed(run_id: str) -> bool:
    """Whether a Kill holds this group or urgent claim until resume-group (List 1010)."""
    return bool(run_id) and (_killed_folder() / run_id).exists()


def hold_killed(run_id: str) -> None:
    """Keep a group or an urgent claim stopped after its Kill. The Kill saves this before it stops the run."""
    _killed_folder().mkdir(parents=True, exist_ok=True)
    write_text_atomic(_killed_folder() / run_id, "")


def release_killed(run_id: str) -> None:
    (_killed_folder() / run_id).unlink(missing_ok=True)


def _check_killed(run_id: str) -> None:
    if killed(run_id):
        raise CheckpointRefusal(f"{KILLED_WORDS}. Request resume-group {run_id} before you run it again.")


def _release_ended_kills(groups: Mapping[str, merge_group_record.GroupRecord]) -> None:
    """Remove the Kill hold of each group or claim that ended without a resume."""
    from scripts.production import merge_group_record

    if not (folder := _killed_folder()).is_dir():
        return
    kept = {group_id for group_id, group in groups.items() if group.step is not merge_group_record.Step.DONE}
    for path in folder.iterdir():
        if path.name not in kept | _active_urgents().keys():
            path.unlink(missing_ok=True)


def clear_rerun(group_id: str) -> None:
    """The group runs again now, so the next claim needs no rerun of it."""
    _rerun_path(group_id).unlink(missing_ok=True)


def _rerun_group(groups: dict[str, merge_group_record.GroupRecord],
                 serves: Callable[[str], bool]) -> merge_group_record.GroupRecord | None:
    """The first open group with a rerun request that the caller serves and no run holds."""
    from scripts.production import merge_group_record

    running = land_runs.running_lands()
    for group in groups.values():
        if not _rerun_path(group.group_id).exists():
            continue
        if group.step is merge_group_record.Step.DONE:
            clear_rerun(group.group_id)
        elif not _running(group, running) and serves(group.pinned.production) and not killed(group.group_id):
            return group
    return None


def _resume_path(group: merge_group_record.GroupRecord) -> Path:
    return land_runs.state_dir() / "groups" / "resume" / group.group_id


def _resume_token(group: merge_group_record.GroupRecord) -> str:
    return f"{group.run_count} {group.plan.search_stop if group.plan is not None else 0}\n"


def _resume_requested(group: merge_group_record.GroupRecord) -> bool:
    try:
        return _resume_path(group).read_text(encoding="utf-8") == _resume_token(group)
    except FileNotFoundError:
        return False


def resume_group(run_id: str) -> str:
    """Let a killed group or urgent claim run again, or continue a group at its search limit.

    Return the production of a killed run, whose merge unit must start it again.
    """
    from scripts.production import merge_group_record

    with _reconciled():
        was_killed = killed(run_id)
        if was_killed and (claim := _active_urgents().get(run_id)) is not None:
            release_killed(run_id)
            return _target(claim["row"])[0]
        group = merge_group_record.load(run_id)
        search_limit = (group.step is not merge_group_record.Step.DONE and group.hold is not None
                        and group.hold.reason is merge_group_record.HoldReason.SEARCH_LIMIT)
        if not (was_killed or search_limit):
            raise Refusal(f"Group {run_id} has no Kill and no search limit hold.")
        if search_limit:
            write_text_atomic(_resume_path(group), _resume_token(group))
        release_killed(run_id)
        return group.pinned.production if was_killed else ""


def _recoverable_group(groups: dict[str, merge_group_record.GroupRecord],
                       destination: tuple[str, str] | None = None,
                       serves: Callable[[str], bool] = lambda _production: True,
                       ) -> merge_group_record.GroupRecord | None:
    """The first group to run again; with a destination, only a group of that destination and branch.

    serves keeps only the groups of the productions that it accepts.
    """
    from scripts.production import merge_group_record

    running = land_runs.running_lands()
    for group in groups.values():
        if group.step is merge_group_record.Step.DONE or _running(group, running):
            continue
        if destination is not None and (group.pinned.production, group.pinned.merge_branch) != destination:
            continue
        if not serves(group.pinned.production) or killed(group.group_id):
            continue
        hold = group.hold
        if (hold is None or hold.reason is merge_group_record.HoldReason.FILING_FAILED
                or group.held_input_refusal() is not None
                or hold.reason is merge_group_record.HoldReason.SEARCH_LIMIT and _resume_requested(group)
                or hold.release is merge_group_record.Release.ITEMS_CLOSED and hold.items
                and all(_closed_item(reference) for reference in hold.items)):
            return group
    return None


def recover_group(*, announce: bool = False, retry_filing: RetryFiling | None = None) -> Claim | None:
    """Find interrupted work or a requested resume before the next claim."""
    serves = _caller_serves()
    with _reconciled() as (items, groups):
        _release_finished_groups(items, groups, retry_filing=retry_filing)
        group = _recoverable_group(groups, serves=serves)
        if group and _defer(items, (group.pinned.production, group.pinned.merge_branch), announce):
            return None
        if group is None and announce:
            _announce_order(items, serves)
        return _saved_claim(group) if group is not None else None


def _caller_serves() -> Callable[[str], bool]:
    """Accept the productions that the calling merge unit serves.

    Recovery offered a group of another merge unit to every merge unit. A caller that is no merge unit, or no
    staff record, accepts every production. A production that no merge unit serves is accepted too.
    """
    try:
        record = staff.snapshot()
    except staff.StaffAbsent:
        return lambda _production: True
    except _UNREADABLE as error:
        raise Refusal(f"cannot read staff: {error}") from error
    try:
        identity = staff.caller_identity()
        caller = record.by_current_session(identity) if identity else None
    except _UNREADABLE as error:
        raise Refusal(f"cannot identify caller: {error}") from error
    if caller is None or caller.unit_type != staff.UnitDetails("merge"):
        return lambda _production: True

    @cache
    def serves(production: str) -> bool:
        with staff.supplied_snapshot(record):
            try:
                unit = merge_unit_of(production, record)
            except _UNREADABLE as error:
                print(f"land_queue: skipping {production}: {error}", file=sys.stderr)
                return False
        return unit is None or unit.id == caller.id

    return serves


def reconcile_group(group_id: str) -> merge_group_record.GroupRecord:
    """Save the line claims before a direct batch resumes its group."""
    from scripts.production import merge_group_record

    _check_killed(group_id)
    with _reconciled(skip_unchanged=True) as (items, _):
        group = merge_group_record.load(group_id)
        if order := open_order(items, group.pinned.production, group.pinned.merge_branch):
            raise CheckpointRefusal(f"Run take-{_claim_kind(order)} before group {group_id}.")
        return group


def _add_holds(labels: Iterable[str], blockers: tuple[str, ...]) -> None:
    with edited() as items:
        for label in labels:
            row = items[position(items, label)]
            row["held_on"] = list(dict.fromkeys((*row.get("held_on", ()), *blockers)))


def hold_rows(labels: Iterable[str], blockers: Iterable[ListDestination]) -> None:
    """Add the blockers to all named rows in one write."""
    _add_holds(labels, tuple(map(_item_reference, blockers)))


def _add_group_holds(group: merge_group_record.GroupRecord, blockers: tuple[str, ...]) -> None:
    from scripts.production import merge_bisect

    if not blockers:
        return
    with edited(skip_unchanged=True) as items:
        owned = _group_line_rows(items, group)
        for member in group.members:
            if member.outcome is merge_bisect.Outcome.PENDING and (row := owned.get(member.row)) is not None:
                row["held_on"] = list(dict.fromkeys((*row.get("held_on", ()), *blockers)))


def hold_group_rows(group: merge_group_record.GroupRecord, blockers: Iterable[ListDestination]) -> None:
    _add_group_holds(group, tuple(map(_item_reference, blockers)))


def hold_filing_failure(labels: Iterable[str], module: str, merge_unit: str, *,
                        cause: BlockingCause, group_id: str, log: Path,
                        group: merge_group_record.GroupRecord | None = None) -> None:
    """Hold the rows after a filing failure and report it to the merge unit."""
    evidence = json.dumps([group_id, str(log.absolute()), cause, module])
    blockers = (f"{_FILING_FAILED}{evidence}",)
    if group is None:
        _add_holds(labels, blockers)
    else:
        _add_group_holds(group, blockers)
    print(f"send {merge_unit}: Filing the blocking List item for {module} failed.", flush=True)


def _retry_failed_filings(blockers: Iterable[str], retries: dict[str, str], retry_filing: RetryFiling) -> None:
    for hold in blockers:
        if hold in retries or not hold.startswith(_FILING_FAILED):
            continue
        try:
            match cast(object, json.loads(hold.removeprefix(_FILING_FAILED))):
                case [str(group_id), str(log), str(cause_text), str(module)] if group_id and log and module:
                    cause = BlockingCause(cause_text)
                case _:
                    continue
        except ValueError:
            continue
        result = retry_filing(module, Path(log), group_id, cause)
        retries[hold] = hold if isinstance(result, FilingFailed) else _item_reference(result.destination)


def _closed_item(reference: str) -> bool:
    if (destination := _item_destination(reference)) is None:
        return False
    item = _load_list_item(destination)
    return item is not None and item.state is list_records.ItemState.CLOSED


@contextmanager
def _check_holds(items: list[LineItem], retry_filing: RetryFiling | None) -> Generator[Callable[[LineItem], tuple[str, ...]]]:
    closed = cache(_closed_item)
    retries: dict[str, str] = {}

    def held(item: LineItem) -> tuple[str, ...]:
        blockers = item.get("held_on", [])
        if blockers and retry_filing is not None:
            _retry_failed_filings(blockers, retries, retry_filing)
        return tuple(blocker for blocker in blockers if not closed(retries.get(blocker, blocker)))

    yield held
    if retries:
        for item in items:
            if blockers := item.get("held_on"):
                item["held_on"] = list(dict.fromkeys(retries.get(blocker, blocker) for blocker in blockers))


def take_next(*, retry_filing: RetryFiling | None = None) -> str:
    """Claim the next group and return its ID."""
    claim = claim_group(retry_filing=retry_filing)
    return claim.group_id if claim is not None else ""


def approve_daily_limit_use(group_id: str, words: str, approved_by: str) -> None:
    """Check and record one approved run of a group outside the AWS daily limit (List 2683).

    Only a production in outside_daily_limit_productions of merge_checkpoint.conf can use the words, and the showrunner
    of the group's production approves each use. The monthly limit still counts the run.
    """
    from scripts.production import merge_group_record

    group = merge_group_record.load(group_id)
    production = group.pinned.production
    # With no key, no production can use the words.
    allowed: tuple[str, ...] = conf.read("merge_checkpoint").value("outside_daily_limit_productions",
                                                                   lambda value: tuple(value.split()), default=())
    if production not in allowed:
        raise Refusal(f"{OUTSIDE_DAILY_LIMIT_FLAG} applies only to a merge group of {' or '.join(allowed) or 'no production'}; "
                      + f"group {group_id} merges into {production}.")
    if approved_by != production:
        raise Refusal(f"{OUTSIDE_DAILY_LIMIT_FLAG} needs --approved-by {production}: the showrunner of {production} "
                      + "approves each use.")
    _ = group.record_daily_limit_use(" ".join(words.split()), approved_by)


def run_claim(group_id: str, *, inherited_merge_fd: int | None = None, daily_limit_words: str = "") -> int:
    """Run the saved group, including after the runner reloads its code."""
    from scripts.production import checkpoint_gate, merge_checkpoint, merge_group_record

    # A refusal below can close a new group and return its rows to the line, so check the Kill first.
    _check_killed(group_id)
    group = None
    requests: tuple[merge_checkpoint.MergeRequest, ...] = ()
    refused = False
    try:
        with merge_checkpoint.checkpoint_stop_signal():
            if inherited_merge_fd is not None:
                _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
            with _reconciled() as (items, _groups):
                group = merge_group_record.load(group_id)
                if _defer(items, (group.pinned.production, group.pinned.merge_branch), True):
                    return 1
                claim = _saved_claim(group)
            finished = frozenset(member.line for member in group.members if member.row in group.finished_rows)
            requests = merge_checkpoint.batch_requests(claim.batch, claim.destination, daily_limit_words,
                                                       finished=finished)
            requests = tuple(request if request.commit == member.row.commit else request._replace(commit=member.row.commit)
                             for request, member in zip(requests, group.members, strict=True))
            production = requests[0].production
            if (production.name, production.merge_branch) != (group.pinned.production, group.pinned.merge_branch):
                raise Refusal(f"The destination branch of {group_id} changed.")
            with (merge_lock(production.checkout, production.name, inherited_fd=inherited_merge_fd),
                  land_runs.landing([request.commit for request in requests],
                                    [f"{request.unit.name} {request.phase}" for request in requests],
                                    group_id=group_id, destination=production.name)):
                group = merge_group_record.load(group_id)
                if reason := interruption(group_id):
                    print(reason, file=sys.stderr)
                    return 1
                if (group.hold is not None and group.hold.reason is merge_group_record.HoldReason.SEARCH_LIMIT
                        and not _resume_requested(group)):
                    raise Refusal(f"Request resume-group {group_id} before you run the group again.")
                if group.step is merge_group_record.Step.DONE:
                    return int(bool(group.counts.sent_back or group.counts.pending))
                return merge_checkpoint.run_batch(requests, group_id=group_id)
    except merge_checkpoint.BatchStopped:
        return merge_checkpoint.finish_stopped_batch(requests, group_id=group_id)
    except (Refusal, CheckpointRefusal, ValueError, staff.StaffRefused, staff.StaffUnreadable) as error:
        refused = True
        raise Refusal(str(error)) from error
    except checkpoint_gate.Stop as error:
        raise Refusal(str(error)) from error
    finally:
        if group is not None:
            release_group(group_id, refused=refused)


def _evidence(proof: UrgentOrder) -> str:
    return json.dumps(proof, ensure_ascii=False)


def listing() -> str:
    read = read_items()
    items = [] if isinstance(read, NoLine) else read
    groups = _groups()
    preview_groups(items, groups)
    # A row waits only for a group of its own destination and branch.
    recoveries: dict[tuple[str, str], merge_group_record.GroupRecord | None] = {}

    def recovery_of(place: tuple[str, str]) -> merge_group_record.GroupRecord | None:
        if place not in recoveries:
            recoveries[place] = _recoverable_group(groups, place)
        return recoveries[place]

    rows: list[str] = []
    with _check_holds(items, None) as held:
        number = 0
        for item in items:
            if unit := item.get("kept_for"):
                names = " or ".join(sorted(_item_numbers(item))) or "the same List item"
                until = item.get("kept_until")
                end = f" before {shown_time(datetime.fromisoformat(until), labeled=True)}" if until else ""
                rows.append(f"-. {item['label']}: kept place, the next change of {unit} for {names} takes it{end}")
                continue
            number += 1
            named = [f"{entry.unit} {entry.phase} {entry.commit[:9]}" for entry in batch_commits(item["batch"])]
            named += [commit[:9] for commit in item["commits"]]
            reason = ""
            if group_id := item.get("claimed_by"):
                reason = f"claimed by group {group_id}"
                if item.get("return_requested"):
                    reason += ", return requested"
                if killed(group_id):
                    reason = f"{KILLED_WORDS}, {reason}"
            elif not item.get("invocation"):
                reason = "old row: no invocation, run migrate"
            elif isinstance(problem := _checked_claim_request(item), str):
                reason = problem
            elif blockers := held(item):
                names = ["a failure receipt" if hold.startswith(_FILING_FAILED) else hold for hold in blockers]
                reason = f"held on {', '.join(names)}"
            elif _red_fix(item):
                reason = "red fix: next for take-bypass"
            elif (recovery := recovery_of(_target(item)[:2])) is not None:
                reason = f"waits for recovery of group {recovery.group_id}"
            if proof := item.get("order"):
                reason = f"{TITLES[proof['kind']]} next {_evidence(proof)}" + (f", {reason}" if reason else "")
            if moved := item.get("moved"):
                text = (f"moved to place {moved['to_place']} from place {moved['from_place']}: "
                        + f"{json.dumps(moved['words'], ensure_ascii=False)}, {moved['tab']}, {moved['at']}")
                reason += f", {text}" if reason else text
            suffix = f" ({reason})" if reason else ""
            rows.append(f"{number}. {item['label']}: {', '.join(named) or 'no commit'}{suffix}")
    for claim_id, claim in _active_urgents().items():
        proof, held_words = claim["row"].get("order"), f"({KILLED_WORDS}, claim {claim_id})" if killed(claim_id) else ""
        if proof or held_words:
            rows.append(" ".join(filter(None, ("Claim:", urgent_label(claim["row"]), _evidence(proof) if proof else "",
                                               held_words))))
    return "\n".join(rows) or "the land line is empty"


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Keep the line of checkpoint lands.")
    commands = root.add_subparsers(dest="command", required=True)
    added = commands.add_parser("add", help="add a row to the line")
    _ = added.add_argument("label")
    _ = added.add_argument("--batch", default="")
    _ = added.add_argument("--commit", action="append")
    _ = added.add_argument("--item", default="", help="List item for this row, as L123 or keeper/L123")
    _ = added.add_argument("--invocation", default="", help="Checkpoint arguments after --production NAME")
    _ = added.add_argument("--destination", default="")
    _ = added.add_argument("--branch", default="")
    _ = added.add_argument("--policy", default="")
    for kind, title in TITLES.items():
        ordered = commands.add_parser(kind.value, help=title)
        _ = ordered.add_argument("label")
        for option in ("--words", "--tab", "--at"):
            _ = ordered.add_argument(option, required=True)
    _ = added.add_argument("--replace", action="store_true")
    _ = added.add_argument("--approved-by", metavar="PRODUCER", help="store the producer's go for this commit")
    approval = commands.add_parser("approve", help="store the producer's go for one commit")
    _ = approval.add_argument("--label", required=True)
    _ = approval.add_argument("--commit", required=True, action="append")
    _ = approval.add_argument("--by", required=True)
    migration = commands.add_parser("migrate", help="convert one legacy row to checkpoint requests")
    for option in ("--label", "--destination", "--branch", "--policy"):
        _ = migration.add_argument(option, required=True)
    _ = migration.add_argument("--invocation", default="", help="checkpoint arguments for a row without a batch")
    moved = commands.add_parser("move", help="move a free row to a place, with nate's words")
    _ = moved.add_argument("label")
    _ = moved.add_argument("--place", type=int, default=1, help="the place number that list prints; past the end is last")
    for option in ("--words", "--tab", "--at"):
        _ = moved.add_argument(option, required=True)
    removed = commands.add_parser("withdraw", aliases=["remove"], help="withdraw a free row")
    _ = removed.add_argument("label")
    returned = commands.add_parser("return-member", help="return one claimed row at its group's next step; a first test run or a push validation stops at once")
    _ = returned.add_argument("label")
    for command in TAKES:
        _ = commands.add_parser(command, help="start or recover a claim and print its merge arguments")
    _ = commands.add_parser("recover-group", help="print the ID of a group to resume")
    _ = commands.add_parser("claim-group", aliases=["next"], help="claim approved rows and print the group ID")
    for name, help_text in (("run-group", "run the saved group"),
                            ("resume-group", "let a group or an urgent claim run again after a Kill or a search limit")):
        subcommand = commands.add_parser(name, help=help_text)
        _ = subcommand.add_argument("group_id")
        if name == "run-group":
            _ = subcommand.add_argument(OUTSIDE_DAILY_LIMIT_FLAG, dest="daily_limit_words", default="",
                                        help="nate's words that put the merge tests of the group outside the daily limit")
            _ = subcommand.add_argument("--approved-by", default="",
                                        help="the showrunner of the group's production, who approves this use")
    _ = commands.add_parser("list", help="print the line")
    return root


class Arguments(argparse.Namespace):
    command: str = ""
    label: str = ""
    batch: str = ""
    commit: list[str] | None = None
    item: str = ""
    invocation: str = ""
    destination: str = ""
    branch: str = ""
    policy: str = ""
    words: str = ""
    tab: str = ""
    at: str = ""
    replace: bool = False
    approved_by: str | None = None
    by: str = ""
    group_id: str = ""
    daily_limit_words: str = ""
    place: int = 1


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv, namespace=Arguments())
    try:
        match args.command:
            case "merge-first" | "bypass":
                order(args.label, OrderKind(args.command), args.words, args.tab, args.at)
            case "add":
                add(args.label, batch=args.batch, commits=args.commit or [], item=args.item,
                    invocation=args.invocation, destination=args.destination, branch=args.branch, policy=args.policy,
                    replace=args.replace, approved_by=args.approved_by)
                wake_merge_units({args.destination}, f"row {args.label} added")
            case "approve":
                if args.commit is None or len(args.commit) != 1:
                    raise Refusal("Give one commit to approve.")
                approve(args.label, args.commit[0], args.by)
            case "migrate":
                migrate(args.label, destination=args.destination, branch=args.branch, policy=args.policy,
                        invocation=args.invocation)
            case "move":
                move(args.label, place=args.place, words=args.words, tab=args.tab, at=args.at)
            case "withdraw" | "remove":
                withdraw(args.label)
            case "return-member":
                print(f"Group {return_member(args.label)} returns {args.label} at its next step.")
            case action if action in TAKES:
                with redirect_stdout(sys.stderr):
                    output = take_urgent(TAKES[action])
                if output:
                    print(output)
            case "recover-group" | "claim-group" | "next":
                claim = recover_group(announce=True) if args.command == "recover-group" else claim_group(announce=True)
                if claim is not None:
                    print(claim.group_id)
            case "resume-group":
                wake_merge_units({resume_group(args.group_id)}, f"{args.group_id} can run again after its Kill")
            case "run-group":
                if args.daily_limit_words.strip():
                    approve_daily_limit_use(args.group_id, args.daily_limit_words, args.approved_by or "")
                return run_claim(args.group_id, daily_limit_words=args.daily_limit_words)
            case _:
                print(listing())
    except (Refusal, CheckpointRefusal, OSError, ValueError, KeyError, TypeError) as error:
        print(f"land_queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if RUNS_GROUP:
        from scripts.production import gate

        gate.pin_checkout_code()
    sys.exit(main())
