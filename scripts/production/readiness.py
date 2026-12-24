"""Check whether a Queued List item can start."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import ClassVar

from scripts.production.list_records import (
    ItemMark, ItemState, ListError, ListItem, ListSummary, Timestamp, UnassignedOwner,
)

HOLDING_MARKS = (ItemMark.NEEDS_ME, ItemMark.WAITING_ON_QUESTION, ItemMark.BLOCKED, ItemMark.PAUSED)


def item_names(numbers: Sequence[int]) -> str:
    """Name items in a sentence: "item 1124", or "items 1079 and 1112"."""
    return (f"item {numbers[0]}" if len(numbers) == 1
            else "items " + ", ".join(map(str, numbers[:-1])) + f" and {numbers[-1]}")


@dataclass(frozen=True)
class NoOwner:
    text: ClassVar[str] = "No owner"


@dataclass(frozen=True)
class HoldingMark:
    mark: ItemMark

    @property
    def text(self) -> str:
        return self.mark.value


@dataclass(frozen=True)
class OpenAfterItem:
    number: int

    @property
    def text(self) -> str:
        return f"After item {self.number}"


@dataclass(frozen=True)
class MissingAfterItem:
    number: int

    @property
    def text(self) -> str:
        return f"After item {self.number}: no such item"


@dataclass(frozen=True)
class AfterCycle:
    text: ClassVar[str] = "After links make a circle"


@dataclass(frozen=True)
class NotBefore:
    local_time: datetime
    same_day: bool

    @property
    def text(self) -> str:
        day = "" if self.same_day else f"{self.local_time:%b} {self.local_time.day} "
        return f"Not before {day}{self.local_time:%H:%M %Z}"


type Reason = NoOwner | HoldingMark | OpenAfterItem | MissingAfterItem | AfterCycle | NotBefore


@dataclass(frozen=True)
class Ready:
    """The item can start now."""


@dataclass(frozen=True)
class NotReady:
    reasons: tuple[Reason, *tuple[Reason, ...]]


def _returns_to_item(number: int, direct: tuple[int, ...], after: Mapping[int, tuple[int, ...]]) -> bool:
    pending = list(direct)
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if current == number:
            return True
        if current not in visited:
            visited.add(current)
            pending.extend(after.get(current, ()))
    return False


def readiness(item: ListItem | ListSummary, states: Mapping[int, ItemState],
              after: Mapping[int, tuple[int, ...]], not_before: Timestamp,
              now: datetime, zone: tzinfo) -> Ready | NotReady:
    """Give each reason in table order. Only direct After items must finish."""
    if item.state is not ItemState.QUEUED:
        raise ListError("Readiness applies only to a Queued item.")
    reasons: list[Reason] = []
    if item.owner is UnassignedOwner.NOT_RECORDED:
        reasons.append(NoOwner())
    reasons.extend(HoldingMark(mark) for mark in HOLDING_MARKS if mark in item.marks)
    direct = after.get(item.number, ())
    missing: list[MissingAfterItem] = []
    for number in direct:
        if number not in states:
            missing.append(MissingAfterItem(number))
        elif states[number] not in (ItemState.DELIVERED, ItemState.CLOSED):
            reasons.append(OpenAfterItem(number))
    reasons.extend(missing)
    if _returns_to_item(item.number, direct, after):
        reasons.append(AfterCycle())
    if isinstance(not_before, datetime) and not_before.astimezone(UTC) > now.astimezone(UTC):
        local = not_before.astimezone(zone)
        reasons.append(NotBefore(local, local.date() == now.astimezone(zone).date()))
    if reasons:
        return NotReady((reasons[0], *reasons[1:]))
    return Ready()
