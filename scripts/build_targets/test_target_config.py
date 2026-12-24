"""Test the lane settings used by build targets."""

from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

from scripts.build_targets import target_config
from scripts.lib import conf


class StepFactTests(unittest.TestCase):
    """List 2602: a step names what it needs, and the configuration names the machines."""

    def test_linux_only_names_each_linux_machine_and_the_scaler(self) -> None:
        """L2602 part a: linux-only means any Linux machine, so the scaler counts and the Mac does not."""
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            for name in ("studio", "guest", "cloud"):
                _ = (Path(folder) / f"{name}.conf").write_text("")
            _ = path.write_text("targets=natedev,studio,guest,cloud\nkind.natedev=local\nplatform.natedev=linux\n"
                                + "kind.studio=ssh\nplatform.studio=macos\nsettings.studio=studio.conf\n"
                                + "kind.guest=ssh\nplatform.guest=linux\nsettings.guest=guest.conf\n"
                                + "kind.cloud=scaler\nsettings.cloud=cloud.conf\n")
            self.assertEqual(target_config.linux_targets(conf.read(path)), frozenset({"natedev", "guest", "cloud"}))

    def test_the_configuration_names_the_macos_machine(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            _ = (Path(folder) / "studio.conf").write_text("")
            _ = path.write_text("targets=natedev,studio\nkind.natedev=local\nplatform.natedev=linux\n"
                                + "kind.studio=ssh\nplatform.studio=macos\nsettings.studio=studio.conf\n"
                                + "gpu_test_targets=studio natedev\n")
            registry = conf.read(path)
            self.assertEqual(target_config.macos_target(registry), "studio")

    def test_a_second_mac_first_in_the_order_keeps_the_macos_steps_on_the_mac(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            _ = (Path(folder) / "mac.conf").write_text("")
            _ = path.write_text("targets=studio,mac\n" + "".join(
                f"kind.{name}=ssh\nplatform.{name}=macos\nsettings.{name}=mac.conf\n" for name in ("studio", "mac")))
            self.assertEqual(target_config.macos_target(conf.read(path)), "mac")


class SettingsPathTests(unittest.TestCase):
    def test_one_command_resolves_a_settings_path_once_and_the_next_command_resolves_it_again(self) -> None:
        with TemporaryDirectory() as raw:
            folder = Path(raw).resolve()
            path, link = folder / "build_targets.conf", folder / "studio.conf"
            for name in ("first", "second"):
                _ = (folder / name).write_text("")
            _ = path.write_text("targets=studio\nkind.studio=ssh\nplatform.studio=macos\nsettings.studio=studio.conf\n")

            def settings() -> Path:
                target, = target_config.read_registered_targets(path)
                assert isinstance(target, target_config.SshTarget), target
                return target.settings

            link.symlink_to(folder / "first")
            with target_config.command_configuration():
                self.assertEqual(settings(), folder / "first")
                link.unlink()
                link.symlink_to(folder / "second")
                self.assertEqual(settings(), folder / "first")
            for _ in range(2):
                self.assertEqual(settings(), folder / "second")


class LaneConfigurationTests(unittest.TestCase):
    def test_missing_guest_switch_cannot_recover_an_on_value(self) -> None:
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"CONF_DIR": folder}):
            _ = (Path(folder) / "build_targets.conf").write_text("lanes.mac-linux.claude_commands=1\n")
            registry = conf.read_or_repository("build_targets", missing_keys_from_repository=True)
            self.assertFalse(target_config.target_enabled(registry, "mac-linux"))

    def test_required_guest_switch_does_not_read_history(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            _ = path.write_text("lanes.mac-linux.claude_commands=1\n")
            registry = conf.read(path)
            with (patch.object(conf, "_committed_settings", side_effect=AssertionError("Read committed settings")),
                  self.assertRaisesRegex(conf.Unusable, "enabled.mac-linux")):
                _ = target_config.enabled_lane_limit(registry, "mac-linux", "claude", required=True)

    def test_lane_values(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            _ = path.write_text(
                "lanes.natedev.disabled=0\n"
                + "lanes.natedev.old_word=unlimited\n"
                + "lanes.natedev.hana=1\n"
                + "lanes.natedev.hana.gpu_tests=4\n"
                + "lanes.mac.hana=2\n"
                + "platform.studio=macos\nlanes.studio.hana=2\n"
                + "lanes.mac-linux.claude_commands=2\n")
            registry = conf.read(path)
            for repository, expected in (("missing", target_config.ClosedLane()), ("disabled", target_config.ClosedLane()),
                                         ("hana", target_config.CappedLane(1))):
                with self.subTest(repository=repository):
                    self.assertEqual(target_config.lane_limit(registry, "natedev", repository), expected)
            with self.assertRaisesRegex(conf.Unusable, "expected 0 or a positive integer"):
                _ = target_config.lane_limit(registry, "natedev", "old_word")
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True), target_config.CappedLane(4))
            for target, repo in (("mac", "hana"), ("studio", "hana"), ("mac-linux", "claude_commands")):
                with self.subTest(target=target), self.assertRaisesRegex(conf.Unusable, "expected 0 or 1"):
                    _ = target_config.lane_limit(registry, target, repo)

    def test_native_mac_and_guest_use_independent_claude_lanes(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            _ = path.write_text("enabled.mac=off\nenabled.mac-linux=on\n"
                                + "lanes.mac.claude_commands=1\nlanes.mac-linux.claude_commands=1\n")
            registry = conf.read(path)
            self.assertEqual(target_config.enabled_lane_limit(registry, "mac", ".claude"), target_config.ClosedLane())
            self.assertEqual(target_config.enabled_lane_limit(registry, "mac-linux", "claude"), target_config.CappedLane(1))
            _ = path.write_text("enabled.mac=on\nenabled.mac-linux=on\n"
                                + "lanes.mac.claude_commands=1\nlanes.mac-linux.claude_commands=0\n")
            registry = conf.read(path)
            self.assertEqual(target_config.enabled_lane_limit(registry, "mac", ".claude"), target_config.CappedLane(1))
            self.assertEqual(target_config.enabled_lane_limit(registry, "mac-linux", "claude"), target_config.ClosedLane())
