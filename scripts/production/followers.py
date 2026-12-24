"""Find an unhandled end of a wait and calculate the next state."""

import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import cast

from scripts.production import plan_state
from scripts.production.list_records import (
    AFTER_CONDITION, FieldChange, ItemMark, ItemState, ItemType, ListItem, ListSummary, LogFields, NoTimestamp,
    PageFeedback, Reopened, Timestamp, UnassignedOwner, is_question_type, item_type, read_dependencies,
    read_stored_state, with_marks,
)
from scripts.production.readiness import HOLDING_MARKS


FOLLOW_SOURCE = "the List"


class NoWaitEnd(Enum):
    ABSENT = auto()


def wait_marks(marks: frozenset[ItemMark], *, waits: bool) -> frozenset[ItemMark]:
    return marks | {ItemMark.BLOCKED} if waits else marks - {ItemMark.BLOCKED}


def has_wait_mark(item: ListItem) -> bool:
    return ItemMark.BLOCKED in item.marks


def blocked_by_links_only(item: ListItem) -> bool:
    """Check the marks since the last edit that removed Blocked."""
    if not has_wait_mark(item) or not item.blocked_by or any(link.condition != AFTER_CONDITION for link in item.blocked_by):
        return False
    for entry in reversed(item.log):
        event = entry.what
        if not isinstance(event, FieldChange) or "marks" not in event.fields:
            continue
        if ItemMark.BLOCKED not in event.fields["marks"]:
            break
        if event.action == "Updated" and "next_step" in event.fields:
            return False
    return True


def before_done(item: ListItem | ListSummary) -> bool:
    return item.state in (ItemState.DELIVERED, ItemState.CLOSED)


def done_since(item: ListItem, moment: Timestamp = NoTimestamp.UNSET) -> datetime | NoWaitEnd:
    """Find the first delivery or close of the uninterrupted period that includes the given moment."""
    if isinstance(moment, NoTimestamp) and not before_done(item):
        return NoWaitEnd.ABSENT
    start = NoWaitEnd.ABSENT
    if isinstance(item.closed, datetime) and (isinstance(moment, NoTimestamp) or item.closed <= moment):
        start = item.closed
    for entry in reversed(item.log):
        if isinstance(moment, datetime) and entry.time > moment:
            continue
        event = entry.what
        if isinstance(event, Reopened) or event == "Reopened":
            break
        if isinstance(event, FieldChange):
            if event.action == "Closed" or event.fields.get("state") in (ItemState.DELIVERED, ItemState.CLOSED):
                start = entry.time
            elif "state" in event.fields:
                break
    return start


def _dependency_end(before: ListItem, records: Mapping[int, ListItem]) -> datetime | NoWaitEnd:
    if item_type(before) is not ItemType.PLAN:
        return done_since(before)
    close = NoTimestamp.UNSET
    if before.state is ItemState.CLOSED:
        end = before.closed if isinstance(before.closed, datetime) else done_since(before)
        if not isinstance(end, datetime):
            return NoWaitEnd.ABSENT
        close = end
    members = [item for item in records.values() if item.part_of == before.number]
    if plan_state.approved(before) and any(plan_state.was_delivered(item, close) for item in members):
        times = [end for item in members if isinstance(end := done_since(item, close), datetime)]
        if len(times) == len(members):
            return max(times)
    return close if isinstance(close, datetime) else NoWaitEnd.ABSENT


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
        if before is None or not isinstance(end := _dependency_end(before, by_number), datetime):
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


def _plan_done(plan: ListItem | ListSummary, members: Iterable[ListItem | ListSummary]) -> bool:
    return plan_state.counted(plan, members).state in (ItemState.DELIVERED, ItemState.CLOSED)


def done_plans(records: Mapping[int, ListItem | ListSummary]) -> frozenset[int]:
    """Count each Plan once from the records of one folder."""
    members: dict[int, list[ListItem | ListSummary]] = {}
    for row in records.values():
        if isinstance(row.part_of, int):
            members.setdefault(row.part_of, []).append(row)
    return frozenset(number for number, plan in records.items()
                     if item_type(plan) is ItemType.PLAN and _plan_done(plan, members.get(number, ())))


def link_done(number: int, befores: Mapping[int, ListItem]) -> bool:
    before = befores.get(number)
    if before is None:
        return False
    if item_type(before) is ItemType.PLAN:
        return _plan_done(before, befores.values())
    return before_done(before)


def removal_ends_wait(item: ListItem, changed: ListItem, befores: Mapping[int, ListItem]) -> bool:
    """A removed open link can end a wait before its target finishes."""
    if not _can_wait(item) or any(not link_done(link.number, befores) for link in changed.blocked_by):
        return False
    return any(not link_done(link.number, befores) for link in item.blocked_by) or isinstance(wait_end(item, befores), datetime)


def finish(before: ListItem, item: ListItem, moment: datetime,
           start_task: Callable[[ListItem, datetime], ListItem]) -> ListItem:
    """Only a Queued Task starts automatically."""
    if blocked_by_links_only(before):
        item = with_marks(item, wait_marks(item.marks, waits=False))
    if item_type(item) is ItemType.TASK and item.state is ItemState.QUEUED and not has_wait_mark(item):
        return start_task(item, moment)
    if item.start_delay_hours:
        start = moment + timedelta(hours=item.start_delay_hours)
        if isinstance(item.not_before, datetime):
            start = max(start, item.not_before)
        item = replace(item, start_delay_hours=0, not_before=start)
    if item.state is ItemState.WORKING and not is_question_type(item):
        return replace(item, state=ItemState.QUEUED, work_group="")
    return item


def pending_notices(item: ListItem) -> Iterator[PageFeedback]:
    for entry in item.log:
        notice = entry.what
        if isinstance(notice, PageFeedback) and notice.action == "follower-start" and notice.state == "pending":
            yield notice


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


WAIT_FIELDS = frozenset({"state", "blocked_by", "part_of"})


@dataclass
class WaitScan:
    """Use headers to exclude open dependencies before the job reads full items."""

    members: dict[int, list[int]] = field(default_factory=dict)
    done: set[int] = field(default_factory=set)
    waits: dict[int, tuple[int, ...]] = field(default_factory=dict)

    def collect(self, number: int, fields: Mapping[str, list[str]]) -> None:
        if fields.get("part_of"):
            self.members.setdefault(int(fields["part_of"][0]), []).append(number)
        if not fields.get("state"):
            return
        state = read_stored_state(fields["state"][0])
        if state in (ItemState.DELIVERED, ItemState.CLOSED):
            self.done.add(number)
        elif state in (ItemState.NEW, ItemState.QUEUED, ItemState.WORKING) and fields.get("blocked_by"):
            links = read_dependencies(cast(object, json.loads(fields["blocked_by"][0])))
            if links:
                self.waits[number] = tuple(link.number for link in links)

    def candidates(self) -> set[int]:
        possible = self.done | {plan for plan, members in self.members.items() if self.done.issuperset(members)}
        return {number for number, targets in self.waits.items() if possible.issuperset(targets)}
