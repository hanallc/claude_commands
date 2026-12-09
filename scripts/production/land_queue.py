"""Store checkpoint requests, approvals, and claims in the land line."""
# pyright: reportImportCycles=false
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import sys
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace as replace_record
from datetime import datetime, timezone
from enum import Enum, StrEnum, auto
from functools import cache, lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NotRequired, TypedDict, cast

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.main_push_lock import merge_lock
from scripts.production import land_runs, staff, the_list, waits_on
from scripts.production.investigation import ListDestination as ListDestination
from scripts.production.production_doc import Refusal as CheckpointRefusal

if TYPE_CHECKING:
    from scripts.production import merge_group_record

HASH = re.compile(r"[0-9a-f]{7,40}")
_ITEM_NUMBER = re.compile(r"L?([1-9][0-9]*)")
_ITEM_REFERENCE = re.compile(r"([^/\s]+)/L([1-9][0-9]*)")
_FILING_FAILED = "filing-failed:"
_ANCESTOR_HOLD = "ancestor:"
_BLOCKING_TAG = the_list.Tag("merge blocking")


class Approval(TypedDict):
    by: str
    commit: str
    time: str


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
    bump: NotRequired[bool]
    approval: NotRequired[Approval | None]
    claimed_by: NotRequired[str]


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


@dataclass(frozen=True)
class Claim:
    group_id: str
    batch: Path
    destination: str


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


class Refusal(Exception):
    pass


def line_path() -> Path:
    return land_runs.state_dir() / "land_queue.json"


def read_items() -> list[LineItem] | NoLine:
    try:
        text = line_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return NoLine()
    return cast(list[LineItem], json.loads(text))


@contextmanager
def edited() -> Generator[list[LineItem]]:
    """Hold the line lock, yield the items to change, and write them when the block ends."""
    path = line_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_name(path.name + ".lock")):
        read = read_items()
        items = [] if isinstance(read, NoLine) else read
        yield items
        write_text_atomic(path, json.dumps(items, indent=1) + "\n")


def batch_commits(batch: str, *, require_all: bool = False) -> tuple[BatchCommit, ...]:
    """Read the batch commits. For approval, every line must name a commit hash."""
    if not batch:
        return ()
    try:
        lines = Path(batch).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return ()
    from scripts.production.merge_checkpoint import checkpoint_parser

    parser = checkpoint_parser(batch_item=True, saved_item=True, require_started=False)
    found: list[BatchCommit] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            args = parser.parse_args(shlex.split(line))
        except (CheckpointRefusal, ValueError):
            if require_all:
                return ()
            continue
        values = cast(dict[str, object], vars(args))
        unit, phase, commit = (values[name] for name in ("unit", "phase", "hash"))
        if isinstance(unit, str) and isinstance(phase, str) and isinstance(commit, str) and HASH.fullmatch(commit):
            found.append(BatchCommit(unit, phase, commit))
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
        for number, item in enumerate(items, 1):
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


def insert(items: list[LineItem], item: LineItem, *, first: bool, before: str | None) -> None:
    index = 0 if first else position(items, before) if before is not None else len(items)
    items.insert(index, item)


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


def _item_reference(destination: ListDestination) -> str:
    reference = f"{destination.keeper}/L{destination.number}"
    if _item_destination(reference) is None:
        raise Refusal("Use a List item reference such as keeper/L123.")
    return reference


def _load_list_item(destination: ListDestination) -> the_list.ListItem | None:
    try:
        return the_list.load(destination.keeper, f"L{destination.number}")
    except (OSError, the_list.ListError):
        return None


def _find_list_item(reference: str) -> the_list.ScannedListRow | None:
    if (destination := _item_destination(reference)) is not None:
        item = _load_list_item(destination)
        return the_list.ScannedListRow(destination.keeper, item) if item is not None else None
    if (number := _ITEM_NUMBER.fullmatch(reference)) is None:
        return None
    matches = the_list.display_list_records(include_closed=True, only_items=frozenset({f"L{number[1]}"}))
    return matches[0] if len(matches) == 1 else None


def _open_blocking(row: the_list.ScannedListRow | None) -> bool:
    return row is not None and row.item.state != the_list.ItemState.CLOSED and _BLOCKING_TAG in row.item.tags


