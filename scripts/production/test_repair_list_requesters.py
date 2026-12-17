"""Test the repair of old List records that name a producer as the requester (List 3016)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.production import repair_list_requesters, staff

PRODUCER = staff.StaffId("00000000-0000-4000-8000-0000000000a1")
OLD_RECORD = """---
number: 7
requested_by: "ada"
---
- {"time": "2026-12-15T15:12:43+00:00", "source": "ada", "action": "Added", "fields": {"title": "T", "requested_by": "ada"}}
- {"time": "2026-12-15T16:03:46+00:00", "source": "ada", "action": "Updated", "fields": {"next_step": "ada acts"}}
"""


class RequesterRepairTests(unittest.TestCase):
    def test_an_old_record_gets_the_staff_id_in_the_header_and_the_added_entry(self) -> None:
        text, count = repair_list_requesters.migrated(OLD_RECORD, {"ada": PRODUCER})
        self.assertEqual(count, 2)
        self.assertIn(f'requested_by: "{PRODUCER}"\n', text)
        self.assertIn(f'"requested_by": "{PRODUCER}"', text)
        self.assertIn('"source": "ada"', text)
        self.assertIn('"next_step": "ada acts"', text)

    def test_nate_and_staff_ids_stay(self) -> None:
        record = OLD_RECORD.replace('"ada"', '"nate"')
        self.assertEqual(repair_list_requesters.migrated(record, {"ada": PRODUCER}), (record, 0))

    def test_a_name_that_two_rows_hold_maps_to_no_row(self) -> None:
        parent = staff.StaffRoot()
        rows = (staff.StaffRow(PRODUCER, "producer", "ada", parent, current_session=PRODUCER, former_names=("old",)),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000a2"), "producer", "old", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000a3")))
        self.assertEqual(repair_list_requesters.producer_ids(staff.StaffSnapshot(rows)), {"ada": PRODUCER})

    def test_repair_counts_and_writes_only_with_write(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "L7.md"
            _ = path.write_text(OLD_RECORD, encoding="utf-8")
            self.assertEqual(repair_list_requesters.repair(Path(folder), {"ada": PRODUCER}, write=False), (1, 2))
            self.assertEqual(path.read_text(encoding="utf-8"), OLD_RECORD)
            self.assertEqual(repair_list_requesters.repair(Path(folder), {"ada": PRODUCER}, write=True), (1, 2))
            self.assertNotIn('"ada"\n', path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    _ = unittest.main()
