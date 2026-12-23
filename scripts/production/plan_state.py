"""Calculate the state and count that the List shows for a Plan."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import TypedDict, overload

from scripts.production.list_records import (
    FieldChange, ItemState, ItemType, ListItem, ListSummary, NoTimestamp, PlanApproved, Timestamp, WorkStep,
    is_question_type, item_type, shown_step, time_text,
)


@dataclass(frozen=True)
class PlanCount:
    state: ItemState
    needs_me: bool
    closed: int
    total: int

    @property
    def text(self) -> str:
        return f"{self.closed} of {self.total} closed" if self.total else "0 of 0"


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


def part_counts(items: Collection[ListItem | ListSummary]) -> dict[int, PlanCount]:
    """Count the members of each Plan that has members in one List folder."""
    members: dict[int, list[ListItem | ListSummary]] = {}
    for item in items:
        if isinstance(item.part_of, int):
            members.setdefault(item.part_of, []).append(item)
    return {plan.number: counted(plan, members[plan.number]) for plan in items if plan.number in members}
