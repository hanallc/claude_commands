"""Test the producer, showrunner and unit name search over code and config (Lists 3016 and 3019)."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

from scripts.production import producer_names, staff
from scripts.production.staff_test_support import fixture_member

# The current and former producer names on Dec 17, 2026. This test makes its own data and reads no staff file. A
# producer rename or a new producer adds the new name here in its own commit.
NAMES = ("bob", "brain", "dwight", "i1716-pilot-producer", "morty", "simone")


class ProducerNameTests(unittest.TestCase):
    def test_no_code_names_a_producer(self) -> None:
        paths = producer_names.code_paths(producer_names.ROOT, producer_names.tracked_files(producer_names.ROOT))
        self.assertGreater(len(paths), 100)
        hits = producer_names.name_hits(producer_names.ROOT, paths, producer_names.name_pattern(NAMES))
        self.assertEqual([str(hit) for hit in hits], [])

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

    def test_session_names_come_from_the_showrunner_and_unit_rows(self) -> None:
        parent = staff.ReportsTo(staff.StaffId("00000000-0000-4000-8000-0000000000f0"))
        rows = (staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f1"), "showrunner", "alpha-runner", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f2")),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f3"), "unit", "beta-unit", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f4"),
                               former_names=("gamma-unit",)),
                staff.StaffRow(staff.StaffId("00000000-0000-4000-8000-0000000000f5"), "producer", "delta-producer", parent,
                               current_session=staff.StaffId("00000000-0000-4000-8000-0000000000f6")))
        self.assertEqual(producer_names.session_names(staff.StaffSnapshot(rows)),
                         frozenset({"alpha-runner", "beta-unit", "gamma-unit"}))

    def test_a_session_name_hits_only_in_a_session_form(self) -> None:
        pattern = producer_names.session_pattern(("alpha", "style"))
        for line in ("such as `alpha/C9`", "send.py --to alpha", "--owner hanadocs=alpha", "--production alpha",
                     "messages the alpha showrunner.", "In the alpha session, reply.", "(alpha, Dec 13)"):
            self.assertIsNotNone(pattern.search(line), line)
        for line in ("the alpha build", "alpha = 1", "lanes.natedev.alpha=2", "path/alpha/C9", "the style showrunner",
                     "alpha-beta/C9", "--to alphabet"):
            self.assertIsNone(pattern.search(line), line)

    def test_an_address_value_and_a_whole_config_value_are_session_forms(self) -> None:
        code, config = producer_names.session_pattern(("alpha",)), producer_names.session_pattern(("alpha",), config=True)
        for line in ('--value "holder=alpha"', "unit=alpha", "showrunner=alpha,"):
            self.assertIsNotNone(code.search(line), line)
        for line in ("owner=alpha.name", "unit=alpha(row)", "subunit=alpha", "key=alpha"):
            self.assertIsNone(code.search(line), line)
        for line in ("key=alpha", "owner.style = alpha "):
            self.assertIsNotNone(config.search(line), line)
        self.assertIsNone(config.search("key=alpha beta"))

    def test_the_sessions_scan_reads_a_private_staff_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            files = {"scripts/a.py": "# messages the fixture-runner showrunner\nx = 'fixture-runner'\n",
                     "config/b.conf": "owner=--to fixture-unit\n", "docs/as-built/c.md": "the fixture-unit unit\n"}
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                _ = (root / name).write_text(text, encoding="utf-8")
            _ = subprocess.run(["git", "-C", folder, "init", "-q"], check=True)
            _ = subprocess.run(["git", "-C", folder, "add", "."], check=True)
            with mock.patch.dict(os.environ, {"STAFF_FILE": str(root / "staff.json")}):
                runner = fixture_member("showrunner", name="fixture-runner")
                _ = fixture_member("unit", name="fixture-unit", parent=runner.id)
                output = io.StringIO()
                with mock.patch.object(producer_names, "ROOT", root), contextlib.redirect_stdout(output):
                    status = producer_names.main(["--sessions"])
        self.assertEqual(status, 1)
        self.assertEqual(output.getvalue().splitlines(), [
            "code: 1 lines name a showrunner or unit",
            "  scripts/a.py:1: # messages the fixture-runner showrunner",
            "config: 1 lines name a showrunner or unit",
            "  config/b.conf:1: owner=--to fixture-unit"])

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
            hits = producer_names.name_hits(root, (PurePosixPath("a.py"), PurePosixPath("b.bin")),
                                            producer_names.name_pattern(("dwight",)))
        self.assertEqual([str(hit) for hit in hits], ["a.py:2: # ask dwight"])


if __name__ == "__main__":
    _ = unittest.main()
