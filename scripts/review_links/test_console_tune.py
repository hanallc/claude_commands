"""Check the saves of lane limits and target switches against the live configuration."""

import re
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.build_queue import limits_view
from scripts.build_targets import target_config
from scripts.lib import conf, live_settings, tune, waiting_rows
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links import console_tune


class BuildLimitSaveTests(unittest.TestCase):
    def test_target_switch_saves_without_changing_any_lane_quota(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        config = directory / "build_targets.conf"
        lanes = "lanes.mac-linux.claude_commands=1\nlanes.mac-linux.hana=1\nlanes.natedev.hana=4\n"
        key = "enabled.mac-linux"
        _ = config.write_text(f"targets=mac-linux\n# one of: on, off\n{key}=on\n{lanes}", encoding="utf-8")
        with (mock.patch.dict("os.environ", {**env, "CONF_DIR": str(directory),
                                             "XDG_STATE_HOME": str(directory / "state"), "USER_ZONE": "UTC"}),
              mock.patch.object(live_settings, "start_readers"), mock.patch.object(live_settings, "write_mac_values")):
            with self.assertRaisesRegex(ValueError, "expected on or off"):
                _ = publish_fixture_limit(key, "0", "on")
            for old, new, expected in (("on", "off", target_config.ClosedLane()),
                                       ("off", "on", target_config.CappedLane(1))):
                with self.subTest(value=new):
                    self.assertIsInstance(publish_fixture_limit(key, new, old), console_tune.Saved)
                    # A repeat finds the new value and records no second change.
                    self.assertIsInstance(publish_fixture_limit(key, new, old), console_tune.Saved)
                    registry = conf.read("build_targets")
                    for repository in ("claude_commands", "hana"):
                        self.assertEqual(target_config.enabled_lane_limit(registry, "mac-linux", repository), expected)
                    self.assertEqual(config.read_text(encoding="utf-8"),
                                     f"targets=mac-linux\n# one of: on, off\n{key}={new}\n{lanes}")
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                self.assertEqual([(change.key, change.value) for change in journal.changes], [(key, "off"), (key, "on")])
                for change in journal.changes:
                    self.assertTrue(change.message.endswith(f"\nChanged-By: {tune.ON_THE_CONSOLE}"), change.message)

    def test_a_console_setting_save_names_nate_on_the_console(self) -> None:
        done = subprocess.CompletedProcess[str]([], 0, "", "")
        with mock.patch.object(subprocess, "run", return_value=done) as run:
            self.assertIsInstance(console_tune.publish_setting("accounts", "key", "3", why="Why.", user_words="Go."),
                                  console_tune.Saved)
        command = cast(tuple[str, ...], run.call_args.args[0])
        self.assertEqual(command[-2:], ("--changed-by", tune.ON_THE_CONSOLE))

    def test_target_switch_with_a_host_override_is_refused(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        config = directory / "build_targets.conf"
        key = "enabled.mac-linux"
        _ = config.write_text(f"targets=mac-linux\n# one of: on, off\n{key}=on\n{key}.natedev=on\n"
                              + "lanes.mac-linux.claude_commands=1\n", encoding="utf-8")
        _ = (directory / "machines.conf").write_text("aliases=natedev\n", encoding="utf-8")
        before = config.read_bytes()
        with (mock.patch.dict("os.environ", {**env, "CONF_DIR": str(directory),
                                             "XDG_STATE_HOME": str(directory / "state"), "USER_ZONE": "UTC"}),
              mock.patch.object(console_tune, "stage_changes") as stage):
            self.assertEqual(refused_limit(key, "off", "on"), UNAVAILABLE_LIMIT)
            # The live value reads; only the host override makes the switch read-only.
            self.assertEqual(limits_view.target_switches(conf.read("build_targets"))["mac-linux"],
                             limits_view.TargetSwitch(key, "on", False))
        stage.assert_not_called()
        self.assertEqual(config.read_bytes(), before)

    def test_hana_gpu_base_settings_save_with_gpu_test_children(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        configuration = directory / "build_targets.conf"
        _ = configuration.write_text(
            "lanes.hana-gpu.hana=4\nlanes.hana-gpu.hana.gpu_tests=2\n"
            + "# range: 0.01..10\ncap.hana-gpu.hana=0.25\n"
            + "# range: 0.01..10\ncap.hana-gpu.hana.gpu_tests=0.50\n", encoding="utf-8")
        _ = (directory / "machines.conf").write_text("aliases=natedev\n", encoding="utf-8")
        with mock.patch.dict("os.environ", {**env, "CONF_DIR": str(directory),
                                            "XDG_STATE_HOME": str(directory / "state")}):
            for key, value, child, next_value in (
                ("lanes.hana-gpu.hana", "5", "2", "6"),
                ("cap.hana-gpu.hana", "0.30", "0.50", "0.35"),
            ):
                with self.subTest(key=key):
                    saved = live_settings.stage_save(live_settings.WaitingChange("build_targets", key, value, "Save."))
                    self.assertIsInstance(saved, live_settings.StagedSave)
                    settings = conf.settings(configuration.read_text(encoding="utf-8"))
                    self.assertEqual(settings[key].value, value)
                    self.assertEqual(settings[f"{key}.gpu_tests"].value, child)

                    with configuration.open("a", encoding="utf-8") as file:
                        _ = file.write(f"{key}.natedev={child}\n")
                    before = configuration.read_bytes()
                    with self.assertRaisesRegex(conf.Unusable, rf"has host override {re.escape(key)}\.natedev"):
                        _ = live_settings.stage_save(
                            live_settings.WaitingChange("build_targets", key, next_value, "Save."))
                    self.assertEqual(configuration.read_bytes(), before)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                self.assertEqual([(change.key, change.value) for change in journal.changes],
                                 [("lanes.hana-gpu.hana", "5"), ("cap.hana-gpu.hana", "0.30")])

    def test_saves_hana_and_its_gpu_limits_to_their_own_lanes(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        local_key = "lanes.natedev.hana.gpu_tests"
        aws_key = "lanes.hana-gpu.hana.gpu_tests"
        hana_key = "lanes.natedev.hana"
        configuration = directory / "build_targets.conf"
        _ = configuration.write_text(
            f"{hana_key}=1\n{local_key}=2\n{aws_key}=4\n", encoding="utf-8")
        _ = (directory / "machines.conf").write_text("aliases=remote\n", encoding="utf-8")
        legacy = directory / "build_admission.conf"
        _ = legacy.write_text("# whole: 1..\ngpu_test_slots=7\n", encoding="utf-8")
        with (mock.patch.dict("os.environ", {**env, "CONF_DIR": str(directory),
                                             "XDG_STATE_HOME": str(directory / "state"), "USER_ZONE": "UTC"}),
              mock.patch.object(live_settings, "start_readers"), mock.patch.object(live_settings, "write_mac_values")):
            self.assertIsInstance(publish_fixture_limit(hana_key, "5", "1"), console_tune.Saved)
            registry = conf.read("build_targets")
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana"), target_config.CappedLane(5))
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True),
                             target_config.CappedLane(2))
            self.assertEqual(target_config.lane_limit(registry, "hana-gpu", "hana", gpu_tests=True),
                             target_config.CappedLane(4))
            with self.assertRaisesRegex(ValueError, "nonnegative whole number"):
                _ = publish_fixture_limit(aws_key, "-1", "4")
            self.assertIsInstance(publish_fixture_limit(aws_key, "0", "4"), console_tune.Saved)
            registry = conf.read("build_targets")
            self.assertEqual(target_config.lane_limit(registry, "hana-gpu", "hana", gpu_tests=True),
                             target_config.ClosedLane())
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True),
                             target_config.CappedLane(2))
            self.assertIsInstance(publish_fixture_limit(local_key, "3", "2"), console_tune.Saved)
            registry = conf.read("build_targets")
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana"), target_config.CappedLane(5))
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True),
                             target_config.CappedLane(3))
            self.assertEqual(target_config.lane_limit(registry, "hana-gpu", "hana", gpu_tests=True),
                             target_config.ClosedLane())
            self.assertIn("gpu_test_slots: exact stored key is missing", refused_limit("gpu_test_slots", "8", "7"))
            with configuration.open("a", encoding="utf-8") as file:
                _ = file.write(f"{local_key}.remote=2\n")
            self.assertIsInstance(publish_fixture_limit(hana_key, "6", "5"), console_tune.Saved)
            self.assertEqual(refused_limit(local_key, "4", "3"), UNAVAILABLE_LIMIT)
            self.assertIn(f"{local_key}.remote=2", configuration.read_text(encoding="utf-8"))
        self.assertIn("gpu_test_slots=7", legacy.read_text(encoding="utf-8"))

    def test_save_checks_the_shown_limit_with_the_journal_lock(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        for case, initial, requested, second_writer, expected in (
            ("already changed to the requested value", "5", "5", False, console_tune.Saved()),
            ("another tune writer changed the setting after the console read", "4", "6", True,
             console_tune.SaveConflict(console_tune.CHANGED_LIMIT)),
        ):
            with self.subTest(case=case):
                config_dir = directory / requested
                config_dir.mkdir()
                config = config_dir / "build_targets.conf"
                key = "lanes.natedev.hana.gpu_tests"
                _ = config.write_text(f"{key}={initial}\n", encoding="utf-8")
                with mock.patch.dict("os.environ", {**env, "CONF_DIR": str(config_dir),
                                                    "XDG_STATE_HOME": str(config_dir / "state"), "USER_ZONE": "UTC"}):
                    if second_writer:
                        _ = live_settings.stage_save(live_settings.WaitingChange(
                            "build_targets", key, "5", "Another tune writer."))
                    outcome = console_tune.publish_changes("build_targets", [console_tune.SettingChange(key, "4", requested)])
                    with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                        self.assertEqual([change.value for change in journal.changes], ["5"] if second_writer else [])

                self.assertEqual(outcome, expected)
                self.assertIn(f"{key}=5", config.read_text(encoding="utf-8"))

    def test_a_repeat_saves_only_the_keys_that_do_not_have_their_new_value(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        config = directory / "build_targets.conf"
        changes = [console_tune.SettingChange("cap.first", "0.157", "0.3"), console_tune.SettingChange("cap.second", "0.25", "0.3")]
        with (mock.patch.dict("os.environ", {**env, "CONF_DIR": str(directory),
                                             "XDG_STATE_HOME": str(directory / "state"), "USER_ZONE": "UTC"}),
              mock.patch.object(live_settings, "start_readers"),
              mock.patch.object(live_settings, "write_mac_values") as write_mac):
            # The first key has a third value, so the save changes no key.
            _ = config.write_text("cap.first=0.4\ncap.second=0.25\n", encoding="utf-8")
            self.assertIsInstance(publish_fixture_changes("build_targets", changes), console_tune.SaveConflict)
            self.assertEqual(config.read_text(encoding="utf-8"), "cap.first=0.4\ncap.second=0.25\n")
            write_mac.assert_not_called()

            _ = config.write_text("cap.first=0.3\ncap.second=0.25\n", encoding="utf-8")
            for _ in range(2):
                self.assertIsInstance(publish_fixture_changes("build_targets", changes), console_tune.Saved)
                self.assertEqual(config.read_text(encoding="utf-8"), "cap.first=0.3\ncap.second=0.3\n")
            write_mac.assert_called_once_with("build_targets", {"cap.second": "0.3"}, order=1)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                self.assertEqual([(change.key, change.value) for change in journal.changes], [("cap.second", "0.3")])

    def test_a_save_of_several_keys_changes_all_or_none(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        config = directory / "build_targets.conf"
        _ = config.write_text("# range: 0.01..10\ncap.first=0.157\n# range: 0.01..5\ncap.second=0.25\n", encoding="utf-8")
        before = config.read_bytes()

        def save(value: str, second_shown: str = "0.25") -> console_tune.Saved | console_tune.SaveConflict:
            return publish_fixture_changes("build_targets", [console_tune.SettingChange("cap.first", "0.157", value),
                                                             console_tune.SettingChange("cap.second", second_shown, value)])

        with (mock.patch.dict("os.environ", {**env, "CONF_DIR": str(directory),
                                             "XDG_STATE_HOME": str(directory / "state"), "USER_ZONE": "UTC"}),
              mock.patch.object(live_settings, "start_readers"),
              mock.patch.object(live_settings, "write_mac_values") as write_mac):
            self.assertIsInstance(save("0.3", "0.24"), console_tune.SaveConflict)
            with self.assertRaisesRegex(conf.Unusable, "outside range 0.01..5"):
                _ = save("6")
            with (mock.patch.object(live_settings, "write_text_atomic", side_effect=OSError("disk full")),
                  self.assertRaisesRegex(OSError, "disk full")):
                _ = save("0.3")
            self.assertEqual(config.read_bytes(), before)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                self.assertEqual(journal.changes, [])
            write_mac.assert_not_called()

            self.assertIsInstance(save("0.3"), console_tune.Saved)
            self.assertEqual(config.read_bytes(), before.replace(b"0.157", b"0.3").replace(b"0.25", b"0.3"))
            write_mac.assert_called_once_with("build_targets", {"cap.first": "0.3", "cap.second": "0.3"}, order=1)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                self.assertEqual([(change.key, change.value, change.save_order) for change in journal.changes],
                                 [("cap.first", "0.3", 1), ("cap.second", "0.3", 1)])
                self.assertIn("\nUser-Approved: Set cap.first to 0.3 USD per hour on the Machines page\n", journal.changes[0].message)


UNAVAILABLE_LIMIT = "tune: The live limit is unavailable or this page cannot change it."


def refused_limit(key: str, value: str, shown_value: str) -> str:
    """Give the reason of the save command that refuses the change."""
    with redirect_stderr(StringIO()) as reason:
        code = console_tune.machine_settings_main([console_tune.MACHINE_SETTINGS, "--", "build_targets", key, shown_value, value])
    return reason.getvalue().strip() if code == console_tune.BuildSaveExit.REFUSED else f"exit {code}"


def publish_fixture_changes(document: str,
                            changes: Sequence[console_tune.SettingChange]) -> console_tune.Saved | console_tune.SaveConflict:
    """Save in this process and give the result that the page gets from the save command."""
    try:
        console_tune.stage_changes(document, changes)
    except console_tune.SettingChanged as conflict:
        return console_tune.SaveConflict(str(conflict))
    return console_tune.Saved()


def publish_fixture_limit(key: str, value: str, shown_value: str) -> console_tune.Saved | console_tune.SaveConflict:
    return publish_fixture_changes("build_targets", [console_tune.SettingChange(key, shown_value, value)])
