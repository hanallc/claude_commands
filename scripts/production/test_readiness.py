"""Check the readiness table with in-memory List items."""

import unittest
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from scripts.production import staff
from scripts.production.list_records import (
    EtaStatus, ItemMark, ItemOwner, ItemState, ListError, ListItem, NoTimestamp,
    RequestedBy, Timestamp, UnassignedOwner,
)
from scripts.production.readiness import NotReady, Ready, readiness

OWNER = staff.StaffId("00000000-0000-4000-8000-000000000001")
NOW = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
ZONE = ZoneInfo("America/New_York")
QUEUED = ListItem(
    number=1, title="Check the queue", owner=OWNER, producer=OWNER, unit="", state=ItemState.QUEUED,
    next_check=NoTimestamp.UNSET, eta=EtaStatus.NOT_ASKED, unread_since=NoTimestamp.UNSET,
    parked_until=NoTimestamp.UNSET, blocked_by=(), related_to=(), requested_by=RequestedBy.NATE,
    opened=NOW, updated=NOW, closed=NoTimestamp.UNSET, closing_words="", next_step="", latest_status="",
    evidence="", done_when="", log=(),
)


@dataclass(frozen=True)
class Case:
    name: str
    expected: tuple[str, ...] = ()
    owner: ItemOwner = OWNER
    marks: tuple[ItemMark, ...] = ()
    after: dict[int, tuple[int, ...]] = field(default_factory=dict)
    not_before: Timestamp = NoTimestamp.UNSET


class ReadinessTests(unittest.TestCase):
    def test_readiness_table(self) -> None:
        states = {1: ItemState.QUEUED, 2: ItemState.WORKING, 3: ItemState.NEW,
                  4: ItemState.DELIVERED, 5: ItemState.CLOSED}
        circle = "After links make a circle"
        later = NOW + timedelta(minutes=30)
        cases = (
            Case("owner and no holds"),
            Case("no owner", ("No owner",), owner=UnassignedOwner.NOT_RECORDED),
            Case("nate owns the item", owner=UnassignedOwner.NATE),
            Case("needs me", ("Needs me",), marks=(ItemMark.NEEDS_ME,)),
            Case("waiting on question", ("Waiting on question",), marks=(ItemMark.WAITING_ON_QUESTION,)),
            Case("blocked", ("Blocked",), marks=(ItemMark.BLOCKED,)),
            Case("paused", ("Paused",), marks=(ItemMark.PAUSED,)),
            Case("new answer", marks=(ItemMark.NEW_ANSWER,)),
            Case("finished items", after={1: (4, 5)}),
            Case("open item", ("After item 2",), after={1: (2,)}),
            Case("missing item", ("After item 6: no such item",), after={1: (6,)}),
            Case("two holds", ("No owner", "Paused"), owner=UnassignedOwner.NOT_RECORDED,
                 marks=(ItemMark.PAUSED,)),
            Case("self", ("After item 1", circle), after={1: (1,)}),
            Case("two in a circle", ("After item 2", circle), after={1: (2,), 2: (1,)}),
            Case("three in a circle", ("After item 2", circle), after={1: (2,), 2: (3,), 3: (1,)}),
            Case("circle elsewhere", after={1: (4,), 4: (2,), 2: (3,), 3: (2,)}),
            Case("past", not_before=NOW - timedelta(seconds=1)),
            Case("exact time", not_before=NOW.astimezone(ZONE)),
            Case("later today", ("Not before 21:30 EST",), not_before=later),
            Case("another day", ("Not before Dec 23 14:30 EST",),
                 not_before=datetime(2026, 12, 23, 19, 30, tzinfo=UTC)),
            Case("all reasons in order",
                 ("No owner", "Needs me", "Waiting on question", "Blocked", "Paused", "After item 3",
                  "After item 2", "After item 6: no such item", circle, "Not before 21:30 EST"),
                 owner=UnassignedOwner.NOT_RECORDED,
                 marks=(ItemMark.PAUSED, ItemMark.BLOCKED, ItemMark.NEW_ANSWER,
                        ItemMark.WAITING_ON_QUESTION, ItemMark.NEEDS_ME),
                 after={1: (6, 3, 4, 2), 2: (1,)}, not_before=later),
        )
        for case in cases:
            with self.subTest(case=case.name):
                item = replace(QUEUED, owner=case.owner, marks=frozenset(case.marks))
                result = readiness(item, states, case.after, case.not_before, NOW, ZONE)
                if isinstance(result, NotReady):
                    self.assertEqual(tuple(reason.text for reason in result.reasons), case.expected)
                else:
                    self.assertEqual(result, Ready())
                    self.assertEqual(case.expected, ())

        for state in ItemState:
            if state is not ItemState.QUEUED:
                with self.subTest(state=state), self.assertRaises(ListError):
                    _ = readiness(replace(QUEUED, state=state), {1: state}, {}, NoTimestamp.UNSET, NOW, ZONE)
