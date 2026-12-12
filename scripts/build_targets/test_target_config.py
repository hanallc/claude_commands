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

    def test_facts_that_keep_a_step_on_this_host_give_their_reasons(self) -> None:
        fact = target_config.StepFact
        cases: tuple[tuple[frozenset[target_config.StepFact], str], ...] = (
            (frozenset(), ""), (frozenset({fact.MACOS}), ""),
            (frozenset({fact.LINUX_ONLY}), "the package has Linux-only code"))
        for facts, expected in cases:
            with self.subTest(facts=sorted(facts)):
                self.assertEqual(target_config.step_fact_local_reason(facts), expected)

    def test_a_route_claims_the_fact_that_made_it(self) -> None:
        fact = target_config.StepFact
        cases: tuple[tuple[target_config.StepRoute, target_config.StepFact | None], ...] = (
            (target_config.MAC_ONLY, fact.MACOS),
            (target_config.LocalRequired("the package has Linux-only code"), fact.LINUX_ONLY),
            (target_config.LOCAL_CALLER, None), (target_config.WRITES_TREE, None),
            (target_config.PinnedTarget("mac"), None), (target_config.ANY_ELIGIBLE_TARGET, None))
        for route, expected in cases:
            with self.subTest(route=route):
                self.assertEqual(target_config.step_fact(route), expected)

    def test_the_configuration_names_the_macos_machine(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            _ = (Path(folder) / "studio.conf").write_text("")
            _ = path.write_text("targets=natedev,studio\nkind.natedev=local\nplatform.natedev=linux\n"
                                + "kind.studio=ssh\nplatform.studio=macos\nsettings.studio=studio.conf\n"
                                + "gpu_test_targets=studio natedev\n")
            registry = conf.read(path)
            self.assertEqual(target_config.macos_target(registry), "studio")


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
                + "lanes.mac-linux.claude_commands=2\n")
            registry = conf.read(path)
            for repository, expected in (("missing", target_config.ClosedLane()), ("disabled", target_config.ClosedLane()),
                                         ("hana", target_config.CappedLane(1))):
                with self.subTest(repository=repository):
                    self.assertEqual(target_config.lane_limit(registry, "natedev", repository), expected)
            with self.assertRaisesRegex(conf.Unusable, "expected 0 or a positive integer"):
                _ = target_config.lane_limit(registry, "natedev", "old_word")
            self.assertEqual(target_config.lane_limit(registry, "natedev", "hana", gpu_tests=True), target_config.CappedLane(4))
            for target, repo in (("mac", "hana"), ("mac-linux", "claude_commands")):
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
