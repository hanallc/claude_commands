"""Test the stored names of unit work."""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import cast, final, override
from unittest import mock

from scripts.berth import work_name


def berth_name_literals(source: str) -> list[int]:
    # These formats use a dot between the date and time in a work name.
    iso = r"\.iso" + r"""format\((?:sep\s*=\s*)?['"]\.['"]|\.iso""" + r"""format\(.*\.replace\(\s*['"]T['"]\s*,\s*['"]\.['"]"""
    pattern = re.compile(r"[.]phase" + r"-|%Y-%m-%d[.]|[.]%H:%M:%S|" + iso)
    return [number for number, line in enumerate(source.splitlines(), 1) if pattern.search(line)]


@final
class WorkNameTests(unittest.TestCase):
    directory: Path = Path()

    @override
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.directory)})))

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
        legacy = work_name.legacy_work_name("session", "7")
        _ = (self.directory / work_name.WORK_NAME_FILE).write_text(legacy + "\n")
        self.assertEqual(work_name.read_work_name(self.directory), legacy)

    def test_a_legacy_group_gets_a_free_name_for_the_work_id(self) -> None:
        start = datetime.fromisoformat("2026-12-05T12:13:07+00:00")
        previous = work_name.legacy_work_name("former-session", "work-2")
        name = work_name.make_work_name("organon", start, {previous}, legacy_session="former-session", work_id="work-2")
        self.assertEqual(name, work_name.legacy_work_name("former-session", "work-2-2"))
        self.assertEqual(work_name.legacy_session_id(name), "former-session")

    def test_only_work_name_builds_berth_names(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        commands = scripts.parent / "commands"
        builder = scripts / "berth" / "work_name.py"
        config_fixture = scripts / "mac_test" / "test_linux_runner.py"
        config_key = re.compile(r"(?:target_budget_gib|devshell|linux_only)\.phase" + r"-copy=")
        matches: list[str] = []
        for directory in (scripts, commands):
            for path in directory.rglob("*"):
                if path.suffix not in (".py", ".sh", ".md") or path == builder:
                    continue
                source = path.read_text(encoding="utf-8")
                if path == config_fixture:
                    source = config_key.sub("", source)
                matches.extend(f"{path.relative_to(scripts.parent)}:{number}" for number in berth_name_literals(source))
        self.assertEqual(matches, [])

    def test_suffix_literals_in_variables_are_detected(self) -> None:
        legacy = ".phase" + "-"
        timestamp = "%Y-%m-%d" + "." + "%H:%M:%S"
        iso = "iso" + "format"
        examples = (
            f"form = '{{}}{{:{timestamp}}}'\nname = form.format(unit, start)",
            f"suffix='{legacy}'\nname=\"$native$suffix$phase\"",
            f"name = unit + '.' + start.{iso}(sep='.', timespec='seconds')",
            f"name = unit + '.' + start.{iso}().replace('T', '.')",
        )
        for source in examples:
            with self.subTest(source=source):
                self.assertEqual(berth_name_literals(source), [1])

    def test_a_long_saved_name_keeps_its_full_value(self) -> None:
        name = "a" * 256 + ".2026-12-05.12:13:07"
        _ = (self.directory / work_name.WORK_NAME_FILE).write_text(name + "\n")
        self.assertEqual(work_name.read_work_name(self.directory), name)
