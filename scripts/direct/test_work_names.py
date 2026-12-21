"""Test the folder name of each kind of work."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import override

from scripts.direct import work_names, work_record
from scripts.direct.work_names import Work
from scripts.direct.work_record import WorkKind


class WorkNameTest(unittest.TestCase):
    unit: Path = Path()

    @override
    def setUp(self) -> None:
        self.unit = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_each_kind_of_work_has_its_own_name(self) -> None:
        for work, name in (
            (Work("48", WorkKind.ITEM, "L2899"), "L2899"),
            (Work("8", WorkKind.PHASE, plan="rich-text"), "rich-text-phase-8"),
            (Work("8", WorkKind.PHASE, "L2899", plan="rich-text"), "L2899"),
            (Work("3", WorkKind.STYLE, title="2066"), "style-2066"),
            (Work("415", WorkKind.MERGE), "merge-415"),
            (Work("merge-415", WorkKind.MERGE), "merge-415"),
            (Work("ad hoc", WorkKind.TASK), "task-adhoc"),
        ):
            with self.subTest(work=work):
                self.assertEqual(work_names.free_name(self.unit, {}, work), name)

    def test_a_plan_with_a_generic_file_name_uses_its_folder_name(self) -> None:
        self.assertEqual(work_names.plan_name(Path("docs/plans/rich-text.md")), "rich-text")
        self.assertEqual(work_names.plan_name(Path("docs/plans/rich-text/README.md")), "rich-text")

    def test_second_work_of_an_item_gets_a_folder_in_the_item_folder(self) -> None:
        names = {"l3061": "L3061"}
        for phase, name in (("l3061-reviewer", "L3061/reviewer"), ("l3061", "L3061"), ("52", "L3061/52")):
            with self.subTest(phase=phase):
                self.assertEqual(work_names.free_name(self.unit, names, Work(phase, WorkKind.ITEM, "L3061")), name)

    def test_a_folder_of_other_work_is_never_used_again(self) -> None:
        work_record.write(self.unit / "task-check", work_record.WorkRecord(WorkKind.TASK, "other", "", "2026-12-20T10:00:00+00:00"))
        self.assertEqual(work_names.free_name(self.unit, {}, Work("check", WorkKind.TASK)), "task-check/check")

    def test_a_number_that_a_new_plan_uses_again_is_other_work(self) -> None:
        work_record.write(self.unit / "first-phase-8", work_record.WorkRecord(WorkKind.PHASE, "8", "", "2026-12-20T10:00:00+00:00"))
        self.assertTrue(work_names.belongs_to_other_work(self.unit, "first-phase-8", Work("8", WorkKind.PHASE, plan="second")))
        self.assertFalse(work_names.belongs_to_other_work(self.unit, "first-phase-8", Work("8", WorkKind.PHASE, plan="first")))
        # A plan phase that becomes an item keeps its folder.
        self.assertFalse(work_names.belongs_to_other_work(self.unit, "first-phase-8", Work("8", WorkKind.PHASE, "L2899")))


if __name__ == "__main__":
    _ = unittest.main()
