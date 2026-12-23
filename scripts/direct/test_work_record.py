"""Tests for the record in each work folder."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.direct import work_record
from scripts.direct.work_record import NoWorkRecord, UnreadableWorkRecord, WorkKind, WorkRecord


class WorkRecordTests(unittest.TestCase):
    def test_the_item_comes_from_the_phase_id_then_from_one_list_line(self) -> None:
        for phase_id, work_order, item in (
                ("l2899", "", "L2899"),
                ("L2217fail", "List 5", "L2217"),
                ("7", "Goal\nList 2899\n\n- List 2899: the same item", "L2899"),
                ("7", "List 2899\nList 2900", ""),
                ("7", "See List 2899 for the cause.", ""),
                ("ad hoc", "", ""),
                ("lint", "", "")):
            with self.subTest(phase_id=phase_id, work_order=work_order):
                self.assertEqual(work_record.inferred_item(phase_id, work_order), item)
        self.assertEqual(work_record.item_name("l12"), "L12")
        for text in ("12", "L12a", ""):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _ = work_record.item_name(text)

    def test_a_record_reads_back_and_keeps_its_first_end(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name) / "48"
            self.assertEqual(work_record.read(directory), NoWorkRecord())
            work_record.write_end(directory, "2026-12-20T10:00:00+00:00")
            self.assertFalse(directory.exists())
            record = WorkRecord(WorkKind.PHASE, "rich-text 48", "L2899", "2026-12-20T09:00:00+00:00")
            work_record.write(directory, record)
            self.assertEqual(work_record.read(directory), record)
            for end in ("2026-12-20T10:00:00+00:00", "2026-12-20T11:00:00+00:00"):
                work_record.write_end(directory, end)
            saved = work_record.read(directory)
            assert isinstance(saved, WorkRecord)
            self.assertEqual(saved.end, "2026-12-20T10:00:00+00:00")

    def test_a_damaged_record_is_not_an_absent_record(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            for text in ("", "[]", '{"kind": "other", "id": "1", "item": "", "start": "x", "end": ""}',
                         '{"kind": "task", "id": "1", "item": "", "start": "x"}',
                         '{"kind": "task", "id": "", "item": "", "start": "x", "end": ""}'):
                with self.subTest(text=text):
                    _ = (directory / work_record.FILE).write_text(text, encoding="utf-8")
                    self.assertIsInstance(work_record.read(directory), UnreadableWorkRecord)
                    with self.assertRaises(ValueError):
                        work_record.write_end(directory, "2026-12-20T10:00:00+00:00")
                    self.assertEqual((directory / work_record.FILE).read_text(encoding="utf-8"), text)


if __name__ == "__main__":
    _ = unittest.main()
