"""Check the owner report with in-memory items and staff rows."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime

from scripts.production import staff
from scripts.production.list_records import (
    EtaStatus, ItemState, ItemType, ListItem, NoTimestamp, RequestedBy, ScheduledRun,
)
from scripts.production.owner_report import UnitMeaning, owner_report, resolve


def member(number: int, kind: staff.Kind, name: str, parent: staff.StaffRow | staff.StaffRoot = staff.STAFF_ROOT) -> staff.StaffRow:
    identity = staff.StaffId(f"00000000-0000-4000-8000-{number:012d}")
    reports_to = parent if isinstance(parent, staff.StaffRoot) else staff.ReportsTo(parent.id)
    unit_type = staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit()
    return staff.StaffRow(identity, kind, name, reports_to, current_session=identity, unit_type=unit_type)


ALPHA = member(1, "producer", "Alpha")
BETA = member(2, "producer", "Beta")
OWNER = member(3, "showrunner", "River")
OTHER = member(4, "showrunner", "Lake")
SOUND = member(5, "unit", "Sound", OWNER)
LIGHT = member(6, "unit", "Light", OTHER)
WORKER = member(7, "worker", "Sound", LIGHT)
STAFF = staff.StaffSnapshot((ALPHA, BETA, OWNER, OTHER, WORKER, LIGHT, SOUND))
NOW = datetime(2026, 12, 22, tzinfo=UTC)
ITEM = ListItem(
    number=1154, title="Check the mix", owner=OWNER.id, producer=ALPHA.id, unit="Sound", state=ItemState.WORKING,
    next_check=NoTimestamp.UNSET, eta=EtaStatus.NOT_ASKED, unread_since=NoTimestamp.UNSET,
    parked_until=NoTimestamp.UNSET, blocked_by=(), related_to=(), requested_by=RequestedBy.NATE,
    opened=NOW, updated=NOW, closed=NoTimestamp.UNSET, closing_words="", next_step="Sound checks the mix.",
    latest_status="", evidence="", done_when="", log=(),
)


class OwnerReportTests(unittest.TestCase):
    def test_empty_unit(self) -> None:
        self.assertEqual(resolve("", OWNER.id, STAFF).meaning, UnitMeaning.EMPTY)

    def test_owner_id_and_current_name_precede_unit_names(self) -> None:
        record = replace(STAFF, rows=(replace(LIGHT, name=OWNER.name), OWNER))
        for value in (OWNER.id, OWNER.name):
            with self.subTest(value=value):
                match = resolve(value, OWNER.id, record)
                self.assertEqual((match.meaning, match.row), (UnitMeaning.OWNER, OWNER))

    def test_duplicate_units_use_the_owners_production(self) -> None:
        record = replace(STAFF, rows=(replace(LIGHT, name="Sound"), SOUND, OWNER, OTHER))
        match = resolve("Sound", OWNER.id, record)
        self.assertEqual((match.meaning, match.row), (UnitMeaning.OWN_PRODUCTION, SOUND))
        self.assertEqual(resolve("Sound", ALPHA.id, record).meaning, UnitMeaning.NOT_RESOLVED)

    def test_other_unit_by_name_and_worker_by_id(self) -> None:
        for value, row in (("Light", LIGHT), (WORKER.id, WORKER)):
            with self.subTest(value=value):
                match = resolve(value, OWNER.id, STAFF)
                self.assertEqual((match.meaning, match.row), (UnitMeaning.OTHER_UNIT, row))

    def test_former_unit_name_does_not_resolve(self) -> None:
        record = replace(STAFF, rows=(OWNER, replace(SOUND, former_names=("Audio",))))
        self.assertEqual(resolve("Audio", OWNER.id, record).meaning, UnitMeaning.NOT_RESOLVED)

    def test_unit_and_worker_share_a_name(self) -> None:
        self.assertEqual(resolve("Sound", OWNER.id, STAFF).row, SOUND)

    def test_open_counts_and_entries_by_producer_and_number(self) -> None:
        items = (
            replace(ITEM, number=1142, title="Check the lamps", producer=BETA.id, owner=OTHER.id, unit="Light"),
            replace(ITEM, number=2576, title="Review the plan", next_step="The producer reviews the plan."),
            ITEM,
            replace(ITEM, number=9, owner=OTHER.id, state=ItemState.QUEUED),
            replace(ITEM, number=8, unit="Free text", state=ItemState.NEW),
            replace(ITEM, number=7, unit="", state=ItemState.ANSWERED, item_type=ItemType.QUESTION),
            replace(ITEM, number=6, unit="River", state=ItemState.SCHEDULED, schedule=ScheduledRun(NOW, "Check the mix")),
            replace(ITEM, number=5, state=ItemState.CLOSED, closed=NOW, closing_words="The mix is ready."),
            replace(ITEM, number=4, state=ItemState.DELIVERED),
        )
        owners = tuple(item.owner for item in items)
        report = owner_report(iter(items), STAFF)
        self.assertEqual(tuple(item.owner for item in items), owners)
        self.assertEqual(report.counts, {
            UnitMeaning.EMPTY: 1, UnitMeaning.OWNER: 1, UnitMeaning.OWN_PRODUCTION: 3,
            UnitMeaning.OTHER_UNIT: 1, UnitMeaning.NOT_RESOLVED: 1,
        })
        self.assertEqual([(entry.number, entry.match.meaning) for entry in report.entries], [
            (8, UnitMeaning.NOT_RESOLVED), (9, UnitMeaning.OTHER_UNIT),
            (1154, UnitMeaning.OWN_PRODUCTION), (2576, UnitMeaning.OWN_PRODUCTION),
            (1142, UnitMeaning.OWN_PRODUCTION),
        ])
        by_number = {item.number: item for item in items}
        for entry in report.entries:
            item = by_number[entry.number]
            with self.subTest(number=item.number):
                self.assertEqual((entry.title, entry.producer, entry.owner, entry.unit, entry.next_step),
                                 (item.title, item.producer, item.owner, item.unit, item.next_step))
