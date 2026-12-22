"""Record step events and calculate the Working count for List items."""

from dataclasses import replace
from datetime import datetime

from scripts.production.list_records import ItemChange, ItemState, ListItem, StepStarted, item_type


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