@lru_cache(maxsize=256)
def _invocation_row(invocation: str, *, bump: bool) -> BatchCommit:
    from scripts.production import merge_checkpoint

    if len(invocation.splitlines()) != 1 or invocation.endswith(("\n", "\r")):
        raise Refusal("Give one line of checkpoint arguments.")
    try:
        parser = merge_checkpoint.checkpoint_parser(batch_item=True, saved_item=True)
        args = parser.parse_args(shlex.split(invocation))
    except CheckpointRefusal as error:
        raise Refusal(str(error)) from error
    values = cast(dict[str, object], vars(args))
    unit, phase, commit = (values[name] for name in ("unit", "phase", "hash"))
    if not (isinstance(unit, str) and isinstance(phase, str) and isinstance(commit, str)
            and len(commit) == 40 and HASH.fullmatch(commit)):
        raise Refusal("Give the unit, phase, and exact checkpoint hash in the invocation.")
    if values["from_child"] or values["checkpoint"] or values["root_self"]:
        raise Refusal("Use the single command for child handoffs.")
    if values["bump"] and not bump:
        raise Refusal("Set --bump on the queue row for a bump invocation.")
    return BatchCommit(unit, phase, commit)


def _request_row(row: LineItem) -> BatchCommit | None:
    invocation = row.get("invocation", "")
    return _invocation_row(invocation, bump=row.get("bump", False)) if invocation else None


def _target(row: LineItem) -> tuple[str, str, str]:
    return row.get("destination", ""), row.get("branch", ""), row.get("policy", "")


def _free(row: LineItem) -> None:
    if group_id := row.get("claimed_by"):
        raise Refusal(f"Group {group_id} claims {row['label']}.")


def add(label: str, *, batch: str = "", commits: list[str] | None = None, first: bool = False,
        before: str | None = None, item: str = "", invocation: str = "", destination: str = "",
        branch: str = "", policy: str = "", bump: bool = False, replace: bool = False) -> None:
    check_label(label)
    commits = [] if commits is None else commits
    request = None
    if invocation:
        request = _invocation_row(invocation, bump=bump)
        if not all(value.strip() for value in (destination, branch, policy)) or batch:
            raise Refusal("Give destination, branch, and policy with an invocation. Use one checkpoint per row.")
        if commits and commits != [request.commit]:
            raise Refusal("The row commit must match the invocation.")
        commits = [request.commit]
        invocation = shlex.join(shlex.split(invocation))
    elif destination or branch or policy or bump or replace:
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
    row: LineItem = {"label": label, "batch": batch_path, "commits": commits, "held_on": [],
                     "added": datetime.now(timezone.utc).isoformat(timespec="seconds"), "item": "",
                     "invocation": invocation, "destination": destination, "branch": branch, "policy": policy,
                     "bump": bump, "approval": None, "claimed_by": ""}
    if item:
        if (match := _ITEM_NUMBER.fullmatch(item)) is not None:
            item = f"L{match[1]}"
        elif _item_destination(item) is None:
            raise Refusal("Use a List item reference such as L123 or keeper/L123.")
    with _reconciled() as (items, _groups):
        previous = position(items, label) if replace else None
        if previous is not None:
            replaced = items[previous]
            _free(replaced)
            same_commit = _row_commits(replaced, require_all=False) == set(commits)
            row["held_on"] = [hold for hold in replaced.get("held_on", [])
                              if same_commit or not hold.startswith(_ANCESTOR_HOLD)]
        elif any(entry["label"] == label for entry in items):
            raise Refusal(f"item {label!r} is already in the land line")
        if request is not None and any(index != previous and _target(entry)[:2] == (destination, branch)
                              and _request_row(entry) == request for index, entry in enumerate(items)):
            raise Refusal("This checkpoint already has a row for the destination branch.")
        if item:
            found = _find_list_item(item)
            row["item"] = _item_reference(found.destination) if found is not None else item
            if previous is None and _open_blocking(found):
                fixes: list[LineItem] = []
                others: list[LineItem] = []
                for entry in items:
                    (fixes if _open_blocking(_find_list_item(entry.get("item", ""))) else others).append(entry)
                items[:] = [*fixes, row, *others]
                return
        if previous is None:
            insert(items, row, first=first, before=before)
        else:
            items[previous] = row


