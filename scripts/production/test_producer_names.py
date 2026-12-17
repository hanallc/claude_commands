"""Test the producer, showrunner and unit name search over code and config (Lists 3016 and 3019)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

from scripts.production import producer_names, staff

# The current and former producer names on Dec 17, 2026. This test makes its own data and reads no staff file. A
# producer rename or a new producer adds the new name here in its own commit.
NAMES = ("bob", "brain", "dwight", "i1716-pilot-producer", "morty", "simone")


class ProducerNameTests(unittest.TestCase):
    def test_no_code_names_a_producer(self) -> None:
        paths = producer_names.code_paths(producer_names.ROOT, producer_names.tracked_files(producer_names.ROOT))
        self.assertGreater(len(paths), 100)
        self.assertEqual([str(hit) for hit in producer_names.name_hits(producer_names.ROOT, paths, NAMES)], [])

    def test_a_name_is_a_whole_word_outside_the_command_name(self) -> None:
        pattern = producer_names.name_pattern(("brain", "morty"))
        self.assertTrue(pattern.search("one List bug for Brain."))
        self.assertTrue(pattern.search("send.py --to morty"))
        self.assertIsNone(pattern.search("brainstorm"))
        self.assertIsNone(pattern.search("morty-answering"))
        self.assertIsNone(pattern.search("run /producer:morty"))
        self.assertIsNone(pattern.search("commands/producer/morty.md"))

    def test_tests_and_docs_are_not_code(self) -> None:
        for path in ("scripts/production/test_staff.py", "mods/postmaster/tests/replies.test.ts",
                     "scripts/review_links/list_page_test_support.py", "scripts/production/fixtures/old/a.py",
                     "scripts/lib/conf_fixture.py", "docs/as-built/staff.md", "config/console.conf"):
            self.assertFalse(producer_names.is_code_path(PurePosixPath(path)), path)
        self.assertTrue(producer_names.is_code_path(PurePosixPath("scripts/production/the_list.py")))
        self.assertTrue(producer_names.is_config_path(PurePosixPath("config/console.conf")))

    def test_session_names_leave_out_the_names_with_other_meanings(self) -> None:
        parent = staff.ReportsTo(staff.StaffId("00000000-0000-4000-8000-0000000000f0"))
        rows = (staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f1"), "showrunner", "sdlc", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f2")),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f3"), "unit", "natemerge", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f4"),
                               former_names=("linus", "report")),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f5"), "producer", "morty", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f6")),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f7"), "unit", "fixture-host", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f8")))
        with mock.patch.object(producer_names, "machine_names", return_value=frozenset({"fixture-host"})):
            self.assertEqual(producer_names.session_names(staff.StaffSnapshot(rows)), frozenset({"natemerge", "linus"}))

    def test_a_doc_that_a_command_names_is_code(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            files = {"commands/unit/direct.md": "Read `~/.claude/docs/direct/phase_end.md`.\n",
                     "docs/direct/phase_end.md": "Then read docs/direct/next.md.\n", "docs/direct/next.md": "x\n",
                     "docs/as-built/staff.md": "x\n"}
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                _ = (root / name).write_text(text, encoding="utf-8")
            paths = [PurePosixPath(name) for name in files]
            self.assertEqual([str(path) for path in producer_names.code_paths(root, paths)],
                             ["commands/unit/direct.md", "docs/direct/phase_end.md", "docs/direct/next.md"])

    def test_hits_name_the_file_and_line(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _ = (root / "a.py").write_text("x = 1\n# ask dwight\n", encoding="utf-8")
            _ = (root / "b.bin").write_bytes(b"\xff\xfe dwight")
            hits = producer_names.name_hits(root, (PurePosixPath("a.py"), PurePosixPath("b.bin")), ("dwight",))
        self.assertEqual([str(hit) for hit in hits], ["a.py:2: # ask dwight"])


if __name__ == "__main__":
    _ = unittest.main()
