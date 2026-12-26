"""Read an owner's work and take one ready item."""

import json
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from enum import Enum, auto

from scripts.lib.user_zone import user_zone
from scripts.production import list_records, queue_order, readiness, record_store, staff, the_list, work_read
from scripts.production.list_records import AllItems, ItemMark, ListItem, ListSummary
from scripts.production.work_read import NoPlace, WorkAction, WorkCase, WorkRow
from scripts.style.style_item import style_item_numbers


@dataclass(frozen=True)
class Taken:
    item: ListItem


class NoWork(Enum):
    NOT_IN_WORK = auto()


@dataclass(frozen=True)
class NotTaken:
    row: WorkRow[ListSummary] | NoWork


@dataclass(frozen=True)
class UnreadableOrder:
    error: OSError | ValueError | RecursionError
    rows: tuple[WorkRow[ListSummary], ...]


@dataclass(frozen=True)
class OwnerWork:
    by_owner: dict[staff.StaffId, tuple[WorkRow[ListSummary], ...] | UnreadableOrder]
    open_owners: frozenset[str]


def read(owner: staff.StaffId, *, keeper: staff.StaffId | AllItems = AllItems.INCLUDED) -> tuple[WorkRow[ListSummary], ...]:
    result = read_many((owner,), keeper=keeper).by_owner[owner]
    if isinstance(result, UnreadableOrder):
        raise result.error
    return result


def read_many(owners: Collection[staff.StaffId], *, keeper: staff.StaffId | AllItems = AllItems.INCLUDED) -> OwnerWork:
    """Use one List and one time for all owners in the table."""
    with record_store.shared_record_folders():
        items: list[ListSummary] = the_list.display_projected_list_records(
            lambda row: row.summary, lambda source, item, _: the_list.list_summary(source, item),
            only_keeper=keeper, require_current=True)
    return _from_items(owners, items, work_read.prepare(items), the_list.now(), user_zone())


def _from_items(owners: Collection[staff.StaffId], items: Sequence[ListSummary],
                work: work_read.WorkList[ListSummary], now: datetime, zone: tzinfo) -> OwnerWork:
    style_items = style_item_numbers(items)
    results: dict[staff.StaffId, tuple[WorkRow[ListSummary], ...] | UnreadableOrder] = {}
    for owner in owners:
        style = style_items.get(owner, frozenset[int]())
        try:
            order = queue_order.read(owner)
        except (OSError, ValueError, RecursionError) as error:
            rows = work_read.owner_rows(owner, work, order=(), now=now, zone=zone, style_items=style)
            results[owner] = UnreadableOrder(error, rows)
        else:
            results[owner] = work_read.owner_rows(owner, work, order=order, now=now, zone=zone, style_items=style)
    return OwnerWork(results, work.open_owners)


class NoResult(Enum):
    STYLE_ITEM = auto()


@dataclass(frozen=True)
class QueuedWork:
    place: int | NoPlace
    result: readiness.Ready | readiness.NotReady | NoResult

    def text(self, *, delay_items: Collection[int] = ()) -> str:
        if isinstance(self.result, readiness.Ready):
            return "Ready"
        if isinstance(self.result, NoResult):
            return ""
        after = [reason.number for reason in self.result.reasons
                 if isinstance(reason, readiness.OpenAfterItem) and reason.number not in delay_items]
        parts = ["After " + readiness.item_names(after)] if after else []
        parts.extend(reason.text for reason in self.result.reasons
                     if not isinstance(reason, (readiness.HoldingMark, readiness.OpenAfterItem)))
        return ", ".join(parts)


def _result(row: WorkRow[ListSummary]) -> readiness.Ready | readiness.NotReady | NoResult:
    if row.case is WorkCase.READY:
        return readiness.Ready()
    # Only a style item in the queue has no reason.
    return readiness.NotReady((row.reasons[0], *row.reasons[1:])) if row.reasons else NoResult.STYLE_ITEM


