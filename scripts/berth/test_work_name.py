"""Test the stored names of unit work."""
from __future__ import annotations

import ast
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import final, override

from scripts.berth import work_name


@final
class WorkNameTests(unittest.TestCase):
    directory: Path = Path()

    @override
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_start_time_and_stored_name(self) -> None:
        start = datetime.fromisoformat("2026-12-05T07:13:07.900-05:00")
        for unit, used, expected in (
            ("organon", set[str](), "organon.2026-12-05.12:13:07"),
            ("organon", {"organon.2026-12-05.12:13:07"}, "organon.2026-12-05.12:13:08"),
            ("organon.second team", set[str](), "organon.second team.2026-12-05.12:13:07"),
        ):
            with self.subTest(unit=unit, used=used):
                self.assertEqual(work_name.make_work_name(unit, start, used), expected)
                _ = (self.directory / work_name.WORK_NAME_FILE).write_text(expected + "\n")
                self.assertEqual(work_name.read_work_name(self.directory), expected)
        legacy = "session.phase-7"
        _ = (self.directory / work_name.WORK_NAME_FILE).write_text(legacy + "\n")
        self.assertEqual(work_name.read_work_name(self.directory), legacy)

    def test_only_work_name_builds_berth_names(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        builder = scripts / "berth" / "work_name.py"
        fragments = (".phase-", "%Y-%m-%d.%H:%M:%S")
        matches: list[str] = []
        for path in scripts.rglob("*.py"):
            if path == builder or path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, (ast.JoinedStr, ast.BinOp)):
                    continue
                if any(isinstance(child, ast.Constant) and isinstance(child.value, str)
                       and any(fragment in child.value for fragment in fragments) for child in ast.walk(node)):
                    matches.append(f"{path.relative_to(scripts)}:{node.lineno}")
        self.assertEqual(matches, [])
