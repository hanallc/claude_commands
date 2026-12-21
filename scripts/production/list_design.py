"""Apply design events to one List item. The caller holds the List write lock."""
from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from scripts.production import list_settings
from scripts.production.list_records import (
    Design, DesignNeeded, DesignReady, DesignSkipped, DesignStarted, ItemMark, ItemState,
    ItemType, ListError, ListItem, NoDesign, validate_one_line,
)

WAIT_MARKS = frozenset({ItemMark.NEEDS_ME, ItemMark.WAITING_ON_QUESTION, ItemMark.BLOCKED, ItemMark.PAUSED})


class MockupChoice(StrEnum):
    FIRST = "first"
    NONE = "none"


def new_item_design(kind: ItemType, choice: MockupChoice, model: list_settings.Model) -> Design | NoDesign:
    if model is list_settings.Model.OLD:
        return NoDesign.ABSENT
    if kind is ItemType.PLAN:
        return DesignNeeded()
    if kind in (ItemType.BUG, ItemType.ENHANCEMENT, ItemType.FEATURE):
        return DesignNeeded() if choice is MockupChoice.FIRST else DesignSkipped()
    return NoDesign.ABSENT


def value(item: ListItem) -> str:
    match item.design:
        case DesignStarted(run=run, started=started):
            return f"started {run} at {started.isoformat()}"
        case DesignReady():
            return "ready"
        case DesignSkipped():
            return "skipped"
        case DesignNeeded():
            return "needed"
        case NoDesign.ABSENT:
            return "none"


def _start(item: ListItem, run: str, moment: datetime) -> ListItem:
    if item.state is not ItemState.NEW or not item.marks.isdisjoint(WAIT_MARKS):
        reason = item.state.value if item.state is not ItemState.NEW else ", ".join(sorted(item.marks & WAIT_MARKS))
        raise ListError(f"{item.id} is {reason}. The design is {value(item)}.")
    validate_one_line(run, "design run")
    return replace(item, design=DesignStarted(run, moment))


def take(item: ListItem, run: str, moment: datetime) -> ListItem:
    if isinstance(item.design, DesignStarted) and item.design.run == run:
        return item
    if not isinstance(item.design, DesignNeeded):
        raise ListError(f"{item.id} design is {value(item)}.")
    return _start(item, run, moment)


def restart(item: ListItem, ended: str, run: str, moment: datetime) -> ListItem:
    if not isinstance(item.design, DesignStarted) or item.design.run != ended or run == ended:
        raise ListError(f"{item.id} design is {value(item)}.")
    return _start(item, run, moment)


def finish(item: ListItem, run: str) -> ListItem:
    if isinstance(item.design, DesignStarted) and item.design.run == run:
        return replace(item, design=DesignReady())
    return item


def choose_mockup(item: ListItem, choice: MockupChoice) -> ListItem:
    if item.state is ItemState.NEW:
        if choice is MockupChoice.NONE and isinstance(item.design, (DesignNeeded, DesignStarted)):
            return replace(item, design=DesignSkipped())
        if choice is MockupChoice.FIRST and isinstance(item.design, DesignSkipped):
            return replace(item, design=DesignNeeded())
    return item


def ask_again(item: ListItem) -> ListItem:
    if item.state is ItemState.NEW and isinstance(item.design, DesignReady):
        return replace(item, design=DesignNeeded())
    return item


def owner_changed(item: ListItem) -> ListItem:
    if isinstance(item.design, DesignStarted):
        return replace(item, design=DesignNeeded())
    return item
