"""Record step events and calculate the Working count for List items."""

import secrets
from dataclasses import replace
from datetime import datetime

from scripts.production.list_records import (
    AgentQuestionAnswer, AgentQuestionAnswered, FoundWork, FoundWorkAnswer, ItemChange, ItemState,
    ItemType, ListItem, NoItemType, NoStep, StepStarted, WorkStep, is_question_type, item_type, shown_step,
)
from scripts.production.list_workflows import Workflow, workflow


def record(item: ListItem, event: StepStarted, *, source: str, moment: datetime) -> ListItem:
    for change in item.log:
        if isinstance(change.what, StepStarted) and change.what.event_id == event.event_id:
            return item
    return replace(item, log=(*item.log, ItemChange(moment, event, source)))


def working_count(before: ListItem, after: ListItem) -> int:
    if after.state is not ItemState.WORKING:
        return before.working_count
    if before.state is not ItemState.WORKING or item_type(before) is not item_type(after):
        return before.working_count + 1
    return after.working_count


def begin_again(item: ListItem) -> ListItem:
    if item.state is not ItemState.WORKING:
        return item
    return replace(item, working_count=item.working_count + 1)


def first_step(kind: ItemType | NoItemType) -> WorkStep | NoStep:
    if isinstance(kind, NoItemType):
        return NoStep.ABSENT
    match workflow(kind):
        case Workflow.CODE:
            return WorkStep.WRITING
        case Workflow.STUDY:
            return WorkStep.INVESTIGATING
        case Workflow.TASK:
            return WorkStep.TASK_WORKING
        case Workflow.QUESTION | Workflow.PLAN:
            return NoStep.ABSENT


def first_step_for_item(item: ListItem) -> WorkStep | NoStep:
    """A keyless Question can also have a report that supplies a work type."""
    return NoStep.ABSENT if is_question_type(item) else first_step(item_type(item))


_CODE_STEPS = (WorkStep.WRITING, WorkStep.REVIEWING, WorkStep.TESTING, WorkStep.MERGING)
_LATER_STEPS = (WorkStep.REVIEWING, WorkStep.TESTING, WorkStep.MERGING, WorkStep.PROVING, WorkStep.REPORTING)


def return_step(item: ListItem, found: FoundWork) -> WorkStep | NoStep:
    step = first_step_for_item(item)
    if step is not WorkStep.TASK_WORKING:
        return step
    if workflow(found.item_type) is Workflow.CODE or any(
            isinstance(entry.what, StepStarted) and entry.what.working_count == item.working_count
            and entry.what.step in _CODE_STEPS for entry in item.log):
        return WorkStep.WRITING
    return step


def _start(item: ListItem, step: WorkStep | NoStep, moment: datetime, source: str) -> ListItem:
    if isinstance(step, NoStep):
        return item
    event = StepStarted(secrets.token_hex(16), item.working_count, "the List", source, step, moment)
    return record(item, event, source=source, moment=moment)


def transition(before: ListItem, after: ListItem, moment: datetime, source: str) -> ListItem:
    """Start the first step or return to earlier work in the same write as the change."""
    count = working_count(before, after)
    if count != after.working_count:
        after = replace(after, working_count=count)
    if after.state is not ItemState.WORKING:
        return after
    for change in after.log[len(before.log):]:
        if not isinstance(change.what, AgentQuestionAnswered):
            continue
        question = change.what.question
        if (isinstance(question.subject, FoundWork) and isinstance(question.status, AgentQuestionAnswer)
                and question.status.answer is FoundWorkAnswer.ADD):
            target = return_step(after, question.subject)
            current = shown_step(after)
            if current is target or current is WorkStep.DESIGN or isinstance(target, NoStep):
                return after
            if current in _LATER_STEPS:
                after = begin_again(after)
            return _start(after, target, moment, source)
    if count != before.working_count:
        return _start(after, first_step_for_item(after), moment, source)
    return after


def created(item: ListItem) -> ListItem:
    """Count an item that starts in Working when the List creates it."""
    if item.state is not ItemState.WORKING:
        return item
    added = item.log[0]
    return transition(replace(item, state=ItemState.NEW, log=()), item, added.time, added.source)


def original_publication(initial: ListItem, saved: ListItem) -> ListItem:
    """Rebuild the first step with the original event ID. Compare all other fields."""
    index = len(initial.log)
    if index >= len(saved.log) or not isinstance(event := saved.log[index].what, StepStarted):
        return initial
    expected = created(initial)
    if len(expected.log) == index:
        return initial
    entry = expected.log[index]
    if not isinstance(entry.what, StepStarted):
        return initial
    first = replace(entry, what=replace(entry.what, event_id=event.event_id))
    return replace(expected, log=(*initial.log, first))
