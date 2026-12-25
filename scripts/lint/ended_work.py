"""Judge when the work of a folder ended (List 5699).

A work folder holds work.json (scripts/direct/work_record.py). The judgment reads only that record and the List.
It never reads the folder name, so a new name or a new place for the folder changes no result.

Work with a List item ended when the item closed. A Delivered item is open work.
Work with no item ended at the record's end time.
An unreadable record, an unreadable item and an item that the List cannot find prove no end, so the folder stays.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path

from scripts.direct import phase_paths, work_record
from scripts.lib import conf, removal_guard, session_folder

CONFIG = "work_folder"
DAY_SECONDS = 86400


class WorkKeepReason(Enum):
    WORK_OPEN = "its work has no recorded end"
    ITEM_OPEN = "its List item is not Closed"
    RECENT_END = "its work ended within work_folder.keep_days"
    RECORD_UNREADABLE = "its work.json cannot be read"
    ITEM_UNKNOWN = "the List cannot find its item"
    ITEM_UNREADABLE = "its List item cannot be read"
    NO_CLOSE_TIME = "its Closed List item has no close time"


# Each of these needs a repair, so the sweep names the folder.
FAULTS = frozenset({WorkKeepReason.RECORD_UNREADABLE, WorkKeepReason.ITEM_UNKNOWN,
                    WorkKeepReason.ITEM_UNREADABLE, WorkKeepReason.NO_CLOSE_TIME})


@dataclass(frozen=True)
class WorkFolder:
    """A folder with a work record, and the run folder that records its phases."""

    path: Path
    run: Path

    def is_named(self, name: str) -> bool:
        """Whether the record gives this List item or this id."""
        record = work_record.read(self.path)
        return isinstance(record, work_record.WorkRecord) and name.casefold() in (
            record.item.casefold(), record.id.casefold())


type WorkEnd = datetime | WorkKeepReason


def keep_seconds() -> int:
    return conf.read_or_repository(CONFIG).whole("keep_days") * DAY_SECONDS


def run_work_folders(run: Path) -> Iterator[WorkFolder]:
    """Give each work folder of a run with a phases level."""
    phases = run / phase_paths.PHASES_DIR
    if removal_guard.is_real_directory(phases):
        yield from _recorded(phases.glob(f"*/{work_record.FILE}"), run)


def unit_work_folders(unit: Path) -> Iterator[WorkFolder]:
    """Give each work folder beside a unit folder. A style ticket is one level lower."""
    for pattern in (f"[!.]*/{work_record.FILE}", f"[!.]*/[!.]*/{work_record.FILE}"):
        yield from _recorded((path for path in unit.parent.glob(pattern)
                              if path.relative_to(unit.parent).parts[0] not in (session_folder.RUN, session_folder.UNIT)), unit)


def inner_work_folders(work: WorkFolder) -> tuple[WorkFolder, ...]:
    """Give each work folder directly in a work folder: more work of a List item is one level lower."""
    return tuple(_recorded(work.path.glob(f"[!.]*/{work_record.FILE}"), work.run))


def _recorded(records: Iterable[Path], run: Path) -> Iterator[WorkFolder]:
    yield from (WorkFolder(path.parent, run) for path in sorted(records) if removal_guard.is_real_directory(path.parent))


def item_ends(items: Iterable[str]) -> dict[str, WorkEnd]:
    """Read from the List when each item closed."""
    from scripts.production import list_records

    wanted = frozenset(items)
    unreadable: set[str] = set()

    def skip(_keeper: object, identity: str) -> bool:
        unreadable.add(identity)
        return True

    if not wanted:
        return {}
    try:
        rows = list_records.scan_list_records(only_items=wanted, skip_unreadable=skip)
    except (OSError, ValueError):
        return dict.fromkeys(wanted, WorkKeepReason.ITEM_UNREADABLE)
    ends: dict[str, WorkEnd] = dict.fromkeys(wanted, WorkKeepReason.ITEM_UNKNOWN)
    for row in rows:
        item = row.item
        if item.state is not list_records.ItemState.CLOSED:
            ends[item.id] = WorkKeepReason.ITEM_OPEN
        elif isinstance(item.closed, datetime):
            ends[item.id] = item.closed
        else:
            ends[item.id] = WorkKeepReason.NO_CLOSE_TIME
    return ends | dict.fromkeys(unreadable, WorkKeepReason.ITEM_UNREADABLE)


def work_end(record: work_record.WorkRecord, items: dict[str, WorkEnd]) -> WorkEnd:
    """When the recorded work ended, or why its end is not proved."""
    if record.item:
        closed, start = items.get(record.item, WorkKeepReason.ITEM_UNKNOWN), _moment(record.start)
        if isinstance(closed, WorkKeepReason) or isinstance(start, WorkKeepReason):
            return closed if isinstance(closed, WorkKeepReason) else start
        # Work can start on a closed item.
        return max(closed, start)
    return _moment(record.end) if record.end else WorkKeepReason.WORK_OPEN


def _moment(text: str) -> WorkEnd:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return WorkKeepReason.RECORD_UNREADABLE
    return moment if moment.tzinfo is not None else WorkKeepReason.RECORD_UNREADABLE


def keep_reason(folder: Path, items: dict[str, WorkEnd], now: float, kept_for: int) -> WorkKeepReason | None:
    """Why the record or the List keeps the folder. None means that its time passed."""
    record = work_record.read(folder)
    if not isinstance(record, work_record.WorkRecord):
        return WorkKeepReason.RECORD_UNREADABLE
    end = work_end(record, items)
    if isinstance(end, WorkKeepReason):
        return end
    return WorkKeepReason.RECENT_END if end.timestamp() > now - kept_for else None