def move(label: str, *, first: bool, before: str | None) -> None:
    with _reconciled() as (items, _groups):
        index = position(items, label)
        item = items[index]
        _free(item)
        if before == label:
            return
        if before is not None:
            _ = position(items, before)
        _ = items.pop(index)
        insert(items, item, first=first, before=before)


def withdraw(label: str) -> None:
    with _reconciled() as (items, _groups):
        index = position(items, label)
        _free(items[index])
        _ = items.pop(index)


def remove(label: str) -> None:
    withdraw(label)


def _row_commits(row: LineItem, *, require_all: bool = True) -> set[str]:
    batch = row["batch"]
    entries = batch_commits(batch, require_all=require_all)
    if require_all and batch and not entries:
        return set()
    return {*row["commits"], *(entry.commit for entry in entries)}


def approve(label: str, commit: str, by: str) -> None:
    """Store the producer's go for the exact checkpoint hash."""
    if not by.strip():
        raise Refusal("Name the producer who gave the go.")
    with _reconciled() as (items, _groups):
        row = items[position(items, label)]
        _free(row)
        if _row_commits(row) != {commit}:
            raise Refusal(f"The approval commit must match the exact commit of {label}.")
        if (prior := row.get("approval")) is None or (prior["by"], prior["commit"]) != (by, commit):
            row["approval"] = {"by": by, "commit": commit, "time": datetime.now(timezone.utc).isoformat()}


def _groups() -> dict[str, merge_group_record.GroupRecord]:
    from scripts.production import merge_group_record

    groups: dict[str, merge_group_record.GroupRecord] = {}
    for path in sorted((land_runs.state_dir() / "groups").glob("g-*.json")):
        try:
            groups[path.stem] = merge_group_record.load(path.stem)
        except FileNotFoundError:
            continue
    return groups


def _members(group: merge_group_record.GroupRecord) -> dict[BatchCommit, merge_group_record.Member]:
    return {member.row: member for member in group.members}


def _reconcile(items: list[LineItem], groups: dict[str, merge_group_record.GroupRecord]) -> None:
    from scripts.production import merge_bisect, merge_group_record

    owners = {(group.pinned.production, group.pinned.merge_branch, member.row): group.group_id
              for group in groups.values() if group.step is not merge_group_record.Step.DONE
              for member in group.members}
    ended = {merge_bisect.Outcome.MERGED, merge_bisect.Outcome.SENT_BACK, merge_bisect.Outcome.NEEDS_REBASE}
    remaining: list[LineItem] = []
    for row in items:
        group_id = row.get("claimed_by", "")
        request = _request_row(row)
        destination, branch, _ = _target(row)
        owner = owners.get((destination, branch, request)) if request is not None else None
        if owner:
            row["claimed_by"] = owner
        elif group_id:
            group = groups.get(group_id)
            if group is None:
                try:
                    group = merge_group_record.load(group_id)
                except FileNotFoundError:
                    pass
                else:
                    groups[group_id] = group
            if group is not None and group.step is merge_group_record.Step.DONE:
                member = _members(group).get(request) if request is not None else None
                if member is not None and member.outcome in ended:
                    continue
            row["claimed_by"] = ""
        remaining.append(row)
    items[:] = remaining


@contextmanager
def _reconciled() -> Generator[tuple[list[LineItem], dict[str, merge_group_record.GroupRecord]]]:
    refusal: Refusal | None = None
    with edited() as items:
        groups = _groups()
        _reconcile(items, groups)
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


def _claim_file(destination: str, branch: str, lines: str) -> Path:
    digest = hashlib.sha256(json.dumps([destination, branch, lines]).encode()).hexdigest()
    return land_runs.state_dir().absolute() / "groups" / "claims" / f"{digest}.txt"


def _claim(group: merge_group_record.GroupRecord) -> Claim:
    lines = "".join(f"{member.line}\n" for member in group.members)
    return Claim(group.group_id, _claim_file(group.pinned.production, group.pinned.merge_branch, lines),
                 group.pinned.production)


