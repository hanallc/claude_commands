"""Test the alert registry against the committed config files and the repository programs."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.alerts import registry
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture

REPOSITORY = Path(__file__).resolve().parents[2]


def setting_files() -> set[str]:
    return {part.file for alert in registry.alerts() for part in (*alert.threshold, *alert.repeats, alert.goes_to)
            if isinstance(part, (registry.Setting, registry.ConfigText))}


class RegistryTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="alerts-registry-test-")))
        config = root / "config"
        config.mkdir()
        for name in setting_files():
            _ = copy_config_file_fixture(REPOSITORY / "config" / f"{name}.conf", config / f"{name}.conf")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)})))

    def test_each_threshold_and_repeat_reads_its_config_key(self) -> None:
        configs = registry.Configs()
        for alert in registry.alerts():
            for part in (*alert.threshold, *alert.repeats):
                if isinstance(part, registry.Setting):
                    with self.subTest(alert=alert.number, key=f"{part.file}.conf {part.key}"):
                        self.assertNotEqual(registry.setting_text(part, configs), "—")

    def test_an_unreadable_key_or_file_shows_a_dash(self) -> None:
        configs = registry.Configs()
        self.assertEqual(registry.setting_text(registry.Setting("holds", "absent_key", registry.Unit.COUNT), configs), "—")
        self.assertEqual(registry.setting_text(registry.Setting("absent_file", "key", registry.Unit.COUNT), configs), "—")

    def test_a_value_shows_in_its_largest_whole_unit(self) -> None:
        cases = ((registry.Unit.SECONDS, 90, "90 s"), (registry.Unit.SECONDS, 600, "10 min"),
                 (registry.Unit.SECONDS, 86400, "24 h"), (registry.Unit.MINUTES, 60, "60 min"),
                 (registry.Unit.MINUTES, 1440, "24 h"), (registry.Unit.RATIO, 0.25, "25 %"),
                 (registry.Unit.USD, 20, "$20"), (registry.Unit.GIB, 150, "150 GiB"))
        for unit, value, shown in cases:
            with self.subTest(unit=unit, value=value):
                self.assertEqual(registry.shown_value(unit, value), shown)

    def test_aws_launch_problem_shows_the_configured_receiver(self) -> None:
        aws = next(section for section in registry.SECTIONS if section.title == "AWS")
        machine_watch, launch_problem = aws.alerts[-2:]
        self.assertEqual((machine_watch.number, launch_problem.number), (66, 70))
        source = REPOSITORY / "config/launch_watch.conf"
        fixture = Path(os.environ["CONF_DIR"]) / source.name
        _ = write_config_fixture(fixture, source.read_text(encoding="utf-8"))
        configs = registry.Configs()
        self.assertEqual(launch_problem.name, "AWS launch problem")
        self.assertEqual(registry.row_text(launch_problem.starts, configs),
                         "AWS refuses a test run for a cause other than no capacity")
        self.assertEqual(registry.parts_text(launch_problem.threshold, configs), "—")
        self.assertEqual(registry.row_text(launch_problem.goes_to, configs), "bob")
        self.assertEqual(registry.parts_text(launch_problem.repeats, configs), "Once per open cause")
        self.assertEqual(launch_problem.clears, "bob clears the line")
        self.assertEqual(launch_problem.program, "scripts/aws_target/launch_watch.py")
        self.assertIsInstance(launch_problem.sender, registry.Built)
        self.assertIs(launch_problem.switch, registry.Switch.ON)
        _ = write_config_fixture(fixture, "receiver=fixture-receiver\n")
        self.assertEqual(registry.row_text(launch_problem.goes_to, registry.Configs()), "fixture-receiver")

    def test_rows_are_numbered_once_and_name_programs_that_exist(self) -> None:
        # A number stays with its alert: the Alerts switch setting stores numbers, so a removed row leaves a gap.
        numbers = [alert.number for alert in registry.alerts()]
        self.assertEqual(len(numbers), len(set(numbers)))
        for alert in registry.alerts():
            with self.subTest(alert=alert.number):
                if isinstance(alert.sender, registry.Missing):
                    self.assertIs(alert.switch, registry.Switch.LOCKED)
                    continue
                self.assertEqual(alert.switch is registry.Switch.LOCKED, bool(alert.locked))
                for program in alert.program.split(", "):
                    if not program.startswith("/etc/"):
                        self.assertTrue((REPOSITORY / program).is_file(), program)


if __name__ == "__main__":
    _ = unittest.main()
