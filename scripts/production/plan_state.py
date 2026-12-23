"""Calculate the state and count that the List shows for a Plan."""

from collections.abc import Iterable
from dataclasses import dataclass

from scripts.production.list_records import FieldChange, ItemState, ListItem, NoTimestamp, PlanApproved, Timestamp


@dataclass(frozen=True)
class PlanCount:
    state: ItemState
    needs_me: bool
    closed: int
    total: int

    @property
    def text(self) -> str:
        return f"{self.closed} of {self.total} closed" if self.total else "0 of 0"


def approved(plan: ListItem) -> bool:
    if plan.state not in (ItemState.NEW, ItemState.CLOSED):
        return True
    return any(isinstance(entry.what, PlanApproved) or (
        plan.state is ItemState.CLOSED and isinstance(entry.what, FieldChange)
        and entry.what.fields.get("state", ItemState.NEW) not in (ItemState.NEW, ItemState.CLOSED)
    ) for entry in plan.log)


def was_delivered(item: ListItem, moment: Timestamp = NoTimestamp.UNSET) -> bool:
    if isinstance(moment, NoTimestamp) and item.state is ItemState.DELIVERED:
        return True
    return any(
        isinstance(entry.what, FieldChange) and entry.what.fields.get("state") is ItemState.DELIVERED
        for entry in item.log if isinstance(moment, NoTimestamp) or entry.time <= moment
    )


def counted(plan: ListItem, items: Iterable[ListItem]) -> PlanCount:
    members = [item for item in items if item.part_of == plan.number]
    total = len(members)
    closed = sum(item.state is ItemState.CLOSED for item in members)
    if plan.state is ItemState.CLOSED or not approved(plan):
        return PlanCount(plan.state, False, closed, total)
    if any(item.state is ItemState.WORKING for item in members):
        return PlanCount(ItemState.WORKING, False, closed, total)
    if any(item.state not in (ItemState.DELIVERED, ItemState.CLOSED) for item in members):
        return PlanCount(ItemState.QUEUED, False, closed, total)
    if any(was_delivered(item) for item in members):
        return PlanCount(ItemState.DELIVERED, False, closed, total)
    return PlanCount(ItemState.QUEUED, total > 0, closed, total)
