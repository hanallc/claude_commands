"""The one machine watch: one notice per outage, to the right receiver, for every machine kind."""

from __future__ import annotations

import io
import math
import json
import os
import subprocess
import tempfile
import time
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast, final, override
from unittest import mock

from scripts.alerts import switch
from scripts.aws_target import hana_placement, launch_watch
from scripts.build_targets import mac_linux, target_config, targets
from scripts.build_queue import admission_protocol, admission_records, placement, queue_snapshot
from scripts.build_targets.target_config import RegisteredTarget, Target
from scripts.buildlog import ci, cli, mac_idle, mac_idle_alert, machine_facts, machine_watch, sample
from scripts.buildlog.mac_idle_test_support import NotificationGuardedTestCase
from scripts.buildlog.test_index import use_test_log
from scripts.direct import step_record
from scripts.production import staff
from scripts.production.staff_test_support import duty_holder_fixture
from scripts.lib import conf
from scripts.lint import memory_admit
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.mac_test import eligibility, mac_test, offload
from scripts.message import send_budget

use_test_log()

START = 100_000.0
QUOTA_WAIT = placement.TemporaryExclusion("quota")
HOUR = 3600.0


def write_block(path: Path, block: mac_test.ActiveMacBlock) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mac_test.write_block(path, block)


OUTAGE_HOLDER = duty_holder_fixture(staff.Duty.MACHINE_OUTAGE_ALERTS, "fixture-outage")
QUEUE_HOLDER = duty_holder_fixture(staff.Duty.BUILD_QUEUE_ALERTS, "fixture-queue")
OUTAGE_ADDRESS = f"staff:{OUTAGE_HOLDER.id}"
QUEUE_ADDRESS = f"staff:{QUEUE_HOLDER.id}"


