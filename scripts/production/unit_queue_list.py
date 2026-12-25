"""Do each unit queue command on the List, for an owner whose work source is the List (List 1103).

The caller holds the unit queue lock and the List admission. An add that makes an item is three writes: the pending
row, the item, and its place in the owner's queue. Each command first finishes a pending row, so a stop between two
writes loses nothing and makes no second item.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from scripts.direct import phase_paths, plan_history, work_record
from scripts.lib import conf
from scripts.production import item_refs, list_records, queue_order, staff, the_list, unit_queue_map, waits_on
from scripts.production.list_records import ItemDependency, ItemState, ItemType
from scripts.production.unit_queue_map import MadeItem, NamedItem, NotMoved, QueueRow

_ITEM_WORDS = re.compile(r"(?:list|item)\s+([1-9][0-9]*)\b", re.IGNORECASE)


@dataclass(frozen=True)
class AfterWork:
    """The items that an entry waits for. The words name work that has no item."""

    items: tuple[int, ...] = ()
    words: str = ""


@dataclass(frozen=True)
class ListQueue:
    """The queue map of one owner, and the List that holds its items."""

    owner: staff.StaffRow
    route: the_list.ReportRoute

    @property
    def source(self) -> str:
        return f"{self.owner.name}, /unit:queue"

    def add(self, rows: tuple[QueueRow, ...], words: str, after: str) -> tuple[QueueRow, ...]:
        """Add an entry. A repeat of an add that stopped finishes its row and adds no second one."""
        finished = self.finish_pending(rows)
        if any(_pending(row) and (row.words, row.after) == (words, after) for row in rows):
            return finished
        row_number = max((row.number for row in finished), default=0) + 1
        if (named := named_item(self.route.keeper, words)) is not None:
            if after:
                wait = after_work(self.owner, self.route.keeper, after)
                _ = the_list.wait_after(self.route.keeper, f"L{named.number}", wait.items, wait.words, source=self.source)
            added = (*finished, QueueRow(row_number, words, after, named))
            unit_queue_map.save(self.owner.id, added)
            return added
        # Resolve the reference first. A failed reference in a pending row would stop every later command.
        wait = after_work(self.owner, self.route.keeper, after)
        reserved = the_list.reserve_numbers(self.route.keeper, 1)[0]
        added = (*finished, QueueRow(row_number, words, after, MadeItem(reserved.number, pending=True)))
        unit_queue_map.save(self.owner.id, added)
        _ = make_item(self.owner, self.route, words, reserved.number, wait, ItemState.QUEUED, approved=False,
                      source=self.source, changes={})
        return self.finish_pending(added)

    def finish_pending(self, rows: tuple[QueueRow, ...]) -> tuple[QueueRow, ...]:
        """Make the item of each pending row and set its place, when they are missing. Then end the pending state."""
        for index, row in enumerate(rows):
            if not isinstance(row.item, MadeItem) or not row.item.pending:
                continue
            if not _exists(self.route.keeper, row.item.number):
                wait = after_work(self.owner, self.route.keeper, row.after)
                _ = make_item(self.owner, self.route, row.words, row.item.number, wait, ItemState.QUEUED, approved=False,
                              source=self.source, changes={})
            self._place(f"L{row.item.number}")
            rows = (*rows[:index], replace(row, item=replace(row.item, pending=False)), *rows[index + 1:])
            unit_queue_map.save(self.owner.id, rows)
        return rows

    def remove_stale_places(self, rows: tuple[QueueRow, ...]) -> None:
        """Repair the order if a command stopped after it saved an item."""
        with queue_order.locked(self.owner.id):
            order = queue_order.read(self.owner.id)
            placed = set(order)
            for row in rows:
                if isinstance(row.item, NotMoved):
                    continue
                identity = f"L{row.item.number}"
                if identity in placed:
                    item = list_records.load(self.route.keeper, identity)
                    if item.state is not ItemState.QUEUED or item.owner != self.owner.id:
                        placed.remove(identity)
            remaining = tuple(identity for identity in order if identity in placed)
            if remaining != order:
                queue_order.write(self.owner.id, remaining)

    def done(self, rows: tuple[QueueRow, ...]) -> None:
        """End the first open row. The unit opened its work."""
        for row in self.open_rows(rows)[:1]:
            self._end(row, the_list.QueueRowEnd.OPENED)

    def clear(self, rows: tuple[QueueRow, ...]) -> None:
        """End each open row. Only an item that its row made can close."""
        for row in self.open_rows(rows):
            self._end(row, the_list.QueueRowEnd.REMOVED)

    def open_rows(self, rows: tuple[QueueRow, ...]) -> tuple[QueueRow, ...]:
        """Give each row whose item has no "queue done" entry for it. A row that did not move is never open."""
        return tuple(row for row in rows if not isinstance(row.item, NotMoved) and not the_list.queue_row_ended(
            list_records.load(self.route.keeper, f"L{row.item.number}"), unit_queue_map.row_key(self.owner.id, row)))

    def _end(self, row: QueueRow, end: the_list.QueueRowEnd) -> None:
        assert not isinstance(row.item, NotMoved)
        _ = the_list.end_queue_row(self.route.keeper, f"L{row.item.number}", unit_queue_map.row_key(self.owner.id, row), end,
                                   owner=self.owner.id, made=isinstance(row.item, MadeItem), source=self.source)

    def _place(self, identity: str) -> None:
        """Put the item after the other Queued items of the owner, when it has no place."""
        with queue_order.locked(self.owner.id):
            order = queue_order.read(self.owner.id)
            item = list_records.load(self.route.keeper, identity)
            if identity not in order and item.state is ItemState.QUEUED and item.owner == self.owner.id:
                queue_order.write(self.owner.id, queue_order.placed(order, identity, top=False))


def make_item(owner: staff.StaffRow, route: the_list.ReportRoute, words: str, number: int, wait: AfterWork,
              state: ItemState, *, approved: bool, source: str, changes: the_list.ItemChanges) -> list_records.ListItem:
    limit = conf.read_or_repository("the_list", missing_keys_from_repository=True).whole("max_chars.title")
    title = words if len(words) <= limit else words[:limit - 1].rstrip() + "…"
    kind = the_list.approved_type(title) if approved else the_list.likely_type(title)
    # The work read omits Questions.
    fields: the_list.ItemChanges = {
        "item_type": ItemType.ENHANCEMENT if kind is ItemType.QUESTION else kind,
        "state": state, "producer": route.producer, "unit": route.unit,
        "blocked_by": tuple(ItemDependency(before, the_list.AFTER_CONDITION) for before in wait.items)}
    if title != words:
        fields["description"] = words
    fields.update(changes)
    fields.update(the_list.wait_for_words(wait.words, marks=fields.get("marks", frozenset())))
    return the_list.add(route.keeper, title, owner=owner.id, source=source, changes=fields,
                        number=the_list.ReservedNumber(number), requested_by=owner.id, from_unit_queue=True)


def _exists(keeper: staff.StaffId, number: int) -> bool:
    return list_records.item_store(keeper).path(f"L{number}").exists()


def named_item(keeper: staff.StaffId, words: str) -> NamedItem | None:
    """Give the item that the entry starts with: "List 12", "item 12", "L12" or a phase ID such as l12-page."""
    found = _ITEM_WORDS.match(words)
    identity = f"L{found[1]}" if found else item_refs.phase_item(words)
    number = int(identity[1:]) if identity else 0
    return NamedItem(number) if number and _exists(keeper, number) else None


def after_work(owner: staff.StaffRow, keeper: staff.StaffId, reference: str) -> AfterWork:
    """Return open items or words for work without an item. Work on main and finished items cause no wait."""
    if not reference:
        return AfterWork()
    if item_refs.LIST_ITEM.fullmatch(reference.upper()):
        identities = frozenset({reference.upper()})
    else:
        repo = owner.worktree.path if isinstance(owner.worktree, staff.PresentWorktree) else None
        members = staff.local_snapshot()
        found = (waits_on.state(reference, repo=repo, snapshot=members, read_run=plan_history.read_run_events)
                 if repo is not None else waits_on.NotFound())
        if isinstance(found, waits_on.OnMain):
            return AfterWork()
        if repo is not None and isinstance(found, waits_on.NotOnMain):
            message = waits_on.git(repo, "show", "-s", "--format=%B", found.commit).stdout
            identities = item_refs.named_work_items((message,), message.splitlines()[:1])
        else:
            identities = _phase_items(reference, members)
    items = [list_records.load(keeper, identity) for identity in identities
             if _exists(keeper, int(identity[1:]))]
    if not items:
        return AfterWork(words=f"After {reference}")
    return AfterWork(tuple(sorted(item.number for item in items if not the_list.before_done(item))))


def _pending(row: QueueRow) -> bool:
    return isinstance(row.item, MadeItem) and row.item.pending


def _phase_items(reference: str, members: staff.StaffSnapshot) -> frozenset[str]:
    """Read the item from the phase ID or the phase folder's work.json."""
    unit, _, phase = reference.partition("/")
    if identity := item_refs.phase_item(phase):
        return frozenset({identity})
    member = next((row for row in staff.active(members, "unit") if row.name == unit), None)
    if member is None or not isinstance(member.run, staff.OpenRun):
        return frozenset()
    try:
        directory = phase_paths.phase_directory(member.run.path, phase)
    except ValueError:
        return frozenset()
    record = work_record.read(directory)
    if isinstance(record, work_record.WorkRecord) and record.id == phase and item_refs.LIST_ITEM.fullmatch(record.item):
        return frozenset({record.item})
    return frozenset()


def run(command: str, owner: staff.StaffRow, rows: tuple[QueueRow, ...], words: str, after: str) -> list[str]:
    """Do one unit queue command and give the open rows, each with its item."""
    queue = ListQueue(owner, the_list.report_route(owner.id, staff.local_snapshot()))
    queue.remove_stale_places(rows)
    if command == "add":
        rows = queue.add(rows, words, after)
    else:
        rows = queue.finish_pending(rows)
        if command == "done":
            queue.done(rows)
        elif command == "clear":
            queue.clear(rows)
    return [shown(row) for row in queue.open_rows(rows)]


def shown(row: QueueRow) -> str:
    assert not isinstance(row.item, NotMoved)
    after = f", after {row.after}" if row.after else ""
    return f"{row.words} (L{row.item.number}{after})"
