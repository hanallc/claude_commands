"""Calculate the state and count that the List shows for a Plan."""

from collections.abc import Iterable
from dataclasses import dataclass

from scripts.production.list_records import FieldChange, ItemState, ListItem, PlanApproved


@dataclass(frozen=True)
class PlanCount:
    state: ItemState
    needs_me: bool
    closed: int
    total: int

    @property
    def text(self) -> str:
        return f"{self.closed} of {self.total} closed" if self.total else "0 of 0"


def _was_delivered(item: ListItem) -> bool:
    return item.state is ItemState.DELIVERED or any(
        isinstance(entry.what, FieldChange) and entry.what.fields.get("state") is ItemState.DELIVERED
        for entry in item.log
    )


def counted(plan: ListItem, items: Iterable[ListItem]) -> PlanCount:
    members = [item for item in items if item.part_of == plan.number]
    total = len(members)
    closed = sum(item.state is ItemState.CLOSED for item in members)
    approved = plan.state is not ItemState.NEW or any(isinstance(entry.what, PlanApproved) for entry in plan.log)
    if not approved or plan.state is ItemState.CLOSED:
        return PlanCount(plan.state, False, closed, total)
    if any(item.state is ItemState.WORKING for item in members):
        return PlanCount(ItemState.WORKING, False, closed, total)
    if any(item.state not in (ItemState.DELIVERED, ItemState.CLOSED) for item in members):
        return PlanCount(ItemState.QUEUED, False, closed, total)
    if any(_was_delivered(item) for item in members):
        return PlanCount(ItemState.DELIVERED, False, closed, total)
    return PlanCount(ItemState.QUEUED, total > 0, closed, total)
