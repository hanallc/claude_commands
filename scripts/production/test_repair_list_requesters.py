"""Test the repair of old List records that name a producer as the requester (List 3016)."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib import conf
from scripts.production import list_records, repair_list_requesters, staff, the_list
from scripts.production.staff_test_support import StaffTestCase, fixture_member

PRODUCER = staff.StaffId("00000000-0000-4000-8000-0000000000a1")
OLD_RECORD = """---
number: 7
requested_by: "ada"
---

## Next step

requested_by: "ada" stays in a text section.\r
- {"fields": {"requested_by": "ada"}}

## Log

- {"time": "2026-12-15T15:12:43+00:00", "source": "ada", "action": "Added", "fields": {"title": "T", "requested_by": "ada"}}
- {"time": "2026-12-15T16:03:46+00:00", "source": "ada", "action": "Updated", "fields": {"next_step": "ada acts"}}
"""


class RequesterRepairTests(unittest.TestCase):
    def test_only_the_header_and_the_log_entries_change_and_each_line_ending_stays(self) -> None:
        migration = repair_list_requesters.migrated(OLD_RECORD, {"ada": PRODUCER})
        self.assertEqual(migration.count, 2)
        self.assertEqual(migration.unmapped, set[str]())
        expected = (OLD_RECORD.replace('requested_by: "ada"\n---', f'requested_by: "{PRODUCER}"\n---')
                    .replace('"title": "T", "requested_by": "ada"', f'"title": "T", "requested_by": "{PRODUCER}"'))
        self.assertEqual(migration.text, expected)

    def test_nate_and_staff_ids_stay_and_an_unmapped_name_is_reported(self) -> None:
        record = OLD_RECORD.replace('"ada"', '"nate"')
        migration = repair_list_requesters.migrated(record, {"ada": PRODUCER})
        self.assertEqual((migration.text, migration.count, migration.unmapped), (record, 0, set[str]()))
        migration = repair_list_requesters.migrated(OLD_RECORD, {})
        self.assertEqual((migration.text, migration.count, migration.unmapped), (OLD_RECORD, 0, {"ada"}))

    def test_a_name_that_two_rows_hold_maps_to_no_row(self) -> None:
        parent = staff.StaffRoot()
        rows = (staff.StaffRow(PRODUCER, "producer", "ada", parent, current_session=PRODUCER, former_names=("old",)),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000a2"), "producer", "old", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000a3")))
        self.assertEqual(repair_list_requesters.producer_ids(staff.StaffSnapshot(rows)), {"ada": PRODUCER})

    def test_repair_counts_and_writes_only_with_write(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "L7.md"
            _ = path.write_bytes(OLD_RECORD.encode())
            self.assertEqual(repair_list_requesters.repair(Path(folder), {"ada": PRODUCER}, write=False).values, 2)
            self.assertEqual(path.read_bytes(), OLD_RECORD.encode())
            outcome = repair_list_requesters.repair(Path(folder), {"ada": PRODUCER}, write=True)
            self.assertEqual((outcome.records, outcome.values, outcome.unmapped), (1, 2, {}))
            self.assertIn(b"stays in a text section.\r\n", path.read_bytes())
            self.assertEqual(repair_list_requesters.repair(Path(folder), {}, write=False).unmapped, {})
            _ = path.write_bytes(OLD_RECORD.encode())
            self.assertEqual(repair_list_requesters.repair(Path(folder), {}, write=False).unmapped, {"ada": ["L7"]})


class RepairedRecordTests(StaffTestCase):
    def test_a_record_with_a_producer_name_is_refused_until_the_repair_and_then_loads(self) -> None:
        keeper = fixture_member("producer", name="ada")
        _ = write_config_fixture(conf.path("console"), f"page.list.owner={keeper.id}\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "list-state")})))
        item = the_list.add(keeper.id, "Check the repair", owner=list_records.UnassignedOwner.NATE, source="ada",
                            changes={}, requested_by=keeper.id)
        path = list_records.item_store(keeper.id).path(item.id)
        _ = path.write_bytes(path.read_bytes().replace(f'requested_by: "{keeper.id}"'.encode(), b'requested_by: "ada"')
                             .replace(f'"requested_by": "{keeper.id}"'.encode(), b'"requested_by": "ada"'))
        with self.assertRaises(list_records.ListError) as raised:
            _ = list_records.load(keeper.id, item.id)
        self.assertIn(f"{item.id}: invalid list item: invalid requester 'ada': give nate, a staff ID or a filing session. "
                      + f"The List producer repairs old records with: {list_records.REQUESTER_REPAIR}", str(raised.exception))
        names = repair_list_requesters.producer_ids(staff.snapshot())
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            outcome = repair_list_requesters.repair(path.parent, names, write=True)
        self.assertEqual(outcome.unmapped, {})
        self.assertEqual(list_records.load(keeper.id, item.id).requested_by, keeper.id)


if __name__ == "__main__":
    _ = unittest.main()
