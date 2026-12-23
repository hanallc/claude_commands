"""Show the ticket totals of a style team on one List item."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Generator, Iterable
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, cast

from scripts.production import staff, unit_queue_map

if TYPE_CHECKING:
    from scripts.production.list_records import ItemOwner, ListItem, ListSummary

_TAG = "style team"
_START = "start"


def _style_item(item: ListItem | ListSummary) -> bool:
    return item.state != "Closed" and any(tag.text == _TAG for tag in item.tags)


def style_item_numbers(items: Iterable[ListItem | ListSummary]) -> dict[ItemOwner, frozenset[int]]:
    numbers: dict[ItemOwner, set[int]] = {}
    for item in items:
        if _style_item(item):
            numbers.setdefault(item.owner, set()).add(item.number)
    return {owner: frozenset(group) for owner, group in numbers.items()}


class TicketCounts:
    """Publish the count only after the outer ledger transaction ends."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection: sqlite3.Connection = connection
        self.pending: set[staff.StaffId] = set()

    @contextmanager
    def selection(self) -> Generator[None]:
        try:
            yield
        finally:
            self._publish_pending()

    def changed(self, owner: staff.StaffId) -> None:
        self.pending.add(owner)
        self._publish_pending()

    def _publish_pending(self) -> None:
        if not self.connection.in_transaction:
            for owner in self.pending:
                self.refresh(owner)
            self.pending.clear()

    def refresh(self, owner: staff.StaffId, *, start: bool = False) -> None:
        try:
            if staff.is_owner():
                _ = _refresh(owner, lambda: _status(owner, self.connection), start=start)
            else:
                # The ledger is on the Mac. The List and the owner's queue are on natedev.
                _ = staff.record_command(__file__, [owner, _status(owner, self.connection), *([_START] if start else [])],
                                         main)
        except Exception as error:
            print(f"style tickets for {owner}: {' '.join(str(error).splitlines())}", file=sys.stderr)


def main(argv: list[str]) -> int:
    """Save the count that the Mac read from its ledger."""
    owner, status, *start = argv
    return _refresh(staff.StaffId(owner), lambda: status, start=start == [_START])


def _refresh(owner: staff.StaffId, read_status: Callable[[], str], *, start: bool) -> int:
    try:
        if not unit_queue_map.moved(owner):
            return 0
        from scripts.lib.file_lock import exclusive
        from scripts.list_stop import admission
        from scripts.production import unit_queue

        with exclusive(unit_queue.state_path(owner).with_suffix(".lock")), admission.operation(wait=False) as access:
            if access is admission.Admission.STOPPED:
                print(f"style tickets for {owner}: the List is stopped", file=sys.stderr)
                return 1
            if unit_queue_map.moved(owner):
                _ = _publish(owner, read_status(), start=start)
        return 0
    except Exception as error:
        print(f"style tickets for {owner}: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return 1


def publish_in_stop(owner: staff.StaffRow) -> ListItem:
    """The caller holds the queue lock and the List stop."""
    if isinstance(owner.worktree, staff.PresentWorktree):
        from scripts.style import style_ledger

        database = style_ledger.ledger_location(owner.worktree.path).database
        if database.exists():
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
                item = _publish(owner.id, _status(owner.id, connection), start=True)
                assert item is not None
                return item
    item = _publish(owner.id, _status(owner.id, None), start=True)
    assert item is not None
    return item


def _status(owner: staff.StaffId, connection: sqlite3.Connection | None) -> str:
    opened, merged, dropped = 0, 0, 0
    if connection is not None:
        opened, merged, dropped = cast(tuple[int, int, int], connection.execute(
            "SELECT count(*) FILTER (WHERE state IN ('assigned','checkpointed')), "
            + "count(*) FILTER (WHERE state='merged'), count(*) FILTER (WHERE state='dropped') "
            + "FROM tickets WHERE unit=?", (owner,)).fetchone())
    return f"{opened} open, {merged} merged, {dropped} dropped"


def _publish(owner: staff.StaffId, status: str, *, start: bool) -> ListItem | None:
    from scripts.production import the_list
    from scripts.production.list_records import EtaStatus, ItemState, ItemType, Tag

    route = the_list.report_route(owner, staff.local_snapshot())
    item = next((row for row in the_list.records(route.keeper) if row.owner == owner and _style_item(row)), None)
    if item is None and not start:
        return None
    if item is None:
        return the_list.add(route.keeper, "Style tickets", owner=owner, source="style", requested_by=owner,
                            changes={"producer": route.producer, "unit": route.unit, "item_type": ItemType.TASK,
                                     "state": ItemState.WORKING, "eta": EtaStatus.NO_ETA_YET,
                                     "tags": (Tag(_TAG),), "latest_status": status})
    if item.latest_status != status:
        return the_list.update(route.keeper, item.id, {"latest_status": status}, source="style")
    return item


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
