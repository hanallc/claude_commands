"""Read an owner's work and take one ready item."""

import json
from dataclasses import dataclass
from enum import Enum, auto

from scripts.lib.user_zone import user_zone
from scripts.production import list_records, queue_order, record_store, staff, the_list, work_read
from scripts.production.list_records import AllItems, ItemMark, ListItem
from scripts.production.work_read import WorkAction, WorkRow


@dataclass(frozen=True)
class Taken:
    item: ListItem


class NoWork(Enum):
    NOT_IN_WORK = auto()


@dataclass(frozen=True)
class NotTaken:
    row: WorkRow | NoWork


def read(owner: staff.StaffId, *, keeper: staff.StaffId | AllItems = AllItems.INCLUDED) -> tuple[WorkRow, ...]:
    with record_store.shared_record_folders():
        records = list_records.scan_list_records(skip_unreadable=lambda source, identity: True)
        if not isinstance(keeper, AllItems):
            folder = list_records.list_folder_identity(keeper)
            records = tuple(row for row in records if list_records.list_folder_identity(row.keeper) == folder)
    return work_read.work_read(owner, (record.item for record in records), order=queue_order.read(owner),
                               now=the_list.now(), zone=user_zone())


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


def _action(row: WorkRow) -> str:
    return row.action.name.lower().replace("_", "-")


def _reasons(row: WorkRow) -> str:
    return ", ".join(reason.text for reason in row.reasons)


def take_output(keeper: staff.StaffId, identity: str, caller: staff.StaffRow) -> str:
    result = take(keeper, identity, caller.id, source=caller.name)
    if isinstance(result, Taken):
        return f"{result.item.id} Working"
    row = result.row
    if isinstance(row, NoWork):
        return "not taken: the item is outside your work"
    return f"not taken: {row.state.value} {_action(row)} {_reasons(row)}".rstrip()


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
                          "action": _action(row), "reasons": [reason.text for reason in row.reasons]})
        else:
            lines.append("\t".join((row.state.value, str(place or ""), item.id, mark or "", item.work_group,
                                    item.title, _action(row), _reasons(row))))
    if as_json:
        return json.dumps({"owner": owner, "items": items}, ensure_ascii=False)
    return "\n".join(lines) if lines else "The queue is empty."
