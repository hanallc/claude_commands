"""Report List records that do not follow the workflow rules."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum, auto

from scripts.lib import cancellation, operation_deadline
from scripts.production import list_records, staff
from scripts.production.issues import source_paths
from scripts.production.list_records import ItemState, ItemType, ListItem, NoItemType, WorkStep
from scripts.production.workflow import Rules, read_rules


class FindingKind(StrEnum):
    UNREADABLE = auto()
    NO_TYPE = auto()
    STATE = auto()
    STEP = auto()
    STEP_MISSING = auto()
    MARK = auto()


@dataclass(frozen=True)
class Finding:
    number: int
    kind: FindingKind
    cause: str


def findings(items: Iterable[ListItem], rules: Rules) -> tuple[Finding, ...]:
    """Group faults by fixed keys. Use none for an absent workflow or value."""
    result: list[Finding] = []
    for item in items:
        if item.state is ItemState.CLOSED:
            continue
        kind = list_records.recorded_item_type(item)
        if isinstance(kind, NoItemType):
            name = "none"
            result.append(Finding(item.number, FindingKind.NO_TYPE, "no_type/none/none"))
        else:
            name = rules.by_type[kind]
            workflow = rules.workflows[name]
            state = item.state.name.lower()
            if item.state in (ItemState.NEW, ItemState.SCHEDULED) and state not in workflow.start:
                result.append(Finding(item.number, FindingKind.STATE, f"state/{name}/{state}"))
            step = list_records.shown_step(item)
            if isinstance(step, WorkStep):
                if step not in workflow.steps and not (kind is ItemType.TASK and step in rules.workflows["code"].steps):
                    result.append(Finding(item.number, FindingKind.STEP, f"step/{name}/{step.value}"))
            elif item.state is ItemState.WORKING and workflow.steps:
                result.append(Finding(item.number, FindingKind.STEP_MISSING, f"step_missing/{name}/none"))
        for mark in sorted(item.marks - rules.marks):
            result.append(Finding(item.number, FindingKind.MARK, f"mark/{name}/{mark.name.lower()}"))
    return tuple(result)


def scan(keeper: staff.StaffId) -> tuple[Finding, ...]:
    """Read each record separately so a damaged record cannot hide the next one."""
    rules = read_rules()
    store = list_records.item_store(keeper)
    result: list[Finding] = []
    with cancellation.deferred_stops():
        for path in source_paths(store.folder(), f"{store.prefix}*.md", sources=[]):
            cancellation.check()
            operation_deadline.check()
            identity = path.stem
            if not store.valid_id(identity):
                continue
            try:
                item = list_records.load(keeper, identity)
            except Exception as error:
                # The record store wraps a file error in ListError.
                cause = error.__context__ if isinstance(error, list_records.ListError) else error
                if isinstance(cause, FileNotFoundError):
                    continue
                if isinstance(cause, TimeoutError):
                    raise cause
                number = int(identity.removeprefix(store.prefix))
                result.append(Finding(number, FindingKind.UNREADABLE, f"unreadable/{type(error).__name__}"))
            else:
                result.extend(findings((item,), rules))
    return tuple(result)
