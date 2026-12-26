"""Calculate the state and count that the List shows for a Plan."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol, TypedDict, overload

from scripts.production.list_records import (
    FieldChange, ItemState, ItemType, ListItem, ListSummary, NoPlan, NoTimestamp, PlanApproved, Timestamp, WorkStep,
    is_question_type, item_type, shown_step, time_text,
)


def closed_text(closed: int, total: int) -> str:
    return f"{closed} of {total} closed"


@dataclass(frozen=True)
class PlanCount:
    state: ItemState
    needs_me: bool
    closed: int
    total: int

    @property
    def text(self) -> str:
        return closed_text(self.closed, self.total) if self.total else "0 of 0"


def approved(plan: ListItem | ListSummary) -> bool:
    if plan.state not in (ItemState.NEW, ItemState.CLOSED):
        return True
    if isinstance(plan, ListSummary):
        return plan.plan_approved
    return any(isinstance(entry.what, PlanApproved) or (
        plan.state is ItemState.CLOSED and isinstance(entry.what, FieldChange)
        and entry.what.fields.get("state", ItemState.NEW) not in (ItemState.NEW, ItemState.CLOSED)
    ) for entry in plan.log)


@overload
def was_delivered(item: ListSummary) -> bool: ...


@overload
def was_delivered(item: ListItem, moment: Timestamp = NoTimestamp.UNSET) -> bool: ...


@overload
def was_delivered(item: ListItem | ListSummary) -> bool: ...


def was_delivered(item: ListItem | ListSummary, moment: Timestamp = NoTimestamp.UNSET) -> bool:
    """A summary keeps an earlier delivery only for an item of a Plan."""
    if isinstance(moment, NoTimestamp) and item.state is ItemState.DELIVERED:
        return True
    if isinstance(item, ListSummary):
        return item.delivered_in_plan
    return any(
        isinstance(entry.what, FieldChange) and entry.what.fields.get("state") is ItemState.DELIVERED
        for entry in item.log if isinstance(moment, NoTimestamp) or entry.time <= moment
    )


class SavedWorkFacts(TypedDict):
    step: str | None
    part_of: int | None
    delivered_in_plan: bool
    plan_approved: bool
    not_before: str
    is_question: bool


def saved_work_facts(item: ListItem) -> SavedWorkFacts:
    step = shown_step(item)
    return SavedWorkFacts(step=step.value if isinstance(step, WorkStep) else None,
                          part_of=item.part_of if isinstance(item.part_of, int) else None,
                          delivered_in_plan=isinstance(item.part_of, int) and was_delivered(item),
                          plan_approved=item_type(item) is ItemType.PLAN and approved(item),
                          not_before=time_text(item.not_before), is_question=is_question_type(item))


def counted(plan: ListItem | ListSummary, items: Iterable[ListItem | ListSummary]) -> PlanCount:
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


class PlanRow(Protocol):
    """The fields of a List row that the closed count of its Plan needs."""

    @property
    def number(self) -> int: ...

    @property
    def part_of(self) -> int | NoPlan: ...

    @property
    def state(self) -> ItemState: ...


class PlanIndex:
    """Index the members and closed counts of the Plans in one List folder."""

    def __init__(self, rows: Iterable[PlanRow] = ()) -> None:
        numbers: set[int] = set()
        closed: dict[int, int] = {}
        self.members: dict[int, list[int]] = {}
        for row in rows:
            numbers.add(row.number)
            plan = row.part_of
            if isinstance(plan, int):
                closed[plan] = closed.get(plan, 0) + (row.state is ItemState.CLOSED)
                self.members.setdefault(plan, []).append(row.number)
        self.closed_counts: dict[int, str] = {
            plan: closed_text(closed[plan], len(members)) for plan, members in self.members.items() if plan in numbers}

    def state(self, plan: ListItem | ListSummary, read: Callable[[int], ListItem | ListSummary | None]) -> ItemState:
        members = (item for number in self.members.get(plan.number, ()) if (item := read(number)) is not None)
        return counted(plan, members).state