@final
class MachineWatchTests(NotificationGuardedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.paths = machine_watch.WatchPaths(Path(), mac_idle.MacIdlePaths(Path(), Path(), Path()))
        self.commands: list[list[str]] = []
        self.texts: list[str] = []
        self.gpu: tuple[str, ...] | hana_placement.HanaStepRefused = ("g6.xlarge",)
        self.ssh_state: targets.TargetState = targets.Free()
        self.refused: set[str] = set()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.root / "config"
        config.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(config),
            "BUILD_TARGETS_STATE_DIR": str(self.root / "targets"),
            "MAC_TEST_STATE_DIR": str(self.root / "mac-state"),
            "MAC_IDLE_STATE_DIR": str(self.root / "mac-idle"),
            "MACHINE_WATCH_STATE_DIR": str(self.root / "watch"),
            "VERIFY_STEPS_DIR": str(self.root / "steps"),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "BUILD_HOLD_DIR": str(self.root / "holds"),
        }))
        for stem in ("build_targets", "mac_test", "mac_linux", "cloud_gate", "lint", "user_zone"):
            _ = write_config_fixture(config / f"{stem}.conf")
        (self.root / "mac-state").mkdir()
        _ = self.enterContext(mock.patch.object(staff, "snapshot",
            return_value=staff.StaffSnapshot((OUTAGE_HOLDER, QUEUE_HOLDER))))
        self.paths = machine_watch.watch_paths()
        _ = self.enterContext(mock.patch.object(ci, "check_runner_losses"))
        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=self.fake_run))
        _ = self.enterContext(mock.patch.object(send_budget, "seconds", return_value=30.0))
        _ = self.enterContext(mock.patch.object(hana_placement, "open_setup", side_effect=self.open_setup))
        _ = self.enterContext(mock.patch.object(targets, "ssh_target_state", side_effect=self.read_ssh_state))

    def open_setup(self, _transport: object) -> tuple[str, ...] | hana_placement.HanaStepRefused:
        return self.gpu

    def read_ssh_state(self, _target: object) -> targets.TargetState:
        return self.ssh_state

    def fake_run(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """Record each send.py call. No push or message leaves the test. A receiver in `refused` gets no message."""
        if not any(word.endswith("send.py") for word in command):
            return subprocess.CompletedProcess(command, 1, "", "")
        self.commands.append(command)
        self.texts.append(str(kwargs.get("input", "")))
        if "--to" in command and command[command.index("--to") + 1] in self.refused:
            return subprocess.CompletedProcess(command, 1, "", "")
        return subprocess.CompletedProcess(command, 0, "SENT\n", "")

    def target(self, name: str) -> RegisteredTarget:
        return next(target for target in machine_watch.machines() if target.name == name)

    def step_target(self, name: str) -> Target:
        """A local or SSH target, which step records name."""
        found = self.target(name)
        assert not isinstance(found, target_config.ScalerTarget)
        return found

    def notice(self, name: str) -> float:
        key = "excluded_notice_seconds.mac" if name == "mac" else "excluded_notice_seconds"
        return conf.read(self.root / "config/build_targets.conf").value(
            key, conf.positive_whole_seconds, host_override=conf.HostOverride.IGNORED)

    def watch(self, name: str, now: float) -> None:
        machine_watch.watch_machine(self.target(name), self.paths, now, conf.read("build_targets"))

    def write_alert(self, now: float, state: str, cause: str, waiting: int, since: float = START) -> None:
        mac_idle.write_record(self.paths.mac.state / "alert.json", {
            "version": 1, "written": now, "state": state, "since": since, "changed": since, "waiting": waiting,
            "cause": cause, "holder": "", "detail": "", "until": now + HOUR if state == "unreachable" else 0,
            "messaged": True})

    def mac_pass(self, now: float, state: str = "unreachable", cause: str = "", waiting: int = 2) -> None:
        self.write_alert(now, state, cause, waiting)
        self.watch("mac", now)

    def step(self, name: str, state: step_record.StepState, targets_: tuple[str, ...], selected: str = "") -> None:
        step_record.write(step_record.StepRecord(
            name, os.getpid(), step_record.process_start(os.getpid()), self.root / "repo", "test",
            step_record.NamedPackage("sample"), step_record.AnyTarget(targets_), state, "2026-11-23T00:00:00Z",
            selected_target=selected))

    def unusable_pass(self, name: str, now: float) -> None:
        if name == "mac":
            self.mac_pass(now)
        else:
            self.watch(name, now)

    def waiting_pass(self, name: str, now: float) -> None:
        if name == "mac":
            self.mac_pass(now, "idle", "free", 3)
        else:
            self.watch(name, now)

    def make_unusable(self, name: str) -> None:
        if name == "mac-linux":
            self.ssh_state = targets.Unreachable("failed probe")
        elif name == "hana-gpu":
            self.gpu = hana_placement.HanaStepRefused("Hana GPU setup is required.")

    def receivers(self) -> list[str]:
        """Name each receiver: "nate" for a phone push, else the session that gets the message."""
        return ["nate" if "--text-id" in command else command[command.index("--to") + 1]
                for command in self.commands]

    def option(self, flag: str, index: int = -1) -> str:
        command = self.commands[index]
        return command[command.index(flag) + 1]

    def test_the_mac_uses_its_own_notice_time_and_another_machine_uses_the_shared_one(self) -> None:
        settings = conf.read("build_targets")
        self.assertEqual(machine_watch.notice_seconds("mac", settings), self.notice("mac"))
        shared = self.notice("natedev")
        for name in ("natedev", "mac-linux", "hana-gpu"):
            with self.subTest(machine=name):
                self.assertEqual(machine_watch.notice_seconds(name, settings), shared)

    def test_missing_outage_duty_names_the_duty_for_the_console_owner(self) -> None:
        owner = replace(OUTAGE_HOLDER, duties=())
        _ = write_config_fixture(conf.path("console"), f"owner.default={owner.id}\n")
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))):
            self.assertTrue(machine_watch.send_notice(self.target("hana-gpu"), machine_watch.NoticeKind.MESSAGE,
                machine_watch.StepsWait(1), START, START + 60))
        self.assertEqual(self.receivers(), [f"staff:{owner.id}"])
        self.assertTrue(self.texts[0].startswith("No staff row holds machine-outage-alerts;"))

    def test_an_unusable_machine_sends_one_notice_to_its_receivers_after_its_notice_time(self) -> None:
        sessions = [OUTAGE_ADDRESS]
        for name, receivers in (("mac", ["nate"]), ("mac-linux", ["nate"]), ("hana-gpu", sessions)):
            with self.subTest(machine=name):
                notice = self.notice(name)
                self.commands.clear()
                self.make_unusable(name)
                for now in (START, START + notice - 1):
                    self.unusable_pass(name, now)
                self.assertEqual(self.commands, [])
                self.unusable_pass(name, START + notice)
                self.assertEqual(self.receivers(), receivers)
                self.unusable_pass(name, START + notice + 60)
                self.assertEqual(self.receivers(), receivers)
                if name == "mac":
                    self.assertEqual(self.option("--text-id"), "mac_idle.unreachable")
                    self.assertEqual(self.option("--key"), f"mac-idle-{int(START)}")
                elif receivers == ["nate"]:
                    self.assertEqual(self.option("--text-id"), machine_watch.UNREACHABLE_TEXT)
                    self.assertEqual(self.option("--key"), f"machine-watch-{name}-{int(START)}")
                else:
                    self.assertEqual(self.option("--key"), f"machine-watch-{name}-{int(START)}")
                    self.assertIn(f"{name} has run no work for {int(notice // 60)} min", self.texts[-1])

    def test_machine_down_alert_switch_stops_every_machine_notice(self) -> None:
        """With the Alerts row Machine down off, no machine sends a push or a message; the outage counts as sent."""
        notice = self.notice("mac-linux")
        self.make_unusable("mac-linux")
        def allowed(number: int) -> bool:
            return number != machine_watch.MACHINE_DOWN_ALERT

        with mock.patch.object(switch, "allowed", side_effect=allowed):
            self.watch("mac-linux", START)
            self.watch("mac-linux", START + notice)
        self.assertEqual(self.commands, [])
        self.assertEqual(machine_watch.read_notice(self.paths.state / "mac-linux.json"),
                         {"since": START, "sent": True, "kind": machine_watch.NoticeKind.PUSH})

    def test_steps_that_wait_on_an_idle_machine_message_the_outage_holder_once(self) -> None:
        """A machine that takes no work is ours to repair, so no machine sends a phone push for it."""
        for name in ("natedev", "mac", "mac-linux", "hana-gpu"):
            with self.subTest(machine=name):
                notice = self.notice(name)
                self.commands.clear()
                if name == "natedev":
                    self.step("waiting", step_record.StepState.WAITING_HOLD, (name,))
                elif name != "mac":
                    self.step("waiting", step_record.StepState.WAITING_SSH, (name,), selected=name)
                if name != "mac":
                    self.step("running", step_record.StepState.ON_SSH, ("other",), selected="other")
                for now in (START, START + notice - 1):
                    self.waiting_pass(name, now)
                self.assertEqual(self.commands, [])
                self.waiting_pass(name, START + notice)
                self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
                self.waiting_pass(name, START + notice + 60)
                self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
                self.assertEqual(self.option("--key"), f"machine-watch-{name}-{int(START)}")
                steps = "3 steps wait" if name == "mac" else "1 step waits"
                self.assertIn(f"{steps} for it, and nobody turned it off.", self.texts[-1])
                if name != "mac":
                    # Work on the machine ends the outage, and a new wait starts a new one.
                    state = (step_record.StepState.ON_NATEDEV if name == "natedev" else step_record.StepState.ON_SSH)
                    self.step("running", state, (name,), selected="" if name == "natedev" else name)
                    self.waiting_pass(name, START + notice + 120)
                    self.assertFalse((self.paths.state / f"{name}.json").exists())
                    for record in (self.root / "steps").glob("*.json"):
                        record.unlink()
                    self.assertEqual(len(self.commands), 1)

    def test_a_machine_that_is_off_on_purpose_sends_nothing(self) -> None:
        config = self.root / "config"
        for name in ("natedev", "mac", "mac-linux", "hana-gpu"):
            with self.subTest(machine=name):
                _ = write_config_fixture(config / "build_targets.conf", f"enabled.{name}=off\n")
                self.make_unusable(name)
                # natedev has no unusable cause, so its outage is a step that waits for its hold.
                if name == "natedev":
                    self.step("waiting", step_record.StepState.WAITING_HOLD, (name,))
                else:
                    self.step("waiting", step_record.StepState.WAITING_SSH, (name,), selected=name)
                for now in (START, START + HOUR, START + 2 * HOUR):
                    self.unusable_pass(name, now)
                self.assertEqual(self.commands, [])
                self.assertFalse((self.paths.state / f"{name}.json").exists())
                self.assertTrue(mac_test.machine_switched_off(name))

    def test_a_mac_that_is_off_sends_no_text_for_its_linux_guest(self) -> None:
        _ = write_config_fixture(self.root / "config/build_targets.conf", "enabled.mac=off\n")
        self.make_unusable("mac-linux")
        self.step("waiting", step_record.StepState.WAITING_SSH, ("mac-linux",), selected="mac-linux")
        for now in (START, START + HOUR, START + 2 * HOUR):
            self.unusable_pass("mac-linux", now)
        self.assertEqual(self.commands, [])
        self.assertFalse((self.paths.state / "mac-linux.json").exists())
        self.assertTrue(machine_watch.cleared("mac-linux", START))

    def test_a_blocked_machine_that_does_not_answer_is_reported(self) -> None:
        # A block stops work, not messages: with the switch on, an outage is an error (List 2531).
        since = datetime.fromtimestamp(START, timezone.utc)
        write_block(target_config.ssh_target_state_directory("hana-gpu") / "block.json", mac_test.ActiveMacBlock(
            "research", "image work", since, since + timedelta(hours=4), mac_test.HolderQueue("research"),
            mac_test.NO_SHOWRUNNER, "off_before", mac_test.FREE_MESSAGE_NOT_NEEDED))
        self.assertFalse(mac_test.machine_switched_off("hana-gpu"))
        self.make_unusable("hana-gpu")
        self.step("waiting", step_record.StepState.WAITING_SSH, ("hana-gpu",), selected="hana-gpu")
        for now in (START, START + HOUR, START + 2 * HOUR):
            self.unusable_pass("hana-gpu", now)
        self.assertNotEqual(self.commands, [])

    def publish_view(self, waiting: tuple[float, ...], running: tuple[str, ...] = (), *,
                     eligibility: placement.HostEligibility = QUOTA_WAIT, backup_ready: bool = False,
                     extra_waits: tuple[tuple[float, placement.HostEligibility], ...] = (),
                     fresh_until: float = math.inf, local_only: bool = False) -> None:
        """Register the scaler and publish a queue view with one row for each wait."""
        _ = write_config_fixture(self.root / "config/build_targets.conf",
                                 "targets=claude-aws,mac,mac-linux,natedev\n")
        local = SimpleNamespace(destination=SimpleNamespace(target="natedev"),
            eligibility=placement.AllowedHost() if backup_ready else placement.TemporaryExclusion("off"))
        gate_targets = placement.GateTargets(("natedev",), ()) if local_only else None

        def waiter(since: float, state: placement.HostEligibility) -> SimpleNamespace:
            candidate = SimpleNamespace(destination=SimpleNamespace(target="claude-aws"), eligibility=state)
            candidates = (local,) if local_only else (candidate, local)
            return SimpleNamespace(since=since, placement_candidates=candidates, gate_targets=gate_targets)

        view = SimpleNamespace(
            waiting=tuple(waiter(since, eligibility) for since in waiting)
                    + tuple(waiter(since, state) for since, state in extra_waits),
            running=tuple(SimpleNamespace(assignment_target=target) for target in running))
        published = SimpleNamespace(fresh_until=fresh_until, reading=SimpleNamespace(view=view))
        _ = self.enterContext(mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=published))

    def test_a_run_that_waits_for_aws_with_no_start_messages_the_outage_holder_once(self) -> None:
        """List 948: AWS started nothing while a run waited, and no notice went."""
        notice = self.notice("claude-aws")
        reason = "Spot capacity is unavailable in every configured region"
        self.publish_view((START, START + 60), eligibility=placement.TemporaryExclusion(reason))
        for now in (START, START + notice - 1):
            self.watch("claude-aws", now)
        self.assertEqual(self.commands, [])
        self.watch("claude-aws", START + notice)
        self.watch("claude-aws", START + notice + 60)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), f"machine-watch-claude-aws-{int(START)}")
        self.assertIn(f"2 steps wait for it. AWS reports {reason}.", self.texts[-1])

    def test_the_aws_alert_switch_stops_only_the_aws_notice(self) -> None:
        """The Alerts row AWS off stops the claude-aws notice; another machine still sends its notice."""
        notice = self.notice("claude-aws")
        self.publish_view((START,))
        def allowed(number: int) -> bool:
            return number != machine_watch.AWS_ALERT

        with mock.patch.object(switch, "allowed", side_effect=allowed):
            self.watch("claude-aws", START)
            self.watch("claude-aws", START + notice)
            self.assertEqual(self.commands, [])
            self.assertEqual(machine_watch.read_notice(self.paths.state / "claude-aws.json"),
                             {"since": START, "sent": True, "kind": machine_watch.NoticeKind.MESSAGE})
            mac_linux_notice = self.notice("mac-linux")
            self.make_unusable("mac-linux")
            self.watch("mac-linux", START)
            self.watch("mac-linux", START + mac_linux_notice)
        self.assertNotEqual(self.commands, [])

    def test_a_good_aws_start_moves_the_outage_start_and_a_refusal_does_not(self) -> None:
        notice = self.notice("claude-aws")
        self.publish_view((START,))
        self.write_launches({"time": START + 600, "result": "launched", "attempt": "a"},
                            {"time": START + 1200, "result": "refused", "attempt": "b",
                             "error_code": "InsufficientInstanceCapacity"})
        self.watch("claude-aws", START + notice)
        self.assertEqual(self.commands, [])
        self.watch("claude-aws", START + 600 + notice)
        self.assertEqual(self.option("--key"), f"machine-watch-claude-aws-{int(START + 600)}")

    def test_aws_daily_limit_messages_at_once(self) -> None:
        registry = self.root / "config/build_targets.conf"
        _ = write_config_fixture(registry, "enabled.claude-aws=on\n")
        for reason, words in (("daily_limit", "daily spending limit"),
                              ("The Spot interruption retry limit is reached", "retry limit")):
            with self.subTest(reason=reason):
                (self.paths.state / "claude-aws.json").unlink(missing_ok=True)
                self.commands.clear()
                self.texts.clear()
                self.publish_view((START,), eligibility=placement.TemporaryExclusion(reason), backup_ready=True)
                self.watch("claude-aws", START)
                self.assertEqual(self.commands, [])

                self.publish_view((START,), eligibility=placement.TemporaryExclusion(reason))
                self.watch("claude-aws", START)
                self.watch("claude-aws", START + self.notice("claude-aws"))
                self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
                self.assertIn(words, self.texts[0].lower())
                self.assertIn("0 min", self.texts[0])

    def test_the_natedev_hold_does_not_switch_off_aws(self) -> None:
        self.publish_view((START,), eligibility=placement.AllowedHost())
        holds = self.root / "holds"
        holds.mkdir()
        _ = (holds / "nate").write_text("2026-11-23T00:00:00Z kernel update\n")
        self.assertFalse(mac_test.machine_switched_off("claude-aws"))

    def test_aws_switched_off_sends_nothing_while_a_backup_is_on(self) -> None:
        notice = self.notice("claude-aws")
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("off"))
        self.assertFalse(mac_test.machine_switched_off("claude-aws"))
        _ = write_config_fixture(self.root / "config/build_targets.conf", "enabled.claude-aws=off\n")
        self.assertTrue(mac_test.machine_switched_off("claude-aws"))
        for now in (START, START + notice, START + 2 * notice):
            self.watch("claude-aws", now)
        self.assertEqual(self.commands, [])
        self.assertFalse((self.paths.state / "claude-aws.json").exists())

    def test_all_gate_targets_off_sends_one_blocked_notice_per_receiver(self) -> None:
        registry = self.root / "config/build_targets.conf"
        notice = self.paths.state / "claude-aws.json"
        for switch_closed in (True, False):
            with self.subTest(switch_closed=switch_closed):
                self.commands.clear()
                self.texts.clear()
                self.publish_view((START,), eligibility=placement.TemporaryExclusion("off"), local_only=not switch_closed)
                _ = write_config_fixture(registry,
                    "enabled.claude-aws=off\nenabled.natedev=off\nenabled.mac-linux=off\n" if switch_closed else
                    "lanes.claude-aws.claude_commands=0\nlanes.natedev.claude_commands=0\nlanes.mac-linux.claude_commands=0\n"
                    + "enabled.claude-aws=on\nenabled.natedev=on\nenabled.mac-linux=on\n")

                self.watch("claude-aws", START)
                self.watch("claude-aws", START + 60)
                self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
                self.assertIn("has blocked steps for 0 min", self.texts[0])
                self.assertIn("All gate targets are off.", self.texts[0])
                self.assertEqual(self.option("--key"), f"machine-watch-claude-aws-{int(START)}")

                _ = write_config_fixture(registry,
                    "enabled.claude-aws=off\nenabled.natedev=on\nlanes.natedev.claude_commands=1\n")
                self.watch("claude-aws", START + 120)
                self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
                self.assertFalse(notice.exists())

    def test_all_gate_targets_off_needs_a_fresh_wait(self) -> None:
        registry = self.root / "config/build_targets.conf"
        _ = write_config_fixture(registry, "enabled.claude-aws=off\nenabled.natedev=off\nenabled.mac-linux=off\n")
        for waits, fresh_until in (((), math.inf), ((START,), START - 1)):
            with self.subTest(waits=waits):
                self.publish_view(waits, eligibility=placement.TemporaryExclusion("off"), fresh_until=fresh_until)
                self.watch("claude-aws", START)
                self.assertEqual(self.receivers(), [])

    def test_alert_66_switch_stops_the_aws_capacity_notice(self) -> None:
        config = self.root / "config"
        _ = (config / "alerts.conf").write_text("off=66\n")
        _ = write_config_fixture(config / "build_targets.conf", "enabled.claude-aws=on\n")
        self.publish_view((START,), eligibility=placement.TemporaryExclusion(
            "Spot capacity is unavailable in every configured region"))
        self.watch("claude-aws", START + self.notice("claude-aws"))
        self.assertEqual(self.receivers(), [])

    def test_aws_daily_limit_messages_while_another_aws_gate_runs(self) -> None:
        self.publish_view((START,), ("claude-aws",), eligibility=placement.TemporaryExclusion("daily_limit"))
        self.watch("claude-aws", START)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.assertIn("daily spending limit", self.texts[0])

    def test_switching_aws_off_suppresses_the_daily_limit_notice(self) -> None:
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("AWS daily limit reached"))
        _ = write_config_fixture(self.root / "config/build_targets.conf", "enabled.claude-aws=off\n")
        self.watch("claude-aws", START)
        self.assertEqual(self.receivers(), [])

    def test_switching_aws_off_during_capacity_backoff_ends_the_notice(self) -> None:
        registry = self.root / "config/build_targets.conf"
        path = self.paths.state / "claude-aws.json"
        for already_sent in (False, True):
            with self.subTest(already_sent=already_sent):
                path.unlink(missing_ok=True)
                self.commands.clear()
                self.texts.clear()
                _ = write_config_fixture(registry, "enabled.claude-aws=on\n")
                self.publish_view((START,), eligibility=placement.TemporaryExclusion(
                    "Spot capacity is unavailable in every configured region"))
                self.write_launches({"time": START + 60, "result": "launched", "attempt": "earlier"})
                now = START + 60 + (self.notice("claude-aws") if already_sent else 0)
                expected_receivers = [OUTAGE_ADDRESS] if already_sent else []
                self.watch("claude-aws", now)
                self.assertEqual(self.receivers(), expected_receivers)
                self.assertTrue(path.exists())
                _ = write_config_fixture(registry, "enabled.claude-aws=off\n")
                self.watch("claude-aws", now + 1)
                self.assertEqual(self.receivers(), expected_receivers)
                self.assertFalse(path.exists())
                self.publish_view((START,), eligibility=placement.TemporaryExclusion("off"))
                self.watch("claude-aws", now + 2)
                self.assertEqual(self.receivers(), expected_receivers)

    def test_daily_limit_follows_the_accounting_day_across_wait_changes_and_queue_gaps(self) -> None:
        _ = write_config_fixture(self.root / "config/aws_target.conf", "accounting_zone=UTC\n")
        limit = placement.TemporaryExclusion("daily_limit")
        # The oldest blocked step changed in both directions on December 16.
        for hour, minute, second, waits in (
            (22, 24, 36, (1797458063, 1797458141, 1797458219, 1797458547)),
            (22, 27, 42, (1797458141, 1797458219, 1797458547)),
            (22, 28, 50, (1797458219, 1797458547)),
            (23, 48, 59, (1797462868,)),
            (23, 49, 17, (1797459505, 1797462868)),
            (23, 50, 0, ()),
            (23, 59, 26, (1797461429,)),
        ):
            self.publish_view(waits, eligibility=limit)
            now = datetime(2026, 12, 16, hour, minute, second, tzinfo=timezone.utc)
            self.watch("claude-aws", now.timestamp())
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), "machine-watch-claude-aws-daily-limit-2026-12-16")
        self.watch("claude-aws", datetime(2026, 12, 17, tzinfo=timezone.utc).timestamp())
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS, OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), "machine-watch-claude-aws-daily-limit-2026-12-17")

    def test_daily_limit_retries_failed_delivery_and_keeps_retry_limit_separate(self) -> None:
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("AWS daily limit reached"))
        self.refused.add(OUTAGE_ADDRESS)
        self.watch("claude-aws", START)
        self.refused.clear()
        self.watch("claude-aws", START + 60)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS, OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key", 0), self.option("--key", 1))
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("The box failure retry limit is reached"))
        self.watch("claude-aws", START + 120)
        self.assertEqual(len(self.commands), 3)
        self.assertIn("retry limit", self.texts[-1])

    def test_daily_limit_sender_protects_the_day_after_notice_state_loss(self) -> None:
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("daily_limit"))
        self.watch("claude-aws", START)
        path = self.paths.state / "claude-aws-daily-limit.json"
        path.unlink()
        accepted_key = self.option("--key")

        def sender(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            result = self.fake_run(command, **kwargs)
            if "--once-per-key" in command and self.option("--key") == accepted_key:
                return subprocess.CompletedProcess(command, 0, "SKIPPED: the earlier copy has durable acceptance\n", "")
            return result

        with mock.patch.object(subprocess, "run", side_effect=sender):
            self.watch("claude-aws", START + 60)
            _ = path.write_text("{")
            self.watch("claude-aws", START + 120)
            self.watch("claude-aws", START + 180)
        self.assertEqual(len(self.commands), 3)
        for index, command in enumerate(self.commands):
            self.assertIn("--once-per-key", command)
            self.assertEqual(self.option("--key", index), self.option("--key", 0))

    def test_disabled_alert_does_not_consume_the_daily_notice(self) -> None:
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("daily_limit"))
        for disabled in (machine_watch.MACHINE_DOWN_ALERT, machine_watch.AWS_ALERT):
            def allowed(number: int, off: int = disabled) -> bool:
                return number != off

            with mock.patch.object(switch, "allowed", side_effect=allowed):
                self.watch("claude-aws", START)
            self.assertFalse((self.paths.state / "claude-aws-daily-limit.json").exists())
        self.assertEqual(self.commands, [])
        self.watch("claude-aws", START + 60)
        self.watch("claude-aws", START + 120)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])

    def test_simultaneous_limits_send_two_separate_notices(self) -> None:
        retry = placement.TemporaryExclusion("The box failure retry limit is reached")
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("daily_limit"),
                          extra_waits=((START + 30, retry),))
        self.watch("claude-aws", START + 60)
        self.watch("claude-aws", START + 120)
        self.publish_view((START + 30,), eligibility=retry)
        self.watch("claude-aws", START + 180)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS, OUTAGE_ADDRESS])
        self.assertIn("daily spending limit", self.texts[0])
        self.assertNotIn("retry limit", self.texts[0])
        self.assertIn("retry limit", self.texts[1])
        self.assertNotIn("daily spending limit", self.texts[1])

    def test_daily_and_retry_limits_each_send_once_in_either_order(self) -> None:
        daily = placement.TemporaryExclusion("daily_limit")
        retry = placement.TemporaryExclusion("The box failure retry limit is reached")
        for first in (daily, retry):
            with self.subTest(first=first):
                self.commands.clear()
                self.texts.clear()
                for name in ("claude-aws.json", "claude-aws-daily-limit.json"):
                    (self.paths.state / name).unlink(missing_ok=True)
                self.publish_view((START,), eligibility=first)
                self.watch("claude-aws", START)
                second = retry if first is daily else daily
                self.publish_view((START,), eligibility=first, extra_waits=((START + 30, second),))
                self.watch("claude-aws", START + 60)
                self.watch("claude-aws", START + 120)
                retry_start = START + 30 if first is daily else START
                self.publish_view((retry_start,), eligibility=retry)
                self.watch("claude-aws", START + 180)
                self.assertEqual(self.receivers(), [OUTAGE_ADDRESS, OUTAGE_ADDRESS])
                d, r = (0, 1) if first is daily else (1, 0)
                self.assertIn("daily spending limit", self.texts[d])
                self.assertNotIn("retry limit", self.texts[d])
                self.assertIn("--once-per-key", self.commands[d])
                self.assertIn("retry limit", self.texts[r])
                self.assertNotIn("daily spending limit", self.texts[r])
                self.assertNotIn("--once-per-key", self.commands[r])
                self.assertEqual(self.option("--key", r), f"machine-watch-claude-aws-{int(retry_start)}")

    def test_lost_daily_state_does_not_hide_a_new_retry_limit(self) -> None:
        daily = placement.TemporaryExclusion("daily_limit")
        retry = placement.TemporaryExclusion("The box failure retry limit is reached")
        self.publish_view((START,), eligibility=daily)
        self.watch("claude-aws", START)
        (self.paths.state / "claude-aws-daily-limit.json").unlink()
        self.publish_view((START,), eligibility=daily, extra_waits=((START + 30, retry),))

        def sender(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            result = self.fake_run(command, **kwargs)
            if self.option("--key") == self.option("--key", 0):
                return subprocess.CompletedProcess(command, 0, "SKIPPED: the earlier copy has durable acceptance\n", "")
            return result

        with mock.patch.object(subprocess, "run", side_effect=sender):
            self.watch("claude-aws", START + 60)
            self.watch("claude-aws", START + 120)
        self.assertEqual(len(self.commands), 3)
        self.assertEqual(self.option("--key", 0), self.option("--key", 1))
        self.assertNotIn("retry limit", self.texts[1])
        self.assertEqual(self.option("--key", 2), f"machine-watch-claude-aws-{int(START + 30)}")
        self.assertIn("retry limit", self.texts[2])

    def test_another_launch_keeps_the_daily_limit_notice_key(self) -> None:
        self.publish_view((START,), eligibility=placement.TemporaryExclusion("daily_limit"))
        self.watch("claude-aws", START)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        key = self.option("--key")
        self.write_launches({"time": START + 60, "result": "launched", "attempt": "outside-limit"})
        self.watch("claude-aws", START + 61)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), key)

    def test_a_stale_view_keeps_the_sent_aws_daily_limit_notice(self) -> None:
        limit = placement.TemporaryExclusion("daily_limit")
        self.publish_view((START,), eligibility=limit, fresh_until=START + 1)
        self.watch("claude-aws", START)
        notice = self.paths.state / "claude-aws-daily-limit.json"
        saved = notice.read_bytes()
        self.watch("claude-aws", START + 2)
        self.assertEqual(notice.read_bytes() if notice.exists() else b"", saved)
        self.publish_view((START,), eligibility=limit)
        self.watch("claude-aws", START + 3)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])

    def test_a_running_aws_gate_a_fixed_exclusion_or_a_stale_view_sends_nothing(self) -> None:
        notice = self.notice("claude-aws")
        for name, publish in (("running", lambda: self.publish_view((START,), ("claude-aws",))),
                              ("fixed", lambda: self.publish_view((START,), eligibility=placement.FixedExclusion("x"))),
                              ("stale", lambda: self.publish_view((START,), fresh_until=START))):
            with self.subTest(case=name):
                publish()
                self.watch("claude-aws", START + notice)
                self.assertEqual(self.commands, [])

    def write_launches(self, *rows: dict[str, object]) -> None:
        log = target_config.ssh_target_state_directory("aws") / "cloud-gate-launches.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as stream:
            _ = stream.write("".join(json.dumps(row) + "\n" for row in rows))

    def test_a_refused_cloud_gate_credential_makes_the_gpu_route_unusable(self) -> None:
        """The newest refusal decides, and the outage starts at the first refusal of the current run."""
        refused = {"result": "refused", "error_code": "AuthFailure"}
        self.write_launches({"time": START - 10 * HOUR, "result": "launched"}, {"time": START - 9 * HOUR, **refused},
                            {"time": START - 8 * HOUR, "result": "launched"}, {"time": START - 2 * HOUR, **refused},
                            {"time": START, "result": "finished"}, {"time": START, **refused})
        self.assertEqual(machine_watch.refused_credential(), machine_watch.Outage(
            machine_watch.Unusable("AWS could not authenticate the launch credentials."), START - 2 * HOUR))
        self.write_launches({"time": START + 60, "result": "launched"})
        self.assertIs(machine_watch.refused_credential(), machine_watch.USABLE)

    def test_an_unchanged_journal_reuses_the_saved_evidence(self) -> None:
        """A pass reads no journal or index byte when the journal has not changed since the saved read."""
        from scripts.aws_target import ledger

        refused = {"result": "refused", "error_code": "AuthFailure"}
        self.write_launches({"time": START - 10 * HOUR, "result": "launched"}, {"time": START - 2 * HOUR, **refused})
        log = target_config.ssh_target_state_directory("aws") / "cloud-gate-launches.jsonl"
        os.utime(log, (START - 60, START - 60))
        outage = machine_watch.Outage(machine_watch.Unusable("AWS could not authenticate the launch credentials."),
                                      START - 2 * HOUR)
        self.assertEqual(machine_watch.refused_credential(), outage)
        with mock.patch.object(ledger, "GateSpendingReader", side_effect=AssertionError("journal read")):
            self.assertEqual(machine_watch.refused_credential(), outage)
        self.write_launches({"time": START + 60, "result": "launched"})
        self.assertIs(machine_watch.refused_credential(), machine_watch.USABLE)

    def test_a_capacity_refusal_does_not_end_a_credential_refusal_run(self) -> None:
        """The watch reads the run as the AWS page does: a capacity refusal is part of the run."""
        refused = {"result": "refused", "error_code": "AuthFailure"}
        self.write_launches({"time": START - 10 * HOUR, "result": "launched"}, {"time": START - 3 * HOUR, **refused},
                            {"time": START - 2 * HOUR, "result": "refused", "error_code": "InsufficientInstanceCapacity"},
                            {"time": START, **refused})
        self.assertEqual(machine_watch.refused_credential(), machine_watch.Outage(
            machine_watch.Unusable("AWS could not authenticate the launch credentials."), START - 3 * HOUR))

    def test_a_fallback_counts_only_when_no_row_before_the_newest_launch_requested_its_attempt(self) -> None:
        """The watch reads from the newest good launch on, but a request row before it still names its attempt."""
        refused = {"result": "fallback", "error_code": "AuthFailure"}
        self.write_launches({"time": START - 3 * HOUR, "result": "refused", "attempt": "a", "error_code": "AuthFailure"},
                            {"time": START - 2 * HOUR, "result": "launched", "attempt": "b"},
                            {"time": START - HOUR, "attempt": "a", **refused})
        self.assertIs(machine_watch.refused_credential(), machine_watch.USABLE)
        self.write_launches({"time": START, "attempt": "c", **refused})
        self.assertEqual(machine_watch.refused_credential(), machine_watch.Outage(
            machine_watch.Unusable("AWS could not authenticate the launch credentials."), START))

    def test_an_old_credential_refusal_sends_at_the_first_pass(self) -> None:
        notice = self.notice("hana-gpu")
        self.write_launches({"time": START - notice, "result": "refused", "error_code": "AuthFailure"})
        self.watch("hana-gpu", START)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.write_launches({"time": START + 60, "result": "refused", "error_code": "AuthFailure"})
        self.watch("hana-gpu", START + 120)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), f"machine-watch-hana-gpu-{int(START - notice)}")
        self.assertIn("AWS could not authenticate the launch credentials.", self.texts[-1])

    def test_a_change_of_notice_kind_starts_a_new_outage(self) -> None:
        """mac-linux goes from no answer (push) to waiting steps (message) and back; each kind sends once."""
        notice = self.notice("mac-linux")
        self.make_unusable("mac-linux")
        offload.write_backoff(START + notice + 1, "mac-linux", strict=True)
        os.utime(eligibility.backoff_path("mac-linux"), (START, START))
        self.step("waiting", step_record.StepState.WAITING_SSH, ("mac-linux",), selected="mac-linux")
        for now in (START, START + notice):
            self.watch("mac-linux", now)
        self.assertEqual(self.receivers(), ["nate"])
        answered = START + notice + 60
        offload.record_reachable("mac-linux", probe_started_ns=int(answered * 1_000_000_000))
        self.ssh_state = targets.Free()
        self.watch("mac-linux", answered)
        self.assertTrue(machine_watch.cleared("mac-linux", START))
        for now in (answered + notice - 1, answered + notice, answered + notice + 60):
            self.watch("mac-linux", now)
        self.assertEqual(self.receivers(), ["nate", OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), f"machine-watch-mac-linux-{int(answered)}")
        self.make_unusable("mac-linux")
        lost = answered + 2 * notice
        offload.write_backoff(lost + notice + 60, "mac-linux", strict=True)
        for now in (lost, lost + notice, lost + notice + 60):
            self.watch("mac-linux", now)
        self.assertEqual(self.receivers(), ["nate", OUTAGE_ADDRESS, "nate"])
        self.assertEqual(self.option("--key"), f"machine-watch-mac-linux-{int(lost)}")
        self.assertFalse(machine_watch.cleared("mac-linux", lost))

    def test_a_change_of_notice_kind_on_the_mac_starts_a_new_outage(self) -> None:
        notice = self.notice("mac")
        self.mac_pass(START + notice)
        self.assertEqual(self.receivers(), ["nate"])
        free = START + notice + 60
        for now in (free, free + notice - 1, free + notice, free + notice + 60):
            self.mac_pass(now, "idle", "free", 3)
        self.assertEqual(self.receivers(), ["nate", OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), f"machine-watch-mac-{int(free)}")
        self.mac_pass(free + notice + 120)
        self.assertEqual(self.receivers(), ["nate", OUTAGE_ADDRESS, "nate"])

    def test_a_second_mac_that_is_away_sends_nothing(self) -> None:
        """List 2782: another Mac leaves and returns at any time. Waiting steps count only while it answers."""
        second = target_config.SshTarget("second", "macos", self.root / "config/mac_test.conf")
        settings = conf.read("build_targets")
        notice = machine_watch.notice_seconds("second", settings)
        self.write_alert(START, "unreachable", "", 2)
        self.ssh_state = targets.Unreachable("failed probe")
        self.step("waiting", step_record.StepState.WAITING_MAC, ("second",))
        for now in (START, START + notice, START + 2 * notice):
            machine_watch.watch_machine(second, self.paths, now, settings)
        self.assertEqual(self.commands, [])
        self.ssh_state = targets.Free()
        for now in (START + 3 * notice, START + 4 * notice):
            machine_watch.watch_machine(second, self.paths, now, settings)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])

    def test_a_disk_exclusion_with_waiting_steps_is_one_outage(self) -> None:
        """A free, disk and free Mac with waiting steps is one outage and sends one message."""
        notice = self.notice("mac")
        for now, cause in ((START, "free"), (START + 60, "disk"), (START + 120, "free"),
                           (START + notice, "disk"), (START + notice + 60, "free")):
            self.mac_pass(now, "idle", cause, 3)
        self.assertEqual(self.receivers(), [OUTAGE_ADDRESS])
        self.assertEqual(self.option("--key"), f"machine-watch-mac-{int(START)}")

    def test_each_wait_state_counts_only_for_the_machine_it_waits_for(self) -> None:
        states = step_record.StepState
        for state, selected, counted in ((states.WAITING_HOLD, "", {"natedev"}),
                                         (states.WAITING_MAC, "", {"mac"}),
                                         (states.WAITING_SSH, "mac-linux", {"mac-linux"}),
                                         (states.WAITING_SSH, "", set[str]())):
            with self.subTest(state=state, selected=selected):
                self.step("waiting", state, ("natedev", "mac", "mac-linux", "hana-gpu"), selected=selected)
                self.assertEqual({name for name in ("natedev", "mac", "mac-linux", "hana-gpu")
                                  if machine_watch.waiting_steps(self.step_target(name))}, counted)

    def test_a_natedev_hold_in_force_does_not_stop_the_notice(self) -> None:
        # A hold stops work, not messages: with the switch on, an outage is an error (List 2531).
        holds = self.root / "holds"
        holds.mkdir()
        _ = (holds / "nate").write_text("2026-11-23T00:00:00Z kernel update\n")
        self.assertFalse(mac_test.machine_switched_off("natedev"))
        self.step("waiting", step_record.StepState.WAITING_HOLD, ("natedev",))
        for now in (START, START + 2 * HOUR):
            self.watch("natedev", now)
        self.assertNotEqual(self.commands, [])
        self.assertTrue((self.paths.state / "natedev.json").exists())

    def test_a_lost_outage_ends_the_push_and_a_live_one_keeps_it(self) -> None:
        notice = self.notice("mac-linux")
        path = self.paths.state / "mac-linux.json"
        clear_args = ["cleared", "--machine", "mac-linux", "--since", str(START)]
        after_retry = START + notice + 60
        read_settings = mac_linux.read_settings
        guest = read_settings(conf.read("build_targets"))

        def read_probe_settings(settings: conf.ConfigRead) -> mac_linux.GuestSettings:
            nonlocal probe_time
            guest_settings = read_settings(settings)
            if case == "idle view expires before probe":
                probe_time += 10
            return guest_settings

        def ssh_answer(command: Sequence[str], timeout: float, environment: Mapping[str, str]
                       ) -> subprocess.CompletedProcess[str]:
            del environment
            if case == "slow answer":
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, "mac-linux guest shell answered\n", "")

        def read_target(target: target_config.SshTarget) -> targets.TargetState:
            return targets.ssh_target_snapshot(target).states[0]

        probe_calls: list[Sequence[str]] = []

        def publish_queue(fresh_until: float, *, guest_running: bool = False) -> None:
            inputs = admission_records.QueueInputs([], (), (), admission_records.HostMemory(30 << 30, 60 << 30),
                admission_records.NoPressureHold(), admission_records.ReadyToStart(), after_retry - 60)
            reading = memory_admit.queue_read_from(inputs, admission_policy_fixture())
            if guest_running:
                running = admission_records.RunningStep("", "fixture", "test", str(self.root), 0,
                    admission_records.MeasuredMemory(0), pid=os.getpid(), assignment_target="mac-linux")
                reading = replace(reading, view=replace(reading.view, running=(running,)))
            directory = self.root / "buildlog" / "admission"
            directory.mkdir(parents=True, exist_ok=True)
            reply = admission_protocol.encode_reply(admission_protocol.ViewReply(reading)).encode()
            queue_snapshot.write_view_snapshot(directory, inputs.now, fresh_until, reply)

        def run(command: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "ssh":
                return self.fake_run(list(command), **options)
            probe_calls.append(command)
            if case == "watch probe" and len(probe_calls) == 2:
                return subprocess.CompletedProcess(command, 0, "mac-linux guest shell answered\n", "")
            raise subprocess.TimeoutExpired(command, mac_linux.GUEST_REF_TIMEOUT_SECONDS)

        for index, case in enumerate(("expired backoff", "authenticated answer", "slow answer", "deleted backoff",
                                      "answer then failure", "late answer with newer failure",
                                      "late answer after backoff deletion", "unavailable queue view",
                                      "expired running queue view", "idle view expires before probe", "watch probe")):
            with (self.subTest(case=case),
                  mock.patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(self.root / f"targets-{index}")}),
                  mock.patch.object(subprocess, "run", side_effect=run),
                  mock.patch.object(targets, "ssh_target_state", side_effect=read_target)):
                path.unlink(missing_ok=True)
                self.commands.clear()
                probe_calls.clear()
                offload.write_backoff(after_retry - 1, "mac-linux", strict=True)
                backoff = eligibility.backoff_path("mac-linux")
                os.utime(backoff, (START, START))
                with mock.patch.object(targets, "utc_now", return_value=datetime.fromtimestamp(START, timezone.utc)):
                    self.watch("mac-linux", START)
                    self.watch("mac-linux", START + notice)
                self.assertEqual(len(self.commands), 1)
                self.assertFalse(machine_watch.cleared("mac-linux", START))
                self.assertTrue(machine_watch.cleared("mac-linux", START - 60))
                saved = machine_watch.read_notice(path)
                if case == "slow answer":
                    with self.assertRaises(subprocess.TimeoutExpired):
                        _ = mac_linux.read_guest_main(guest, runner=ssh_answer)
                elif case in ("authenticated answer", "answer then failure"):
                    with mock.patch.object(offload, "probe_start_ns", return_value=int((after_retry - 0.5) * 1_000_000_000)):
                        _ = mac_linux.read_guest_main(guest, runner=ssh_answer)
                    if case == "answer then failure":
                        offload.write_backoff(after_retry + notice + 1, "mac-linux", strict=True)
                    self.assertTrue(machine_watch.cleared("mac-linux", START))
                elif case == "deleted backoff":
                    backoff.unlink()
                    self.assertFalse(machine_watch.cleared("mac-linux", START))
                elif case.startswith("late answer"):
                    if case == "late answer after backoff deletion":
                        backoff.unlink()
                    with mock.patch.object(time, "time", return_value=after_retry - 0.5):
                        offload.record_reachable("mac-linux", probe_started_ns=int((START - 1) * 1_000_000_000))
                    self.assertFalse(machine_watch.cleared("mac-linux", START))
                elif case == "watch probe":
                    publish_queue(after_retry + 120)
                    with mock.patch.object(time, "time", return_value=START + notice + 1):
                        self.watch("mac-linux", START + notice + 1)
                    self.assertEqual(probe_calls, [])
                    backoff.unlink()
                elif case in ("unavailable queue view", "expired running queue view"):
                    if case == "expired running queue view":
                        publish_queue(after_retry - 1, guest_running=True)
                    backoff.unlink()
                elif case == "idle view expires before probe":
                    publish_queue(after_retry + 5)
                    backoff.unlink()
                probe_time = after_retry
                with (mock.patch.object(targets, "utc_now", return_value=datetime.fromtimestamp(after_retry, timezone.utc)),
                      mock.patch.object(mac_linux, "read_settings", read_probe_settings),
                      mock.patch.object(time, "time", lambda: probe_time)):
                    self.watch("mac-linux", after_retry)
                if case == "authenticated answer":
                    self.assertTrue(machine_watch.cleared("mac-linux", START))
                    self.assertEqual(machine_watch.main(clear_args), 0)
                    self.assertIs(machine_watch.read_notice(path), machine_watch.NO_SAVED_NOTICE)
                elif case == "answer then failure":
                    self.assertEqual(machine_watch.read_notice(path),
                                     machine_watch.SavedNotice(since=after_retry, sent=False,
                                                               kind=machine_watch.NoticeKind.PUSH))
                    self.assertEqual(self.receivers(), ["nate"])
                    self.assertEqual(machine_watch.main(clear_args), 0)
                    self.assertFalse(machine_watch.cleared("mac-linux", after_retry))
                    next_notice = after_retry + notice
                    with mock.patch.object(targets, "utc_now",
                                           return_value=datetime.fromtimestamp(next_notice, timezone.utc)):
                        self.watch("mac-linux", next_notice)
                    self.assertEqual(self.receivers(), ["nate", "nate"])
                    self.assertEqual(self.option("--key"), f"machine-watch-mac-linux-{int(after_retry)}")
                elif case == "watch probe":
                    self.assertEqual(len(probe_calls), 1)
                    self.assertFalse(machine_watch.cleared("mac-linux", START))
                    with mock.patch.object(time, "time", return_value=after_retry + 60):
                        self.watch("mac-linux", after_retry + 60)
                    self.assertEqual(len(probe_calls), 2)
                    self.assertTrue(machine_watch.cleared("mac-linux", START))
                    with mock.patch.object(time, "time", return_value=after_retry + 120):
                        self.watch("mac-linux", after_retry + 120)
                    self.assertEqual(len(probe_calls), 2)
                else:
                    self.assertEqual((machine_watch.read_notice(path), machine_watch.main(clear_args)), (saved, 1))
                    if case in ("unavailable queue view", "expired running queue view"):
                        self.assertEqual(probe_calls, [])
                    elif case == "idle view expires before probe":
                        self.assertEqual(len(probe_calls), 0)

    def idle_block(self, reason: str, showrunner: mac_test.Showrunner, start: float = START) -> None:
        since = datetime.fromtimestamp(start, timezone.utc)
        mac_test.write_block(self.root / "mac-state/block.json", mac_test.ActiveMacBlock(
            "research", reason, since, since + timedelta(hours=4), mac_test.RecordedSession("research", "research"),
            showrunner, "off_before", mac_test.FREE_MESSAGE_NOT_NEEDED))

    def test_an_idle_unit_block_messages_the_duty_holder_and_the_block_holder_showrunner_once(self) -> None:
        notice = self.notice("mac")
        self.idle_block("P15 F11 L0 run", mac_test.NamedShowrunner("builds"))
        for now in (START + 60, START + notice - 1):
            self.mac_pass(now, "idle", "blocked", 0)
        self.assertEqual(self.commands, [])
        for now in (START + notice, START + notice + 60):
            self.mac_pass(now, "idle", "blocked", 0)
        self.assertEqual(self.receivers(), [QUEUE_ADDRESS, "builds"])
        self.assertEqual({self.option("--key", index) for index in (0, 1)},
                         {f"machine-watch-mac-block-{int(START)}"})
        self.assertIn(f"research has blocked the Mac for {int(notice // 60)} min", self.texts[0])

    def test_an_idle_block_counts_from_the_later_of_the_idle_start_and_the_block_start(self) -> None:
        notice = self.notice("mac")
        placed = START + 300
        self.idle_block("P15 F11 L0 run", mac_test.NamedShowrunner("builds"), placed)
        self.mac_pass(START + notice, "idle", "blocked", 0)
        self.assertEqual(self.commands, [])
        self.mac_pass(placed + notice, "idle", "blocked", 0)
        self.assertEqual(self.receivers(), [QUEUE_ADDRESS, "builds"])
        self.assertEqual(self.option("--key"), f"machine-watch-mac-block-{int(placed)}")

    def test_a_missing_mac_reading_restarts_only_unsent_idle_notices(self) -> None:
        notice = self.notice("mac")
        alert = self.paths.mac.state / "alert.json"
        block = self.paths.mac.mac_state / "block.json"
        block_notice = self.paths.state / "mac-block.json"
        for cause, state, bad_block in (
                ("free", "unreadable", False), ("free", "unreachable", False),
                ("blocked", "unreadable", False), ("blocked", "unreachable", False),
                ("blocked", "unreadable", True)):
            receivers = [OUTAGE_ADDRESS] if cause == "free" else [QUEUE_ADDRESS, "builds"]
            for sent in (False, True):
                with self.subTest(cause=cause, state=state, bad_block=bad_block, sent=sent):
                    if cause == "blocked":
                        self.idle_block("P15 F11 L0 run", mac_test.NamedShowrunner("builds"))
                    self.mac_pass(START, "busy", "", 0)
                    self.commands.clear()
                    self.mac_pass(START, "idle", cause, 3)
                    if sent:
                        self.mac_pass(START + notice, "idle", cause, 3)
                    before = receivers if sent else []
                    self.assertEqual(self.receivers(), before)
                    if bad_block:
                        _ = block.write_text("{")
                    idle = mac_idle.read_record(alert)
                    lost = START + (notice if sent else 0) + 60
                    for now in (lost, lost + HOUR):
                        self.write_alert(now, state, "", 0, lost)
                        mac_idle.write_record(alert, {**mac_idle.read_record(alert), "continuing_outage": idle})
                        self.watch("mac", now)
                    if bad_block:
                        self.idle_block("P15 F11 L0 run", mac_test.NamedShowrunner("builds"))
                        if sent:
                            self.assertEqual(mac_idle.read_record(block_notice)["since"], START)
                    recovered = lost + HOUR + 60
                    start = lost + HOUR if cause == "blocked" else recovered
                    for now in (recovered, start + notice - 1):
                        self.mac_pass(now, "idle", cause, 3)
                    self.assertEqual(self.receivers(), before)
                    if sent and cause == "free":
                        self.assertEqual(machine_watch.read_notice(self.paths.state / "mac.json"),
                                         machine_watch.SavedNotice(since=START, sent=True,
                                                                   kind=machine_watch.NoticeKind.MESSAGE))
                    self.mac_pass(start + notice, "idle", cause, 3)
                    self.assertEqual(self.receivers(), receivers)
                    if cause == "free":
                        self.assertEqual(self.option("--key"), f"machine-watch-mac-{int(START if sent else start)}")

    def test_a_new_idle_block_sends_again(self) -> None:
        notice = self.notice("mac")
        self.idle_block("P15 F11 L0 run", mac_test.NamedShowrunner("builds"))
        self.mac_pass(START + notice, "idle", "blocked", 0)
        renewed = START + 2 * notice
        self.idle_block("P16 F2 L0 run", mac_test.NamedShowrunner("builds"), renewed)
        for now in (renewed + notice - 1, renewed + notice, renewed + notice + 60):
            self.mac_pass(now, "idle", "blocked", 0)
        self.assertEqual(self.receivers(), [QUEUE_ADDRESS, "builds", QUEUE_ADDRESS, "builds"])
        self.assertEqual(self.option("--key"), f"machine-watch-mac-block-{int(renewed)}")

    def test_a_partial_block_send_retries_only_the_failed_receiver(self) -> None:
        notice = self.notice("mac")
        self.idle_block("P15 F11 L0 run", mac_test.NamedShowrunner("builds"))
        self.refused = {"builds"}
        with redirect_stderr(io.StringIO()):
            self.mac_pass(START + notice, "idle", "blocked", 0)
        self.refused = set()
        for now in (START + notice + 60, START + notice + 120):
            self.mac_pass(now, "idle", "blocked", 0)
        self.assertEqual(self.receivers(), [QUEUE_ADDRESS, "builds", "builds"])

    def test_a_failed_block_check_does_not_stop_the_mac_push(self) -> None:
        notice = self.notice("mac")
        with mock.patch.object(machine_watch, "watch_idle_block", side_effect=OSError("fixture")), \
             redirect_stderr(io.StringIO()) as errors:
            self.mac_pass(START + notice)
        self.assertIn("mac block check failed: fixture", errors.getvalue())
        self.assertEqual(self.receivers(), ["nate"])

    def test_an_idle_block_finds_the_showrunner_through_the_holder_labels(self) -> None:
        notice = self.notice("mac")
        from scripts.message.unit_labels import UnitLabels

        self.idle_block("P15 F11 L0 run", mac_test.NO_SHOWRUNNER)
        with mock.patch.object(mac_idle, "unit_labels_for",
                               return_value={"research": UnitLabels("research", showrunner="sdlc")}):
            self.mac_pass(START + notice, "idle", "blocked", 0)
        self.assertEqual(self.receivers(), [QUEUE_ADDRESS, "sdlc"])

    def test_a_block_that_nate_ordered_sends_no_message(self) -> None:
        notice = self.notice("mac")
        for reason, offload in (("nate closes the Mac", "on"), ("P15 F11 L0 run", "off")):
            with self.subTest(reason=reason, offload=offload):
                _ = write_config_fixture(self.root / "config/build_targets.conf", f"enabled.mac={offload}\n")
                self.idle_block(reason, mac_test.NamedShowrunner("builds"))
                for now in (START + notice, START + 2 * notice):
                    self.mac_pass(now, "idle", "blocked", 0)
                self.assertEqual(self.commands, [])

    def test_a_failed_machine_check_does_not_stop_the_other_machines(self) -> None:
        self.make_unusable("mac-linux")
        broken = [machine_watch.Outage(machine_watch.Unusable("x"), machine_watch.FIRST_SEEN), OSError("fixture"),
                  machine_watch.Outage(machine_watch.Unusable("y"), machine_watch.FIRST_SEEN)]
        # The Mac has its own reading, so the three results go to mac-linux, natedev and hana-gpu.
        self.assertEqual([target.name for target in machine_watch.machines() if target.name != "mac"],
                         ["mac-linux", "natedev", "hana-gpu"])
        with mock.patch.object(machine_watch, "unusable", side_effect=broken), \
             mock.patch.object(mac_idle, "watch_once"), redirect_stderr(io.StringIO()) as errors:
            machine_watch.watch_once(self.paths, START)
        self.assertIn("natedev check failed: fixture", errors.getvalue())
        saved = sorted(path.stem for path in self.paths.state.glob("*.json"))
        self.assertEqual(saved, ["hana-gpu", "mac-linux"])

    def test_cost_read_watch_reports_invalid_status(self) -> None:
        directory = target_config.ssh_target_state_directory("aws")
        with (mock.patch.object(machine_watch, "watch_machine"), mock.patch.object(mac_idle, "watch_once"),
              mock.patch.object(launch_watch, "start", side_effect=(None, None, OSError("fixture"))) as start,
              redirect_stderr(io.StringIO()) as errors):
            machine_watch.watch_once(self.paths, START)
            self.assertEqual(errors.getvalue(), "")
            directory.mkdir(parents=True, exist_ok=True)
            _ = (directory / "cost-ledger.json").write_text("damaged ledger\n")
            machine_watch.watch_once(self.paths, START)
            self.assertEqual(errors.getvalue(), "")
            _ = (directory / "cost-read-status.json").write_text('{"last_attempt_at":false}\n')
            machine_watch.watch_once(self.paths, START)
        self.assertEqual(start.call_args_list, [mock.call(directory)] * 3)
        self.assertIn("AWS launch watch failed: fixture", errors.getvalue())
        self.assertIn("AWS cost read check failed: cost read status is unavailable: last_attempt_at", errors.getvalue())
        self.assertEqual(self.commands, [])

    def test_minute_sample_runs_the_watch_on_natedev(self) -> None:
        _ = write_config_fixture(self.root / "config/build_admission.conf")
        with mock.patch.object(sample, "sample", return_value=sample.SampleTaken(1000, "natedev")), \
             mock.patch.object(machine_watch, "watch_once") as watch, \
             mock.patch.object(machine_facts, "sample_once") as facts:
            self.assertEqual(cli.main(["sample"]), 0)
        watch.assert_called_once()
        self.assertEqual(cast(float, watch.call_args.args[1]), 1000)
        facts.assert_called_once_with(machine_facts.state_path(), 1000)

    def test_the_saved_alert_must_be_fresh(self) -> None:
        self.write_alert(START, "unreachable", "", 2)
        stale = START + mac_idle_alert.read_idle_config().stale_seconds + 1
        self.assertIsInstance(machine_watch.mac_reading(self.paths, stale), machine_watch.NoChange)
        self.assertIsInstance(machine_watch.mac_reading(self.paths, START), machine_watch.Outage)


@final
class ScalerReadingImportTests(unittest.TestCase):
    def test_scaler_reading_does_not_import_the_memory_feed(self) -> None:
        """A sample pass reads the queue view without the memory page modules (L2734)."""
        scripts = Path(machine_watch.__file__).resolve().parents[1]
        command = (
            "import sys; from scripts.buildlog import machine_watch; "
            "reading = machine_watch.scaler_reading(None, 0.0); "  # The read fails before the target is used.
            "assert reading is machine_watch.NO_CHANGE, reading; "
            "assert 'scripts.build_queue.memory_feed' not in sys.modules, 'scaler reading imported memory_feed'"
        )
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([str(scripts / "lib/py"), "-c", command], cwd=scripts.parent,
                                    env={**os.environ, "BUILDLOG_DIR": folder}, capture_output=True, text=True,
                                    check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    _ = unittest.main()