def queued_work(items: Sequence[ListSummary], now: datetime, zone: tzinfo, *,
                closed_imports: Iterable[int] = ()) -> dict[str, QueuedWork]:
    """Use the page's List scan. Read orders only for owners with Queued work."""
    work = work_read.prepare(items)
    for number in closed_imports:
        _ = work.states.setdefault(number, list_records.ItemState.CLOSED)
    owners = {owner for owner, rows in work.by_owner.items()
              if any(row.state is list_records.ItemState.QUEUED and row.kind is not list_records.ItemType.PLAN
                     for row in rows)}
    queued: dict[str, QueuedWork] = {}
    for group in _from_items(owners, items, work, now, zone).by_owner.values():
        rows = group.rows if isinstance(group, UnreadableOrder) else group
        for row in rows:
            if isinstance(row.place, int):
                place = NoPlace.NOT_IN_QUEUE if isinstance(group, UnreadableOrder) else row.place
                queued[row.item.key] = QueuedWork(place, _result(row))
    # Questions and items without an owner have no queue place.
    for item in items:
        if item.state is list_records.ItemState.QUEUED and item.kind is not list_records.ItemType.PLAN and item.key not in queued:
            result = readiness.readiness(item, work.states, work.after, item.not_before, now, zone)
            queued[item.key] = QueuedWork(NoPlace.NOT_IN_QUEUE, result)
    return queued


def take(keeper: staff.StaffId, identity: str, owner: staff.StaffId, *, source: str) -> Taken | NotTaken:
    """Read outside the lock. Read again if the item changed or a dependency opened."""
    def selected() -> WorkRow[ListSummary] | NoWork:
        return next((row for row in read(owner, keeper=keeper) if row.item.id == identity), NoWork.NOT_IN_WORK)

    while True:
        try:
            expected = list_records.load(keeper, identity)
        except (OSError, list_records.ListError, RecursionError):
            return NotTaken(NoWork.NOT_IN_WORK)
        row = selected()
        if isinstance(row, NoWork) or row.action is not WorkAction.TAKE:
            return NotTaken(row)
        try:
            return Taken(the_list.start_item(keeper, identity, {}, source=source, expected=expected))
        except the_list.StartItemChanged:
            continue
        except the_list.TaskWaiting:
            # An unreadable Plan member can keep the start unsafe even when the work read still offers it.
            current = selected()
            if isinstance(current, WorkRow) and current.action is WorkAction.TAKE:
                raise
            return NotTaken(current)


def step_text[T: ListItem | ListSummary](row: WorkRow[T]) -> str:
    return row.step.value if isinstance(row.step, list_records.WorkStep) else ""


def action_text[T: ListItem | ListSummary](row: WorkRow[T]) -> str:
    return row.action.name.lower().replace("_", "-")


def reason_text[T: ListItem | ListSummary](row: WorkRow[T]) -> str:
    return ", ".join(reason.text for reason in row.reasons)


def take_output(keeper: staff.StaffId, identity: str, caller: staff.StaffRow) -> str:
    result = take(keeper, identity, caller.id, source=caller.name)
    if isinstance(result, Taken):
        return f"{result.item.id} Working"
    row = result.row
    if isinstance(row, NoWork):
        return "not taken: the item is outside your work"
    return f"not taken: {row.state.value} {action_text(row)} {reason_text(row)}".rstrip()


def queue_output(owner: staff.StaffId, members: staff.StaffSnapshot, as_json: bool) -> str:
    items: list[dict[str, object]] = []
    lines: list[str] = []
    for row in read(owner):
        item = row.item
        mark = next((mark.value for mark in ItemMark if mark in item.marks), None)
        place = row.place if isinstance(row.place, int) else None
        if as_json:
            producer = members.by_id(item.producer)
            top = (producer is not None and isinstance(producer.top_item, staff.TopItem)
                   and producer.top_item.number == item.number)
            items.append({"id": item.id, "title": item.title, "state": row.state.value, "place": place,
                          "work_group": item.work_group or None, "mark": mark, "top": top,
                          "action": action_text(row), "reasons": [reason.text for reason in row.reasons],
                          "step": step_text(row) or None})
        else:
            lines.append("\t".join((row.state.value, str(place or ""), item.id, mark or "", item.work_group,
                                    item.title, action_text(row), reason_text(row), step_text(row))))
    if as_json:
        return json.dumps({"owner": owner, "items": items}, ensure_ascii=False)
    return "\n".join(lines) if lines else "The queue is empty."