def claim_group(*, retry_filing: RetryFiling | None = None) -> Claim | None:
    """Claim the approved compatible rows in line order."""
    from scripts.production import merge_group_record

    with _reconciled() as (items, groups):
        _release_item_holds(items, groups, retry_filing=retry_filing)
        with _check_holds(items, retry_filing) as held:
            eligible = (row for row in items if row.get("invocation") and _approved(row)
                        and not row.get("bump", False) and not held(row))
            first = next(eligible, None)
            if first is None:
                return None
            destination, branch, policy = _target(first)
            rows = [first, *(row for row in eligible if _target(row) == (destination, branch, policy))]
        if recovery := _recoverable_claim(groups):
            raise Refusal(f"Run group {recovery.group_id} before claiming another group.")
        members: list[merge_group_record.Member] = []
        for row in rows:
            request, approval, invocation = _request_row(row), row.get("approval"), row.get("invocation")
            assert request is not None and approval is not None and invocation is not None
            members.append(merge_group_record.Member(request, invocation, row.get("item", ""), row["label"],
                                                      approval["by"], approval["commit"]))
        lines = "".join(f"{member.line}\n" for member in members)
        batch = _claim_file(destination, branch, lines)
        write_text_atomic(batch, lines)
        pinned = merge_group_record.Pinned(branch, destination, policy, "", "")
        group = merge_group_record.create(members, pinned)
        for row in rows:
            row["claimed_by"] = group.group_id
        return Claim(group.group_id, batch, destination)


def take_bump(*, retry_filing: RetryFiling | None = None) -> str:
    """Take the first approved bump and print its single command arguments."""
    with _reconciled() as (items, _groups), _check_holds(items, retry_filing) as held:
        for index, row in enumerate(items):
            if row.get("bump", False) and row.get("invocation") and _approved(row) and not held(row):
                words = shlex.split(row.get("invocation", ""))
                options_end = words.index("--") if "--" in words else len(words)
                if "--bump" not in words[:options_end]:
                    words.insert(options_end, "--bump")
                _ = items.pop(index)
                return shlex.join(["--production", row.get("destination", ""), *words])
    return ""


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


def _release_item_holds(items: list[LineItem], groups: dict[str, merge_group_record.GroupRecord], *,
                        retry_filing: RetryFiling | None = None) -> None:
    from scripts.production import merge_group_record

    running = land_runs.running_lands()
    for group_id, group in groups.items():
        hold = group.hold
        if (group.step is merge_group_record.Step.DONE or hold is None or not hold.items
                or hold.release is not merge_group_record.Release.ITEMS_CLOSED
                or not _claim(group).batch.is_file() or _running(group, running)):
            continue
        group = groups[group_id] = _file_final_receipts(group, retry_filing)
        if group.missing_final_failure_items:
            continue
        for row in items:
            if row.get("claimed_by") == group_id:
                row["held_on"] = list(dict.fromkeys((*row.get("held_on", ()), *hold.items)))
        # Keep the blockers in the line if the process ends after it archives the group.
        write_text_atomic(line_path(), json.dumps(items, indent=1) + "\n")
        groups[group_id] = group.close()
    _reconcile(items, groups)


def release_group(group_id: str) -> None:
    """Remove finished rows and release rows with List item holds."""
    from scripts.production import merge_group_record

    with _reconciled() as (items, groups):
        groups[group_id] = merge_group_record.load(group_id)
        _release_item_holds(items, groups)


def _resume_path(group: merge_group_record.GroupRecord) -> Path:
    return land_runs.state_dir() / "groups" / "resume" / group.group_id


def _resume_token(group: merge_group_record.GroupRecord) -> str:
    return f"{group.run_count} {group.plan.search_stop if group.plan is not None else 0}\n"


def _resume_requested(group: merge_group_record.GroupRecord) -> bool:
    try:
        return _resume_path(group).read_text(encoding="utf-8") == _resume_token(group)
    except FileNotFoundError:
        return False


