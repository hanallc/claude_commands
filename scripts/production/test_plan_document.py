"""Check Plan document links in a temporary List."""

import unittest
from contextlib import chdir
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import cast

from scripts.production import list_records, list_settings, new_records, plan_document, the_list
from scripts.production.list_records import DesignReady, FieldChange, ItemType
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production.test_plan_approval import KEEPER, private_plan


class PlanDocumentTests(unittest.TestCase):
    def test_save_with_a_design_run(self) -> None:
        for run in ("current", "other"):
            with self.subTest(run=run), private_plan():
                plan = the_list.add(KEEPER, "Prepare the release", owner=RUNNER.id, source="nate",
                                    changes={"item_type": ItemType.PLAN})
                keys = KEEPER, plan.id
                _ = the_list.take_design(*keys, RUNNER.id, "current")
                before = the_list.mark_read(*keys, source="nate") if run == "current" else list_records.load(*keys)
                self.assertEqual(isinstance(before.unread_since, datetime), run == "other")
                store = list_records.item_store(KEEPER)
                path = Path.home() / "plans/release.md"
                with chdir(Path.home()):
                    result = plan_document.save_document(*keys, Path("plans/release.md"), run)
                saved = list_records.load(*keys)
                self.assertEqual(result, saved)
                self.assertEqual(plan_document.document(saved), path)
                header = new_records.decode(store.read(plan.id).fields["record_details"])
                self.assertEqual(cast(dict[str, object], header["plan"])["document"], "~/plans/release.md")
                self.assertEqual(saved.unread_since, before.unread_since)
                self.assertEqual(saved.log[:-1], before.log)
                self.assertEqual(saved.log[-1].source, "design-ready")
                if run == "current":
                    self.assertEqual(saved.design, DesignReady())
                    self.assertEqual(saved.log[-1].what, FieldChange("Updated", {"design": DesignReady()}))
                else:
                    self.assertEqual(saved.design, before.design)
                    self.assertEqual(saved.log[-1].what, FieldChange("Updated", {"working_count": before.working_count}))
                record = store.path(plan.id)
                content = record.read_bytes()
                _ = plan_document.save_document(*keys, path, run)
                self.assertEqual(record.read_bytes(), content)

    def test_replace_only_the_document(self) -> None:
        with private_plan() as plan:
            store = list_records.item_store(KEEPER)
            list_settings.write_model(store.folder(), list_settings.Model.OLD)
            details: new_records.RecordDetails = {"runner/C7": {"title": "Report"}, "plan": {"revision": 3}}
            with store.locked():
                the_list.save_item(store, replace(plan, record_details=details))
            keys = KEEPER, plan.id
            original = list_records.load(*keys)
            first = Path.home() / "draft.md"
            _ = plan_document.save_document(*keys, first, "current")
            draft = list_records.load(*keys)
            self.assertEqual(original.record_details, details)
            self.assertEqual(draft.record_details, {"runner/C7": {"title": "Report"},
                                                    "plan": {"revision": 3, "document": "~/draft.md"}})
            outside = Path.home().parent / "release.md"
            _ = plan_document.save_document(*keys, outside, "current")
            saved = list_records.load(*keys)
            self.assertEqual(saved.record_details, {"runner/C7": {"title": "Report"},
                                                    "plan": {"revision": 3, "document": str(outside)}})
            self.assertEqual(plan_document.document(saved), outside)
            self.assertEqual(plan_document.document(draft), first)
            self.assertEqual(saved.design, original.design)

    def test_a_path_through_a_link_folder_names_the_same_file(self) -> None:
        with private_plan() as plan:
            home = Path.home()
            (home / "real/deep").mkdir(parents=True)
            (home / "link").symlink_to(home / "real/deep")
            document = home / "real/release.md"
            _ = document.write_text("Plan", encoding="utf-8")
            saved = plan_document.save_document(KEEPER, plan.id, home / "link/../release.md", "current")
            read = plan_document.document(saved)
            assert isinstance(read, Path)
            self.assertTrue(read.samefile(document))

    def test_no_document(self) -> None:
        with private_plan() as plan:
            cases: tuple[new_records.RecordDetails, ...] = ({}, {"plan": {}}, {"plan": {"document": 3}})
            for details in cases:
                with self.subTest(details=details):
                    item = replace(plan, record_details=details)
                    self.assertIs(plan_document.document(item), plan_document.NoDocument.ABSENT)
