"""Calculate the work that an owner sees and the actions that the owner can take."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, tzinfo
from enum import Enum, auto

from scripts.production import plan_state, staff
from scripts.production.list_records import (
    AFTER_CONDITION, DesignNeeded, DesignStarted, ItemState, ItemType, ListItem, ListSummary, NoStep, WorkStep,
    UnassignedOwner, is_question_type, item_type, shown_step,
)
from scripts.production.readiness import HOLDING_MARKS, HoldingMark, NotReady, Reason, readiness


class WorkCase(Enum):
    PLAN = auto()
    SCHEDULED = auto()
    HELD = auto()
    STYLE = auto()
    WORKING = auto()
    READY = auto()
    NOT_READY = auto()
    DESIGN_NEEDED = auto()
    DESIGN_STARTED = auto()
    WAITS_FOR_BUTTON = auto()


class WorkAction(Enum):
    NOTHING = auto()
    CONTINUE = auto()
    TAKE = auto()
    TAKE_STYLE_TICKETS = auto()
    TAKE_DESIGN = auto()
    CONTINUE_DESIGN = auto()


class NoPlace(Enum):
    NOT_IN_QUEUE = auto()


@dataclass(frozen=True)
class WorkRow[T: ListItem | ListSummary]:
    item: T
    state: ItemState
    case: WorkCase
    action: WorkAction
    place: int | NoPlace
    reasons: tuple[Reason, ...]
    step: WorkStep | NoStep


_NO_STYLE_ITEMS: frozenset[int] = frozenset()
_STATE_ORDER = (ItemState.WORKING, ItemState.QUEUED, ItemState.SCHEDULED, ItemState.NEW)


@dataclass(frozen=True)
class WorkList[T: ListItem | ListSummary]:
    states: dict[int, ItemState]
    after: dict[int, tuple[int, ...]]
    by_owner: dict[staff.StaffId, list[T]]
    open_owners: frozenset[str]


def prepare[T: ListItem | ListSummary](items: Iterable[T]) -> WorkList[T]:
    """Count each Plan and collect the links and owners once for the whole List."""
    states: dict[int, ItemState] = {}
    after: dict[int, tuple[int, ...]] = {}
    members: defaultdict[int, list[T]] = defaultdict(list)
    plans: list[T] = []
    by_owner: defaultdict[staff.StaffId, list[T]] = defaultdict(list)
    open_owners: set[str] = set()
    for item in items:
        if item.state is not ItemState.CLOSED:
            open_owners.add(str(item.owner))
        states[item.number] = item.state
        kind = item_type(item)
        after[item.number] = tuple(link.number for link in item.blocked_by
                                   if kind is ItemType.TASK or link.condition == AFTER_CONDITION)
        if isinstance(item.part_of, int):
            members[item.part_of].append(item)
        if kind is ItemType.PLAN:
            plans.append(item)
        if not isinstance(item.owner, UnassignedOwner) and item.state is not ItemState.ANSWERED and not is_question_type(item):
            by_owner[item.owner].append(item)
    # After links use the counted state of Plans from every owner.
    for plan in plans:
        states[plan.number] = plan_state.counted(plan, members[plan.number]).state

    return WorkList(states, after, by_owner, frozenset(open_owners))


def work_read[T: ListItem | ListSummary](owner: staff.StaffId, items: Iterable[T], *, order: tuple[str, ...],
                                         now: datetime, zone: tzinfo, style_items: frozenset[int] = _NO_STYLE_ITEMS,
                                         ) -> tuple[WorkRow[T], ...]:
    return owner_rows(owner, prepare(items), order=order, now=now, zone=zone, style_items=style_items)


def owner_rows[T: ListItem | ListSummary](owner: staff.StaffId, work: WorkList[T], *, order: tuple[str, ...],
                                          now: datetime, zone: tzinfo, style_items: frozenset[int] = _NO_STYLE_ITEMS,
                                          ) -> tuple[WorkRow[T], ...]:
    states, after = work.states, work.after
    mine = work.by_owner.get(owner, [])
    positions = {identity: index for index, identity in enumerate(order)}
    visible = [(states[item.number], item) for item in mine
               if states[item.number] not in (ItemState.DELIVERED, ItemState.CLOSED)]

    def sort_key(entry: tuple[ItemState, T]) -> tuple[int, int, int]:
        state, item = entry
        rank = 0
        if state is ItemState.QUEUED:
            rank = len(order) + 1 if item_type(item) is ItemType.PLAN else positions.get(item.id, len(order))
        return _STATE_ORDER.index(state), rank, item.number

    rows: list[WorkRow[T]] = []
    queued = 0
    found_ready = False
    for state, item in sorted(visible, key=sort_key):
        kind = item_type(item)
        place: int | NoPlace = NoPlace.NOT_IN_QUEUE
        if state is ItemState.QUEUED and kind is not ItemType.PLAN:
            queued += 1
            place = queued

        action = WorkAction.NOTHING
        reasons: tuple[Reason, ...] = ()
        holds = tuple(HoldingMark(mark) for mark in HOLDING_MARKS if mark in item.marks)
        if kind is ItemType.PLAN and state is not ItemState.NEW:
            case = WorkCase.PLAN
        elif state is ItemState.SCHEDULED:
            case = WorkCase.SCHEDULED
        elif not holds and kind is not ItemType.PLAN and item.number in style_items:
            case = WorkCase.STYLE
            action = WorkAction.TAKE_STYLE_TICKETS
        elif state is ItemState.QUEUED:
            result = readiness(item, states, after, item.not_before, now, zone)
            if isinstance(result, NotReady):
                case = WorkCase.HELD if holds else WorkCase.NOT_READY
                reasons = result.reasons
            else:
                case = WorkCase.READY
                linked_task = kind is ItemType.TASK and any(link.condition == AFTER_CONDITION for link in item.blocked_by)
                if not found_ready or linked_task:
                    action = WorkAction.TAKE
                found_ready = True
        elif holds:
            case = WorkCase.HELD
            reasons = holds
        elif state is ItemState.WORKING:
            case = WorkCase.WORKING
            action = WorkAction.CONTINUE
        elif isinstance(item.design, DesignNeeded):
            case = WorkCase.DESIGN_NEEDED
            action = WorkAction.TAKE_DESIGN
        elif isinstance(item.design, DesignStarted):
            case = WorkCase.DESIGN_STARTED
            action = WorkAction.CONTINUE_DESIGN
        else:
            case = WorkCase.WAITS_FOR_BUTTON
        rows.append(WorkRow(item, state, case, action, place, reasons, shown_step(item)))
    return tuple(rows)