def resume_group(group_id: str) -> None:
    """Ask the merge unit to continue a group at its search limit."""
    from scripts.production import merge_group_record

    with _reconciled():
        group = merge_group_record.load(group_id)
        if (group.step is merge_group_record.Step.DONE or group.hold is None
                or group.hold.reason is not merge_group_record.HoldReason.SEARCH_LIMIT):
            raise Refusal(f"Group {group_id} has no search limit hold.")
        write_text_atomic(_resume_path(group), _resume_token(group))


def _recoverable_claim(groups: dict[str, merge_group_record.GroupRecord]) -> Claim | None:
    from scripts.production import merge_group_record

    running = land_runs.running_lands()
    for group in groups.values():
        if group.step is merge_group_record.Step.DONE or _running(group, running):
            continue
        hold = group.hold
        if (hold is None or hold.reason is merge_group_record.HoldReason.FILING_FAILED
                or (hold.reason is merge_group_record.HoldReason.SEARCH_LIMIT and _resume_requested(group))):
            claim = _claim(group)
            if claim.batch.is_file():
                return claim
    return None


def recover_group(*, retry_filing: RetryFiling | None = None) -> Claim | None:
    """Find interrupted work or a requested resume before the next claim."""
    with _reconciled() as (items, groups):
        _release_item_holds(items, groups, retry_filing=retry_filing)
        return _recoverable_claim(groups)


def _add_holds(labels: Iterable[str], blockers: tuple[str, ...]) -> None:
    with edited() as items:
        for label in labels:
            row = items[position(items, label)]
            row["held_on"] = list(dict.fromkeys((*row.get("held_on", ()), *blockers)))


def hold_rows(labels: Iterable[str], blockers: Iterable[ListDestination]) -> None:
    """Add the blockers to all named rows in one write."""
    _add_holds(labels, tuple(map(_item_reference, blockers)))


def hold_filing_failure(labels: Iterable[str], module: str, merge_unit: str, *,
                        cause: BlockingCause, group_id: str, log: Path) -> None:
    """Hold the rows after a filing failure and report it to the merge unit."""
    evidence = json.dumps([group_id, str(log.absolute()), cause, module])
    _add_holds(labels, (f"{_FILING_FAILED}{evidence}",))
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


@contextmanager
def _check_holds(items: list[LineItem], retry_filing: RetryFiling | None) -> Generator[Callable[[LineItem], bool]]:
    @cache
    def closed(reference: str) -> bool:
        if (destination := _item_destination(reference)) is None:
            return False
        item = _load_list_item(destination)
        return item is not None and item.state == the_list.ItemState.CLOSED

    retries: dict[str, str] = {}

    def held(item: LineItem) -> bool:
        blockers = item.get("held_on", [])
        if blockers and retry_filing is not None:
            _retry_failed_filings(blockers, retries, retry_filing)
        return any(not closed(retries.get(blocker, blocker)) for blocker in blockers)

    yield held
    if retries:
        for item in items:
            if blockers := item.get("held_on"):
                item["held_on"] = list(dict.fromkeys(retries.get(blocker, blocker) for blocker in blockers))


def take_next(*, retry_filing: RetryFiling | None = None) -> str:
    """Take the next approved legacy row with all blockers closed."""
    with _reconciled() as (items, _groups), _check_holds(items, retry_filing) as held:
        for index, item in enumerate(items):
            if item.get("invocation") or item.get("claimed_by"):
                continue
            label, batch = item["label"], item["batch"]
            check_label(label)
            check_batch_path(batch)
            if not _approved(item) or held(item):
                continue
            _ = items.pop(index)
            return f"{label} {batch}" if batch else label
    return ""


