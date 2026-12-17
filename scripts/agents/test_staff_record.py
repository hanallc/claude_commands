"""Test the local staff enrollment guard."""

import unittest

from scripts.agents import staff_record


class StaffRecordTests(unittest.TestCase):
    def test_retired_test_unit_names_do_not_affect_enrollment(self) -> None:
        fields: dict[str, object] = {"schema": 2, "rows": [], "retired_test_unit_names": ["sample"]}
        self.assertIs(staff_record.guard_member(fields, "sample"), staff_record.GuardMembership.UNENROLLED)
