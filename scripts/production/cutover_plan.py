"""Plan the List cutover and compare its result with the stopped records."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum, auto

from scripts.production.list_records import (
    FieldChange, ItemChange, ItemMark, ItemState, ItemType, ListItem, LogFields, NoSchedule,
    NoQuestionItem, NoStep, QuestionItemKind, StepStarted, WorkStep, is_question_type, item_type, schedule_fields,
    shown_step,
)
from scripts.production.step_events import first_step_for_item, record, working_count
from scripts.production.the_list import AFTER_CONDITION, follow_scheduled

_SOURCE = "the List cutover"


class ChangeReason(Enum):
    FIRST_STEP = auto()
    AFTER_RUN = auto()
    LINK_MARK = auto()
    QUESTION_WORKING = auto()


@dataclass(frozen=True)
class PlannedChange:
    before: ListItem
    after: ListItem
    reasons: tuple[ChangeReason, ...]


class FaultKind(Enum):
    CHANGE_NOT_MADE = auto()
    UNPLANNED_CHANGE = auto()
    RECORD_LOST = auto()
    RECORD_ADDED = auto()
    OWNER_CHANGED = auto()
    RUN_KEPT = auto()
    STEP_MISSING = auto()


@dataclass(frozen=True)
class Fault:
    number: int
    kind: FaultKind


def _missing_step(item: ListItem) -> WorkStep | NoStep:
    if item.state is ItemState.WORKING and shown_step(item) is NoStep.ABSENT:
        return first_step_for_item(item)
    return NoStep.ABSENT


def _blocked_by_links_only(item: ListItem) -> bool:
    if item.state is not ItemState.QUEUED or ItemMark.BLOCKED not in item.marks:
        return False
    if not item.blocked_by or any(link.condition != AFTER_CONDITION for link in item.blocked_by):
        return False
    for entry in reversed(item.log):
        event = entry.what
        if not isinstance(event, FieldChange) or "marks" not in event.fields:
            continue
        if ItemMark.BLOCKED not in event.fields["marks"]:
            break
        if event.action == "Updated" and "next_step" in event.fields:
            return False
    return True


def _updated(item: ListItem, fields: LogFields, moment: datetime) -> ListItem:
    entry = ItemChange(moment, FieldChange("Updated", fields), _SOURCE)
    return replace(item, log=(*item.log, entry))


def plan_changes(items: Iterable[ListItem], moment: datetime) -> tuple[PlannedChange, ...]:
    changes: list[PlannedChange] = []
    for before in items:
        after = before
        reasons: list[ChangeReason] = []
        step = _missing_step(before)
        if isinstance(step, WorkStep):
            event_id = f"cutover-{before.number}-{before.working_count}"
            event = StepStarted(event_id, before.working_count, "the List", _SOURCE, step, moment)
            after = record(after, event, source=_SOURCE, moment=moment)
            reasons.append(ChangeReason.FIRST_STEP)

        run = follow_scheduled(before)
        if run is not None and item_type(before) is not ItemType.TASK:
            after = replace(after, state=ItemState.QUEUED, not_before=run.start, schedule=NoSchedule.UNSET)
            after = _updated(after, {"state": after.state, "not_before": run.start, "schedule": after.schedule}, moment)
            reasons.append(ChangeReason.AFTER_RUN)

        if _blocked_by_links_only(after):
            after = replace(after, marks=after.marks - {ItemMark.BLOCKED})
            after = _updated(after, {"marks": after.marks}, moment)
            reasons.append(ChangeReason.LINK_MARK)

        if before.state is ItemState.NEW and is_question_type(before):
            kind = before.question_kind
            if kind is NoQuestionItem.ORDINARY:
                kind = before.keyless_question_kind
            if kind is QuestionItemKind.TO_NATE:
                after = replace(after, state=ItemState.WORKING)
                after = replace(after, working_count=working_count(before, after))
                reasons.append(ChangeReason.QUESTION_WORKING)

        if reasons:
            changes.append(PlannedChange(before, after, tuple(reasons)))
    return tuple(sorted(changes, key=lambda change: change.before.number))


def faults(before: Iterable[ListItem], changes: Iterable[PlannedChange], after: Iterable[ListItem]) -> tuple[Fault, ...]:
    original = {item.number: item for item in before}
    planned = {change.before.number: change.after for change in changes}
    actual = {item.number: item for item in after}
    found: list[Fault] = []
    for number in sorted(original.keys() | actual.keys()):
        if number not in actual:
            found.append(Fault(number, FaultKind.RECORD_LOST))
            continue
        item = actual[number]
        if number not in original:
            found.append(Fault(number, FaultKind.RECORD_ADDED))
        else:
            expected = planned.get(number, original[number])
            if item != expected or schedule_fields(item.schedule) != schedule_fields(expected.schedule):
                kind = FaultKind.CHANGE_NOT_MADE if number in planned else FaultKind.UNPLANNED_CHANGE
                found.append(Fault(number, kind))
            if item.owner != original[number].owner:
                found.append(Fault(number, FaultKind.OWNER_CHANGED))
        if follow_scheduled(item) is not None and item_type(item) is not ItemType.TASK:
            found.append(Fault(number, FaultKind.RUN_KEPT))
        if isinstance(_missing_step(item), WorkStep):
            found.append(Fault(number, FaultKind.STEP_MISSING))
    return tuple(found)
