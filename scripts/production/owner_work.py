"""Read an owner's work and take one ready item."""

import json
from collections.abc import Collection
from dataclasses import dataclass
from enum import Enum, auto

from scripts.lib.user_zone import user_zone
from scripts.production import list_records, queue_order, record_store, staff, the_list, work_read
from scripts.production.list_records import AllItems, ItemMark, ListItem
from scripts.production.work_read import WorkAction, WorkRow
from scripts.style.style_item import style_item_numbers


@dataclass(frozen=True)
class Taken:
    item: ListItem


class NoWork(Enum):
    NOT_IN_WORK = auto()


@dataclass(frozen=True)
class NotTaken:
    row: WorkRow | NoWork


@dataclass(frozen=True)
class UnreadableOrder:
    error: OSError | ValueError


def read(owner: staff.StaffId, *, keeper: staff.StaffId | AllItems = AllItems.INCLUDED) -> tuple[WorkRow, ...]:
    result = read_many((owner,), keeper=keeper)[owner]
    if isinstance(result, UnreadableOrder):
        raise result.error
    return result


def read_many(owners: Collection[staff.StaffId], *, keeper: staff.StaffId | AllItems = AllItems.INCLUDED,
              ) -> dict[staff.StaffId, tuple[WorkRow, ...] | UnreadableOrder]:
    """Use one List and one time for all owners in the table."""
    if not owners:
        return {}
    with record_store.shared_record_folders():
        records = list_records.scan_list_records(skip_unreadable=lambda source, identity: True)
        if not isinstance(keeper, AllItems):
            folder = list_records.list_folder_identity(keeper)
            records = tuple(row for row in records if list_records.list_folder_identity(row.keeper) == folder)
    items = tuple(record.item for record in records)
    style_items = style_item_numbers(items)
    now, zone = the_list.now(), user_zone()
    results: dict[staff.StaffId, tuple[WorkRow, ...] | UnreadableOrder] = {}
    for owner in owners:
        try:
            order = queue_order.read(owner)
        except (OSError, ValueError) as error:
            results[owner] = UnreadableOrder(error)
        else:
            results[owner] = work_read.work_read(owner, items, order=order, now=now, zone=zone,
                                                 style_items=style_items.get(owner, frozenset[int]()))
    return results


def take(keeper: staff.StaffId, identity: str, owner: staff.StaffId, *, source: str) -> Taken | NotTaken:
    """Read outside the lock. Read again if the item changed or a dependency opened."""
    def selected() -> WorkRow | NoWork:
        return next((row for row in read(owner, keeper=keeper) if row.item.id == identity), NoWork.NOT_IN_WORK)

    while True:
        row = selected()
        if isinstance(row, NoWork) or row.action is not WorkAction.TAKE:
            return NotTaken(row)
        try:
            return Taken(the_list.start_item(keeper, identity, {}, source=source, expected=row.item))
        except the_list.StartItemChanged:
            continue
        except the_list.TaskWaiting:
            # An unreadable Plan member can keep the start unsafe even when the work read still offers it.
            current = selected()
            if isinstance(current, WorkRow) and current.action is WorkAction.TAKE:
                raise
            return NotTaken(current)


def step_text(row: WorkRow) -> str:
    return row.step.value if isinstance(row.step, list_records.WorkStep) else ""


def action_text(row: WorkRow) -> str:
    return row.action.name.lower().replace("_", "-")


def reason_text(row: WorkRow) -> str:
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
