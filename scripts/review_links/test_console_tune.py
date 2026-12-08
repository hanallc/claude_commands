"""Check the Builds page Save against the live configuration."""

import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.build_targets import target_config
from scripts.lib import conf, live_settings, waiting_rows
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.review_links import console_tune


class BuildLimitSaveTests(unittest.TestCase):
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
              mock.patch.object(live_settings, "start_readers"), mock.patch.object(live_settings, "write_mac"),
              mock.patch.object(console_tune, "publish_build_limit", side_effect=publish_fixture_limit)):
            outcome = console_tune.save("builds", hana_key, "5", shown_value="1")
            self.assertIsInstance(outcome.result, console_tune.Saved)
            registry = conf.read("build_targets")
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana"), target_config.CappedLane(5))
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True),
                             target_config.CappedLane(2))
            self.assertEqual(target_config.lane_limit(registry, "hana-gpu", "hana", gpu_tests=True),
                             target_config.CappedLane(4))
            refused = console_tune.save("builds", aws_key, "-1", shown_value="4")
            self.assertIsInstance(refused.result, console_tune.Refused)
            outcome = console_tune.save("builds", aws_key, "0", shown_value="4")
            self.assertIsInstance(outcome.result, console_tune.Saved)
            self.assertEqual(outcome.live, conf.UsableLiveValue("0"))
            registry = conf.read("build_targets")
            self.assertEqual(target_config.lane_limit(registry, "hana-gpu", "hana", gpu_tests=True),
                             target_config.ClosedLane())
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True),
                             target_config.CappedLane(2))
            outcome = console_tune.save("builds", local_key, "3", shown_value="2")
            self.assertIsInstance(outcome.result, console_tune.Saved)
            registry = conf.read("build_targets")
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana"), target_config.CappedLane(5))
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True),
                             target_config.CappedLane(3))
            self.assertEqual(target_config.lane_limit(registry, "hana-gpu", "hana", gpu_tests=True),
                             target_config.ClosedLane())
            self.assertIsInstance(console_tune.save("builds", "gpu_test_slots", "8", shown_value="7").result,
                                  console_tune.Refused)
            with configuration.open("a", encoding="utf-8") as file:
                _ = file.write(f"{local_key}.remote=2\n")
            outcome = console_tune.save("builds", hana_key, "6", shown_value="5")
            self.assertIsInstance(outcome.result, console_tune.Saved)
            self.assertIsInstance(console_tune.save("builds", local_key, "4", shown_value="3").result,
                                  console_tune.Refused)
            self.assertIn(f"{local_key}.remote=2", configuration.read_text(encoding="utf-8"))
        self.assertIn("gpu_test_slots=7", legacy.read_text(encoding="utf-8"))

    def test_save_checks_the_shown_limit_with_the_journal_lock(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = fixture_git_environment(directory)
        _ = subprocess.run(["git", "init", "-q", str(directory)], env=env,
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        for case, initial, requested, second_writer in (
            ("already changed to the requested value", "5", "5", False),
            ("another tune writer changes the setting after the console read", "4", "6", True),
        ):
            with self.subTest(case=case):
                config_dir = directory / requested
                config_dir.mkdir()
                config = config_dir / "build_targets.conf"
                key = "lanes.natedev.hana.gpu_tests"
                _ = config.write_text(f"{key}={initial}\n", encoding="utf-8")
                read = conf.read

                def read_before_other_tune(document: str | Path) -> conf.ConfigRead:
                    reading = read(document)
                    if second_writer:
                        _ = live_settings.stage_save(live_settings.WaitingChange(
                            "build_targets", key, "5", "Another tune writer."))
                    return reading

                with (mock.patch.dict("os.environ", {**env, "CONF_DIR": str(config_dir),
                                                     "XDG_STATE_HOME": str(config_dir / "state"), "USER_ZONE": "UTC"}),
                      mock.patch.object(conf, "read", side_effect=read_before_other_tune)):
                    outcome = console_tune.save("builds", key, requested, shown_value="4")
                    with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                        self.assertEqual([change.value for change in journal.changes], ["5"] if second_writer else [])

                self.assertIsInstance(outcome.result, console_tune.SaveConflict)
                self.assertEqual(outcome.live, conf.UsableLiveValue("5"))
                self.assertIsNotNone(outcome.live_read_at)
                self.assertIn(f"{key}=5", config.read_text(encoding="utf-8"))


def publish_fixture_limit(key: str, value: str, shown_value: str, local_time: str) -> console_tune.Saved:
    console_tune.stage_build_limit(key, value, shown_value, local_time)
    return console_tune.Saved()
