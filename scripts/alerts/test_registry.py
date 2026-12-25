"""Test the alert registry against the committed config files and the repository programs."""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.alerts import registry
from scripts.aws_target.aws_target import CPU_GATE_IMAGE_ALERT
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
from scripts.production.staff import Duty

REPOSITORY = Path(__file__).resolve().parents[2]


def setting_files() -> set[str]:
    return {part.file for alert in registry.alerts() for part in (*alert.threshold, *alert.repeats)
            if isinstance(part, registry.Setting)}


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

    def test_cpu_gate_image_alert_shows_live_intervals_and_has_a_switch(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "aws_target.conf",
            "cpu_gate_image_check_interval_s=420\ncpu_gate_image_alert_repeat_s=1200\n")
        aws = next(section for section in registry.SECTIONS if section.title == "AWS")
        alert = next(alert for alert in aws.alerts if alert.number == CPU_GATE_IMAGE_ALERT)
        configs = registry.Configs()
        self.assertEqual(alert.name, "CPU gate images unavailable")
        self.assertEqual(alert.starts, "A gate region has no current CPU gate image, or an AWS read fails")
        self.assertEqual(alert.goes_to, registry.CodeDuty(Duty.AWS_GATE_FAULTS))
        self.assertEqual(alert.clears, "All gate regions have current images")
        self.assertIs(alert.switch, registry.Switch.ON)
        self.assertEqual(registry.parts_source(alert.threshold), "aws_target.conf cpu_gate_image_check_interval_s")
        self.assertEqual(registry.parts_source(alert.repeats), "aws_target.conf cpu_gate_image_alert_repeat_s")
        self.assertEqual(registry.parts_text(alert.threshold, configs), "Check every 7 min")
        self.assertEqual(registry.parts_text(alert.repeats, configs), "Every 20 min")

    def test_an_unreadable_key_or_file_shows_a_dash(self) -> None:
        configs = registry.Configs()
        self.assertEqual(registry.setting_text(registry.Setting("lint", "absent_key", registry.Unit.COUNT), configs), "—")
        self.assertEqual(registry.setting_text(registry.Setting("absent_file", "key", registry.Unit.COUNT), configs), "—")

    def test_cost_read_rows_show_their_threshold_and_repeat(self) -> None:
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "aws_target.conf",
                                 "cost_explorer_interval_seconds=60\naccount_refresh_interval_seconds=45\n")
        configs = registry.Configs()
        cases = ((74, "1 min + 90 s", "aws_target.conf cost_explorer_interval_seconds + 2 × aws_target.conf account_refresh_interval_seconds"),
                 (73, "—", ""))
        for number, threshold, source in cases:
            with self.subTest(alert=number):
                alert = next(alert for alert in registry.alerts() if alert.number == number)
                self.assertEqual(registry.parts_text(alert.threshold, configs), threshold)
                self.assertEqual(registry.parts_source(alert.threshold), source)
                self.assertEqual(registry.parts_text(alert.repeats, configs), "Per streak")
                self.assertEqual(alert.goes_to, registry.DutyRoute("aws_target", "notification_recipient"))

    def test_a_value_shows_in_its_largest_whole_unit(self) -> None:
        cases = ((registry.Unit.SECONDS, 90, "90 s"), (registry.Unit.SECONDS, 600, "10 min"),
                 (registry.Unit.SECONDS, 86400, "24 h"), (registry.Unit.MINUTES, 60, "60 min"),
                 (registry.Unit.MINUTES, 1440, "24 h"), (registry.Unit.RATIO, 0.25, "25 %"),
                 (registry.Unit.USD, 20, "$20"), (registry.Unit.GIB, 150, "150 GiB"))
        for unit, value, shown in cases:
            with self.subTest(unit=unit, value=value):
                self.assertEqual(registry.shown_value(unit, value), shown)

    def test_aws_launch_problem_uses_the_configured_duty_route(self) -> None:
        aws = next(section for section in registry.SECTIONS if section.title == "AWS")
        launch_problem = next(alert for alert in aws.alerts if alert.number == 70)
        configs = registry.Configs()
        self.assertEqual(launch_problem.name, "AWS launch problem")
        self.assertEqual(registry.row_text(launch_problem.starts, configs),
                         "AWS refuses a test run for a cause other than no capacity")
        self.assertEqual(registry.parts_text(launch_problem.threshold, configs), "—")
        self.assertEqual(launch_problem.goes_to, registry.DutyRoute("aws_target", "notification_recipient"))
        self.assertEqual(registry.parts_text(launch_problem.repeats, configs), "Once per open cause")
        self.assertEqual(launch_problem.clears, "The receiver clears the line")
        self.assertEqual(launch_problem.program, "scripts/aws_target/launch_watch.py")
        self.assertIs(launch_problem.switch, registry.Switch.ON)

    def test_aws_failure_alerts_route_to_the_aws_notices_duty(self) -> None:
        aws = next(section for section in registry.SECTIONS if section.title == "AWS")
        for number, name in ((69, 'AWS page read failed'), (70, 'AWS launch problem'),
                             (73, 'Cost read failed'), (77, 'AWS service restarted')):
            with self.subTest(number=number):
                alert = next(alert for alert in aws.alerts if alert.number == number)
                self.assertEqual(alert.name, name)
                self.assertEqual(alert.goes_to, registry.DutyRoute('aws_target', 'notification_recipient'))

    def test_the_memory_stop_repeats_each_stop(self) -> None:
        # memory_stop.py keys each message by its journal entry, so every stop sends one.
        memory_stop, = (alert for alert in registry.alerts() if alert.number == 60)
        self.assertEqual(memory_stop.repeats, (registry.Fixed("Each stop"),))

    def test_accounts_fault_uses_the_hold_and_repeat_settings(self) -> None:
        accounts = next(section for section in registry.SECTIONS if section.title == "Accounts and keys")
        alert, = (alert for alert in accounts.alerts if alert.number == 75)
        config = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config / "accounts.conf",
                                 "fault_bug.after_minutes=12\nfault_bug.repeat_minutes=45\nfault_bug.clean_reads_to_close=4\n")
        configs = registry.Configs()
        self.assertEqual(alert.name, "Accounts fault")
        self.assertEqual(alert.goes_to, registry.CodeDuty(Duty.ACCOUNT_FAULTS))
        self.assertEqual(registry.parts_text(alert.threshold, configs), "12 min")
        self.assertEqual(registry.parts_source(alert.repeats), "accounts.conf fault_bug.repeat_minutes")
        self.assertEqual(registry.parts_text(alert.repeats, configs), "Every 45 min while the fault stays")
        self.assertEqual(registry.row_text(alert.clears, configs), "After 4 account reads with no fault")
        self.assertIs(alert.switch, registry.Switch.ON)

    def test_move_fault_has_no_hold_and_uses_the_repeat_of_moves(self) -> None:
        alert, = (row for row in registry.alerts() if row.number == 82)
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "accounts.conf", "move.alert_repeat_minutes=45\n")
        self.assertEqual((alert.name, alert.goes_to), ("Move fault", registry.CodeDuty(Duty.MOVE_FAULTS)))
        self.assertEqual(registry.parts_source(alert.repeats), "accounts.conf move.alert_repeat_minutes")
        self.assertEqual(registry.parts_text(alert.threshold, registry.Configs()), "—")
        self.assertEqual(registry.parts_text(alert.repeats, registry.Configs()), "Once per cause, at most every 45 min")
        self.assertIs(alert.switch, registry.Switch.ON)

    def test_save_fault_has_no_hold_and_uses_its_own_repeat(self) -> None:
        alert, = (row for row in registry.alerts() if row.number == 79)
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "review_links.conf", "save_fault.repeat_minutes=45\n")
        self.assertEqual(registry.parts_source(alert.repeats), "review_links.conf save_fault.repeat_minutes")
        self.assertEqual((alert.name, alert.goes_to), ("Save failed", registry.CodeDuty(Duty.SAVE_FAULTS)))
        self.assertEqual(alert.clears, "A save succeeds on that page or all failed sources load, disappear or leave Review")
        self.assertEqual(registry.parts_text(alert.threshold, registry.Configs()), "—")
        self.assertEqual(registry.parts_text(alert.repeats, registry.Configs()), "Every 45 min while failures continue")
        self.assertIs(alert.switch, registry.Switch.ON)

    def test_mac_return_has_its_own_alert_number_and_text(self) -> None:
        machines = next(section for section in registry.SECTIONS if section.title == "Machines and power")
        alert, = (alert for alert in machines.alerts if alert.number == 76)
        self.assertEqual(alert.name, "Mac available with build queue turned off")
        self.assertEqual(alert.starts, "The Mac answers again while its switch is off")

    def test_no_row_shows_a_config_key(self) -> None:
        configs = registry.Configs()
        for alert in registry.alerts():
            texts = (alert.name, registry.row_text(alert.starts, configs), registry.parts_text(alert.threshold, configs),
                     registry.parts_text(alert.repeats, configs), registry.row_text(alert.clears, configs))
            for text in texts:
                with self.subTest(alert=alert.number, text=text):
                    self.assertNotRegex(text, r"\w_\w")

    def test_no_row_names_a_duty_only_as_text(self) -> None:
        # A duty in a text gives the page no holder and no control: use DutyRoute or CodeDuty.
        names = re.compile("|".join((r"\bdut(?:y|ies)\b", *(re.escape(duty) for duty in Duty))), re.IGNORECASE)
        for wrong in ("machine-outage-alerts duty", "Phone · disk-floor-alerts", "Duty holder"):
            self.assertRegex(wrong, names)
        for alert in registry.alerts():
            for part in alert.receivers:
                with self.subTest(alert=alert.number, receiver=part):
                    self.assertNotRegex(part if isinstance(part, str) else part.before, names)

    def test_rows_are_numbered_once_and_name_programs_that_exist(self) -> None:
        # A number stays with its alert: the Alerts switch setting stores numbers, so a removed row leaves a gap.
        numbers = [alert.number for alert in registry.alerts()]
        self.assertEqual(len(numbers), len(set(numbers)))
        for alert in registry.alerts():
            with self.subTest(alert=alert.number):
                self.assertEqual(alert.switch is registry.Switch.LOCKED, bool(alert.locked))
                for program in alert.program.split(", "):
                    if not program.startswith("/etc/"):
                        self.assertTrue((REPOSITORY / program).is_file(), program)

    def test_each_alert_constant_has_its_own_number_and_a_row(self) -> None:
        # A module names its alert with a constant such as VAULT_SAVE_ALERT = 78; two modules must not take one number.
        pattern = re.compile(r"^([A-Z_]+_ALERT) = (\d+)$", re.MULTILINE)
        owners: dict[int, list[str]] = {}
        for path in sorted((REPOSITORY / "scripts").rglob("*.py")):
            for match in pattern.finditer(path.read_text(encoding="utf-8")):
                owners.setdefault(int(match[2]), []).append(f"{path.relative_to(REPOSITORY)} {match[1]}")
        rows = {alert.number for alert in registry.alerts()}
        for number, names in sorted(owners.items()):
            with self.subTest(alert=number):
                self.assertEqual(len(names), 1, names)
                self.assertIn(number, rows, names)


if __name__ == "__main__":
    _ = unittest.main()