def _run_claim(group_id: str) -> int:
    from scripts.production import checkpoint_gate, merge_checkpoint, merge_group_record

    group = merge_group_record.load(group_id)
    claim = _claim(group)
    expected = "".join(f"{member.line}\n" for member in group.members)
    if claim.batch.read_text(encoding="utf-8") != expected:
        raise Refusal(f"The batch file differs from the saved members of {group_id}.")
    requests = merge_checkpoint.batch_requests(claim.batch, claim.destination, "")
    production = requests[0].production
    if (production.name, production.merge_branch) != (group.pinned.production, group.pinned.merge_branch):
        raise Refusal(f"The destination branch of {group_id} changed.")
    try:
        with (merge_checkpoint.checkpoint_stop_signal(), merge_lock(production.checkout, production.name),
              land_runs.landing([request.commit for request in requests],
                                [f"{request.unit.name} {request.phase}" for request in requests])):
            group = merge_group_record.load(group_id)
            if group.hold is not None and group.hold.reason is merge_group_record.HoldReason.SEARCH_LIMIT:
                if not _resume_requested(group):
                    raise Refusal(f"Request resume-group {group_id} before you run the group again.")
            if group.step is merge_group_record.Step.DONE:
                return int(bool(group.counts.sent_back or group.counts.pending))
            return merge_checkpoint.run_batch(requests, group_id=group_id)
    except merge_checkpoint.BatchStopped:
        stop = merge_checkpoint.batch_stopped()
        return merge_checkpoint.finish_batch_stop(stop, merge_checkpoint.batch_stop_notices(requests, stop))
    except (checkpoint_gate.Stop, CheckpointRefusal) as error:
        raise Refusal(str(error)) from error
    finally:
        release_group(group_id)


def listing() -> str:
    items = read_items()
    if isinstance(items, NoLine) or not items:
        return "the land line is empty"
    rows: list[str] = []
    for number, item in enumerate(items, 1):
        named = [f"{entry.unit} {entry.phase} {entry.commit[:9]}" for entry in batch_commits(item["batch"])]
        named += [commit[:9] for commit in item["commits"]]
        rows.append(f"{number}. {item['label']}: {', '.join(named) or 'no commit'}")
    return "\n".join(rows)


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
    _ = added.add_argument("--bump", action="store_true")
    _ = added.add_argument("--replace", action="store_true")
    approval = commands.add_parser("approve", help="store the producer's go for one commit")
    _ = approval.add_argument("--label", required=True)
    _ = approval.add_argument("--commit", required=True, action="append")
    _ = approval.add_argument("--by", required=True)
    moved = commands.add_parser("move", help="move an item to a named place")
    _ = moved.add_argument("label")
    for command in (added, moved):
        where = command.add_mutually_exclusive_group(required=command is moved)
        _ = where.add_argument("--first", action="store_true")
        _ = where.add_argument("--before")
    removed = commands.add_parser("withdraw", aliases=["remove"], help="withdraw a free row")
    _ = removed.add_argument("label")
    _ = commands.add_parser("next", help="take the next legacy row")
    _ = commands.add_parser("take-bump", help="take the first approved bump and print its merge arguments")
    _ = commands.add_parser("recover-group", help="print the ID of a group to resume")
    _ = commands.add_parser("claim-group", help="claim approved rows and print the group ID")
    for name, help_text in (("run-group", "run the saved group"), ("resume-group", "request a search limit resume")):
        subcommand = commands.add_parser(name, help=help_text)
        _ = subcommand.add_argument("group_id")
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
    bump: bool = False
    replace: bool = False
    by: str = ""
    group_id: str = ""
    first: bool = False
    before: str | None = None


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv, namespace=Arguments())
    try:
        match args.command:
            case "add":
                add(args.label, batch=args.batch, commits=args.commit or [], first=args.first, before=args.before,
                    item=args.item, invocation=args.invocation, destination=args.destination, branch=args.branch,
                    policy=args.policy, bump=args.bump, replace=args.replace)
            case "approve":
                if args.commit is None or len(args.commit) != 1:
                    raise Refusal("Give one commit to approve.")
                approve(args.label, args.commit[0], args.by)
            case "move":
                move(args.label, first=args.first, before=args.before)
            case "withdraw" | "remove":
                withdraw(args.label)
            case "next":
                output = take_next()
                if output:
                    print(output)
            case "take-bump":
                if output := take_bump():
                    print(output)
            case "recover-group" | "claim-group":
                claim = recover_group() if args.command == "recover-group" else claim_group()
                if claim is not None:
                    print(claim.group_id)
            case "resume-group":
                resume_group(args.group_id)
            case "run-group":
                return _run_claim(args.group_id)
            case _:
                print(listing())
    except (Refusal, OSError, ValueError, KeyError, TypeError) as error:
        print(f"land_queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
