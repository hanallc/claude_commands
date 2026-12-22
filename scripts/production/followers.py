"""Find an unhandled end of a wait and calculate the next state."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import cast

from scripts.production.list_records import (
    AFTER_CONDITION, FieldChange, ItemMark, ItemState, ItemType, ListItem, ListSummary, LogFields, PageFeedback,
    Reopened, UnassignedOwner, is_question_type, item_type, with_marks,
)
from scripts.production.readiness import HOLDING_MARKS


FOLLOW_SOURCE = "the List"


class NoWaitEnd(Enum):
    ABSENT = auto()


def wait_marks(marks: frozenset[ItemMark], *, waits: bool) -> frozenset[ItemMark]:
    return marks | {ItemMark.BLOCKED} if waits else marks - {ItemMark.BLOCKED}


def has_wait_mark(item: ListItem) -> bool:
    return wait_marks(item.marks, waits=False) != item.marks


def before_done(item: ListItem | ListSummary) -> bool:
    return item.state in (ItemState.DELIVERED, ItemState.CLOSED)


def done_since(item: ListItem) -> datetime | NoWaitEnd:
    """Find the first delivery or close after the last return to open work."""
    if not before_done(item):
        return NoWaitEnd.ABSENT
    start = item.closed if isinstance(item.closed, datetime) else NoWaitEnd.ABSENT
    for entry in reversed(item.log):
        event = entry.what
        if isinstance(event, Reopened) or event == "Reopened":
            break
        if isinstance(event, FieldChange):
            if event.action == "Closed" or event.fields.get("state") in (ItemState.DELIVERED, ItemState.CLOSED):
                start = entry.time
            elif "state" in event.fields:
                break
    return start


def _can_wait(item: ListItem) -> bool:
    if not item.blocked_by or is_question_type(item):
        return False
    if item.state is ItemState.WORKING and not has_wait_mark(item):
        return False
    if item.state not in (ItemState.NEW, ItemState.QUEUED, ItemState.WORKING):
        return False
    return item_type(item) is ItemType.TASK or all(link.condition == AFTER_CONDITION for link in item.blocked_by)


def wait_end(item: ListItem, befores: Iterable[ListItem] | Mapping[int, ListItem]) -> datetime | NoWaitEnd:
    """A close after delivery does not start a second wait."""
    if not _can_wait(item):
        return NoWaitEnd.ABSENT
    by_number = (cast(Mapping[int, ListItem], befores) if isinstance(befores, Mapping)
                 else {row.number: row for row in befores})
    ends: list[datetime] = []
    for link in item.blocked_by:
        before = by_number.get(link.number)
        if before is None or not isinstance(end := done_since(before), datetime):
            return NoWaitEnd.ABSENT
        ends.append(end)
    last = max(ends)
    if isinstance(item.opened, datetime) and item.opened > last:
        return NoWaitEnd.ABSENT
    for entry in reversed(item.log):
        event = entry.what
        if isinstance(event, PageFeedback) and event.action == "follower-start" and entry.time >= last:
            return NoWaitEnd.ABSENT
        if isinstance(event, FieldChange) and entry.time > last:
            # The wait itself can return a Working item to the queue before the owner gets a notice.
            queued = event.fields.get("state") is ItemState.QUEUED and entry.source != FOLLOW_SOURCE
            if "blocked_by" in event.fields or queued:
                return NoWaitEnd.ABSENT
    return last


def removed_link(before: ListItem, changed: ListItem) -> bool:
    task = item_type(before) is ItemType.TASK
    return any((task or link.condition == AFTER_CONDITION) and link not in changed.blocked_by
               for link in before.blocked_by)


def clear_last_delay(before: ListItem, changed: ListItem) -> ListItem:
    """The delay belongs to the After links."""
    if (changed.start_delay_hours and any(link.condition == AFTER_CONDITION for link in before.blocked_by)
            and not any(link.condition == AFTER_CONDITION for link in changed.blocked_by)):
        return replace(changed, start_delay_hours=0)
    return changed


def removal_ends_wait(item: ListItem, changed: ListItem, befores: Mapping[int, ListItem]) -> bool:
    """A removed open link can end a wait before its target finishes."""
    if not _can_wait(item) or any(link.number not in befores or not before_done(befores[link.number])
                                  for link in changed.blocked_by):
        return False
    return (any(link.number not in befores or not before_done(befores[link.number]) for link in item.blocked_by)
            or isinstance(wait_end(item, befores), datetime))


def finish(item: ListItem, moment: datetime, start_task: Callable[[ListItem, datetime], ListItem]) -> ListItem:
    """Only a Queued Task starts automatically."""
    item = with_marks(item, wait_marks(item.marks, waits=False))
    if item_type(item) is ItemType.TASK:
        if item.state is ItemState.QUEUED:
            return start_task(item, moment)
    elif item.start_delay_hours:
        item = replace(item, start_delay_hours=0, not_before=moment + timedelta(hours=item.start_delay_hours))
    if item.state is ItemState.WORKING:
        return replace(item, state=ItemState.QUEUED, work_group="")
    return item


def needs_notice(item: ListItem) -> bool:
    return (item.state is not ItemState.NEW and not isinstance(item.owner, UnassignedOwner)
            and (item.state is not ItemState.QUEUED or item.marks.isdisjoint(HOLDING_MARKS)))


def changed_fields(before: ListItem, after: ListItem) -> LogFields:
    fields: LogFields = {}
    if before.state is not after.state:
        fields["state"] = after.state
    if before.work_group != after.work_group:
        fields["work_group"] = after.work_group
    if before.start_delay_hours != after.start_delay_hours:
        fields["start_delay_hours"] = after.start_delay_hours
    if isinstance(after.not_before, datetime) and before.not_before != after.not_before:
        fields["not_before"] = after.not_before
    return fields
