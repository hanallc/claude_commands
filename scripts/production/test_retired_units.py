"""Check retirement evidence against private staff and journal files."""
import os
from dataclasses import replace
from typing import override
from unittest.mock import patch

from scripts.message.review_hold import retirement_journal_folder
from scripts.production import retired_units, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member


class RetiredUnitTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, SHUTDOWN_STATE_DIR=str(self.root / "shutdown")))

    def test_staff_and_open_retirements_protect_names(self) -> None:
        parent = fixture_member("showrunner", name="studio")
        owner = fixture_member("unit", name="garden", parent=parent.id)
        retired = fixture_member("unit", name="orchard", parent=parent.id)
        self.forget_rows(retired.id)
        retired_units.record_retirement(replace(retired, former_names=("Garden", "MAIN", "Spare")))
        alias = replace(owner, name="new", former_names=("ORCHARD",))
        for row, free in ((owner, "orchard"), (alias, "garden")):
            for state in ("active", "paused", "exited"):
                with self.subTest(name=row.name, state=state):
                    _ = self.staff_file.write_text(staff.StaffSnapshot((parent, row)).encode())
                    if state == "paused":
                        _ = staff.pause(row.id, "private test")
                    elif state == "exited":
                        _ = staff.exit(row.id, "private test")
                    self.assertEqual(retired_units.free_names(),
                                     retired_units.CleanupNames(frozenset((free, "spare")), ()))
        self.forget_rows(owner.id)
        with staff.retain_local_staff_read():
            self.assertIn("garden", retired_units.free_names().names)
            _ = self.staff_file.write_text(staff.StaffSnapshot((parent, owner)).encode())
            self.assertEqual(retired_units.free_names().names, {"orchard", "spare"})
        self.forget_rows(owner.id)
        journal = retirement_journal_folder() / f"{owner.id}.json"
        self.write_json(journal, {"completed_row": alias.to_json()})
        self.assertEqual(retired_units.free_names(), retired_units.CleanupNames(frozenset(("garden", "spare")), ()))
        self.write_json(journal, {})
        blocked = retired_units.free_names()
        self.assertFalse(blocked.names)
        self.assertIn(str(journal), " ".join(blocked.problems))
        _ = self.write_document({"schema": 2, "rows": [parent.to_json()], "retirement_cleanup": {owner.id: "a" * 32}})
        for name in ("", " ", None):
            with self.subTest(invalid_name=name):
                self.write_json(journal, {"completed_row": {**owner.to_json(), "name": name}})
                blocked = retired_units.free_names()
                self.assertFalse(blocked.names)
                self.assertIn(str(journal), " ".join(blocked.problems))
        journal.unlink()
        blocked = retired_units.free_names()
        self.assertFalse(blocked.names)
        self.assertIn(owner.id, " ".join(blocked.problems))
        _ = self.staff_file.write_text("{")
        blocked = retired_units.free_names()
        self.assertFalse(blocked.names)
        self.assertIn("staff", " ".join(blocked.problems))

    def test_legacy_retirement_preserves_names_across_retries(self) -> None:
        parent = fixture_member("showrunner", name="studio")
        unit = fixture_member("unit", name="garden", parent=parent.id)
        retired = replace(unit, worktree=staff.RemovedWorktree("natedev", self.root / "old"),
                          former_names=("orchard", "grove"))
        retired_units.record_legacy_retirement(retired)
        self.assertEqual(retired_units.read_records(), retired_units.RetirementHistory((), ()))

        self.forget_rows(unit.id)
        retired_units.record_legacy_retirement(retired)
        first, = retired_units.read_records().records
        self.assertEqual((first.name, first.former_names), (retired.name, retired.former_names))
        self.assertEqual((retired_units.parent_of("Orchard"), retired_units.parent_of("other")), (parent.id, ""))
        self.assertEqual((retired_units.parent_of_id(unit.id), retired_units.parent_of_id(parent.id)), (parent.id, ""))
        renamed = replace(retired, name="grove", former_names=("garden", "field"))
        retired_units.record_legacy_retirement(renamed)
        updated, = retired_units.read_records().records
        self.assertEqual((updated.name, updated.former_names), ("grove", ("garden", "orchard", "field")))
        self.assertGreater(updated.retired_ns, first.retired_ns)
        retired_units.record_legacy_retirement(retired)
        self.assertEqual(retired_units.read_records().records, (updated,))

    def test_invalid_record_does_not_hide_other_retirements(self) -> None:
        parent, unit, worker = self.tree()
        test_unit = replace(unit, kind="test_unit", id=staff.StaffId("s00000000001"))
        self.forget_rows(worker.id, unit.id, parent.id)
        for member in (worker, parent, test_unit):
            with self.subTest(excluded=member.kind):
                retired_units.record_retirement(member)
                self.assertEqual(retired_units.read_records(), retired_units.RetirementHistory((), ()))
        retired_units.record_retirement(unit)
        bad = retired_units.record_folder() / f"{worker.id}.json"
        self.write_json(bad, {"name": "broken"})
        result = retired_units.free_names()
        self.assertEqual(result.names, {unit.name})
        self.assertIn(str(bad), " ".join(result.problems))
        retired_units.delete_record(unit.id)
        self.assertEqual(retired_units.free_names(), retired_units.CleanupNames(frozenset(), result.problems))
