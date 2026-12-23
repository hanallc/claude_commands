"""Notify an owner once when the earliest start time passes."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

from scripts.lib import operation_deadline
from scripts.lib.file_lock import LockResult, exclusive
from scripts.production import list_records, record_store, staff
from scripts.production.list_records import (
    ItemChange, ItemState, ListError, ListItem, NoTimestamp, NotBeforePassed, Timestamp, UnassignedOwner,
)


def pending(item: ListItem) -> Timestamp:
    if (item.state is not ItemState.QUEUED or isinstance(item.owner, UnassignedOwner)
            or not isinstance(item.not_before, datetime)):
        return NoTimestamp.UNSET
    if any(isinstance(entry.what, NotBeforePassed) and entry.what.not_before == item.not_before
           for entry in reversed(item.log)):
        return NoTimestamp.UNSET
    return item.not_before


def wake(store: record_store.NumberedRecords, item: ListItem, moment: datetime, *,
         send: Callable[[staff.StaffRow, str, str], object], save: Callable[[record_store.NumberedRecords, ListItem], None],
         clock: Callable[[], datetime]) -> None:
    """Send outside the lock. A retry after a lost receipt uses the same key."""
    due = pending(item)
    if not isinstance(due, datetime) or due.astimezone(UTC) > moment.astimezone(UTC):
        return
    assert not isinstance(item.owner, UnassignedOwner)
    owner = staff.snapshot().by_id(item.owner)
    if owner is None:
        raise ListError("the owner has no staff row")
    operation_deadline.check()
    _ = send(owner, f"Item {item.number} can start: {item.title}", f"not-before:{item.number}:{due.isoformat()}")
    with exclusive(store.lock_path(), wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        current = list_records.load(store.owner, item.id)
        if current.not_before != due or any(entry.what == NotBeforePassed(due) for entry in current.log):
            return
        receipt = ItemChange(clock(), NotBeforePassed(due), "the List")
        save(store, replace(current, log=(*current.log, receipt)))
