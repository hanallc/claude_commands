"""The queue of checkpoints that wait for the integrate job.

The land runner takes each item with `next`, in order. Each item has a label, which is the runner's own
line, and the commits it lands: the third field of each line of its batch file, and each `--commit`.
The units board reads the line to show the place of a checkpoint that waits to land.

Usage:
  land_queue.py add LABEL [--batch PATH] [--commit HASH ...] [--item LNUMBER|KEEPER/LNUMBER] [--first | --before LABEL]
  land_queue.py move LABEL (--first | --before LABEL)
  land_queue.py remove LABEL
  land_queue.py next
  land_queue.py list
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, StrEnum, auto
from functools import cache
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from scripts.lib import file_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import land_runs, staff, the_list, waits_on
from scripts.production.investigation import ListDestination as ListDestination

HASH = re.compile(r"[0-9a-f]{7,40}")
_ITEM_NUMBER = re.compile(r"L?([1-9][0-9]*)")
_ITEM_REFERENCE = re.compile(r"([^/\s]+)/L([1-9][0-9]*)")
_FILING_FAILED = "filing-failed:"
_BLOCKING_TAG = the_list.Tag("merge blocking")


class LineItem(TypedDict):
    label: str
    batch: str
    commits: list[str]
    added: str
    item: NotRequired[str]
    held_on: NotRequired[list[str]]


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


def batch_commits(batch: str) -> tuple[BatchCommit, ...]:
    """The unit, phase and commit of each batch line; a line whose third field is not a hash is not a commit."""
    if not batch:
        return ()
    try:
        lines = Path(batch).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()
    found: list[BatchCommit] = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and HASH.fullmatch(fields[2]):
            found.append(BatchCommit(fields[0], fields[1], fields[2]))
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


def add(label: str, *, batch: str, commits: list[str], first: bool, before: str | None, item: str = "") -> None:
    check_label(label)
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
                     "added": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if item:
        if (match := _ITEM_NUMBER.fullmatch(item)) is not None:
            item = f"L{match[1]}"
        elif _item_destination(item) is None:
            raise Refusal("Use a List item reference such as L123 or keeper/L123.")
    with edited() as items:
        if any(entry["label"] == label for entry in items):
            raise Refusal(f"item {label!r} is already in the land line")
        if item:
            found = _find_list_item(item)
            row["item"] = _item_reference(found.destination) if found is not None else item
            if _open_blocking(found):
                fixes: list[LineItem] = []
                others: list[LineItem] = []
                for entry in items:
                    (fixes if _open_blocking(_find_list_item(entry.get("item", ""))) else others).append(entry)
                items[:] = [*fixes, row, *others]
                return
        insert(items, row, first=first, before=before)


def move(label: str, *, first: bool, before: str | None) -> None:
    with edited() as items:
        item = items.pop(position(items, label))
        insert(items, item, first=first, before=before)


def remove(label: str) -> None:
    with edited() as items:
        _ = items.pop(position(items, label))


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


def take_next(*, retry_filing: RetryFiling | None = None) -> str:
    """Take the first row with all blockers closed. Keep its saved batch path.

    The retry receives the module, log path, group ID, and cause.
    """
    @cache
    def closed(reference: str) -> bool:
        if (destination := _item_destination(reference)) is None:
            return False
        item = _load_list_item(destination)
        return item is not None and item.state == the_list.ItemState.CLOSED

    with edited() as items:
        retries: dict[str, str] = {}
        output = ""
        for index, item in enumerate(items):
            if blockers := item.get("held_on"):
                if retry_filing is not None:
                    _retry_failed_filings(blockers, retries, retry_filing)
                if not all(closed(retries.get(blocker, blocker)) for blocker in blockers):
                    continue
            label, batch = item["label"], item["batch"]
            check_label(label)
            check_batch_path(batch)
            _ = items.pop(index)
            output = f"{label} {batch}" if batch else label
            break
        if retries:
            for item in items:
                if blockers := item.get("held_on"):
                    item["held_on"] = list(dict.fromkeys(retries.get(blocker, blocker) for blocker in blockers))
        return output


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
    moved = commands.add_parser("move", help="move an item to a named place")
    _ = moved.add_argument("label")
    for command in (added, moved):
        where = command.add_mutually_exclusive_group(required=command is moved)
        _ = where.add_argument("--first", action="store_true")
        _ = where.add_argument("--before")
    removed = commands.add_parser("remove", help="remove an item")
    _ = removed.add_argument("label")
    _ = commands.add_parser("next", help="remove the first eligible row and print its label and any batch path")
    _ = commands.add_parser("list", help="print the line")
    return root


class Arguments(argparse.Namespace):
    command: str = ""
    label: str = ""
    batch: str = ""
    commit: list[str] | None = None
    item: str = ""
    first: bool = False
    before: str | None = None


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv, namespace=Arguments())
    try:
        match args.command:
            case "add":
                add(args.label, batch=args.batch, commits=args.commit or [], first=args.first, before=args.before,
                    item=args.item)
            case "move":
                move(args.label, first=args.first, before=args.before)
            case "remove":
                remove(args.label)
            case "next":
                output = take_next()
                if output:
                    print(output)
            case _:
                print(listing())
    except (Refusal, OSError, ValueError, KeyError, TypeError) as error:
        print(f"land_queue: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
