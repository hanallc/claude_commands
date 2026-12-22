"""Check retirement evidence against private staff and journal files."""
from dataclasses import replace

from scripts.message.review_hold import retirement_journal_folder
from scripts.production import retired_units, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member


class RetiredUnitTests(StaffTestCase):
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
        journal = retirement_journal_folder() / f"{owner.id}.json"
        self.write_json(journal, {"completed_row": alias.to_json()})
        self.assertEqual(retired_units.free_names(), retired_units.CleanupNames(frozenset(("garden", "spare")), ()))
        self.write_json(journal, {})
        blocked = retired_units.free_names()
        self.assertFalse(blocked.names)
        self.assertIn(str(journal), " ".join(blocked.problems))
        journal.unlink()
        _ = self.write_document({"schema": 2, "rows": [parent.to_json()], "retirement_cleanup": {owner.id: "a" * 32}})
        blocked = retired_units.free_names()
        self.assertFalse(blocked.names)
        self.assertIn(owner.id, " ".join(blocked.problems))
        _ = self.staff_file.write_text("{")
        blocked = retired_units.free_names()
        self.assertFalse(blocked.names)
        self.assertIn("staff", " ".join(blocked.problems))

    def test_invalid_record_does_not_hide_other_retirements(self) -> None:
        parent, unit, worker = self.tree()
        self.forget_rows(worker.id, unit.id)
        for member in (worker, parent, replace(unit, kind="test_unit"), unit):
            retired_units.record_retirement(member)
        bad = retired_units.record_folder() / f"{worker.id}.json"
        self.write_json(bad, {"name": "broken"})
        result = retired_units.free_names()
        self.assertEqual(result.names, {unit.name})
        self.assertIn(str(bad), " ".join(result.problems))
        retired_units.delete_record(unit.id)
        self.assertEqual(retired_units.free_names(), retired_units.CleanupNames(frozenset(), result.problems))
