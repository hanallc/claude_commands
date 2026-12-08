"""Codex zero-usage, paid-credit and queued-move episodes."""

from __future__ import annotations

from scripts.production.staff_test_support import fixture_member, fixture_session, foreign_hostname

import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import unittest
from contextlib import ExitStack, nullcontext, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.lib import conf, file_lock
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.process_stop import ProcessLifetime
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import codex_hard_stop, staff
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process

from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert, quota_state
from scripts.notify.push_texts import RenderedPush, catalog, render, render_entry
from scripts.whoami import agent_accounts
from scripts.whoami.agent_accounts import ClaudeAccountsInUse, Quota
from scripts.whoami import usage_store
from scripts.accounts import accounts, moves, next_moves, refusals, role_map
from scripts.notify.user_action import ActionRequired, NoActionRequired

from scripts.whoami.quota_alert_test_support import REGISTRY

def setUpModule() -> None:
    support.setUpModule()
    unittest.enterModuleContext(foreign_hostname())


class WorkersFamilyPolicyTests(unittest.TestCase):
    def test_empty_codex_pool_uses_accounts_setting_and_preserves_test_isolation(self) -> None:
        cases = (("absent", False), ("off", False), ("on", False), ("on", True))
        for setting, marked in cases:
            with self.subTest(setting=setting, marked=marked), ExitStack() as scope:
                case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                _ = scope.enter_context(mock.patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST))
                live = fixture_member("showrunner", name="live-quota-runner")
                if setting in ("on", "off"):
                    support.set_workers_move_to_claude(setting)
                else:
                    configuration = conf.path("accounts")
                    index, _value = conf.effective_line(configuration, "codex_workers.move_to_claude")
                    lines = configuration.read_text().splitlines(keepends=True)
                    self.assertEqual(lines[index - 1], "# one of: on, off\n")
                    del lines[index - 1:index + 1]
                    _ = configuration.write_text("".join(lines))
                self.assertEqual(quota_alert.workers_move_to_claude(), setting == "on")
                role = support.manual_role_name("runner") if marked else ""
                _ = cast(object, scope.enter_context(mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": role})))
                self.assertEqual(quota_alert.quota_test_role(), role)
                case.select_units("claude3")
                _ = case.note(1, "off")
                models = conf.path("models")
                before = models.read_bytes()

                _ = case.alert()

                push, = case.zero_pushes()
                self.assertEqual(push.id, "quota.codex_workers_stay")
                with quota_alert.state_file() as state:
                    self.assertTrue(state.get("no_worker_mode", False))
                    saved = state.get("codex_zero", {})["codex1"]["notice"]
                routed = [entry for entry in moves.read_journal() if entry["kind"] == "routed to claude"]
                if setting != "on" or marked:
                    self.assertEqual(models.read_bytes(), before)
                    self.assertEqual(routed, [])
                    self.assertEqual(saved["values"], {"account": "codex1", "wait_until":
                        (case.now + timedelta(days=2)).isoformat()})
                    self.assertEqual(push.values["outcome"], "Codex workers are paused.")
                else:
                    self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
                    self.assertEqual(len(routed), 1)
                    self.assertEqual(push.values, {"account": "codex1",
                        "outcome": "we're in self-actualize mode; worker work moves to claude3"})
                if marked:
                    test_runner = fixture_member("showrunner", name=role)
                    config = quota_alert.load_config()
                    config["always"] = [live.name, test_runner.name]
                    self.assertEqual(quota_alert.recipients(config), [str(test_runner.id)])
                    with quota_alert.state_file() as state:
                        state["no_worker_stop_at"] = (case.now - timedelta(days=1)).isoformat()
                    broadcast, stop = case.broadcasts.commands
                    self.assertIn("--here", broadcast)
                    self.assertTrue(any(arg.startswith(f"--unit={quota_alert.WORKER_STOP_UNIT}-test-") for arg in stop))
                    for command in (broadcast, stop):
                        self.assertIn(f"--setenv=HOME={case.root}", command)
                        self.assertIn(f"--setenv=CONF_DIR={conf.path('accounts').parent}", command)
                        self.assertIn(f"--setenv=QUOTA_TEST_ROLE={role}", command)

    def test_invalid_value_warns_and_keeps_default_without_recovery(self) -> None:
        with ExitStack() as scope:
            _ = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
            _ = write_config_fixture(conf.path("accounts"), "codex_workers.move_to_claude=invalid\n")
            with conf.diagnostics(report=False) as warnings:
                self.assertFalse(quota_alert.workers_move_to_claude())
            warning, = warnings
            self.assertIn("expected on or off", warning)

    def test_off_still_selects_another_codex_account_with_room(self) -> None:
        with ExitStack() as scope:
            case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
            support.set_workers_move_to_claude("off")
            _ = case.note(1, "off")
            registry = conf.path("models")
            before = registry.read_bytes()

            _ = case.alert(spare_left=50)

            case.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off",
                                              cause="credits off", worker_moves="detach")
            self.assertEqual(registry.read_bytes(), before)
            push, = case.zero_pushes()
            self.assertEqual(push.id, "quota.codex_workers_moved")

    def test_off_keeps_and_runs_a_queued_workers_move_to_claude(self) -> None:
        with ExitStack() as scope:
            case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
            _ = scope.enter_context(mock.patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST))
            _ = cast(object, scope.enter_context(mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": ""})))
            support.set_workers_move_to_claude("off")
            support.save_default_claude_workers_target(80, case.now)
            entry = next_moves.add_next_move("workers", 1, "claude")
            note = case.note(1, "off", left=2)

            self.assertTrue(quota_alert.workers_entry_pending())
            self.assertEqual(quota_alert.codex_next_move_push(note, now=case.now),
                             quota_alert.QuotaStatusNote("codex1", "what happens next is set up"))
            _ = quota_alert.run_workers_next_moves(case.readings(case.now, left=2), case.now)
            self.assertEqual(next_moves.read_next_moves(), (entry,))
            self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")

            _ = quota_alert.run_workers_next_moves(case.readings(case.now, left=1), case.now)

            self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
            self.assertEqual(next_moves.read_next_moves(), ())
            routed, = (row for row in moves.read_journal() if row["kind"] == "routed to claude")
            self.assertEqual(routed["why"], f"auto: {entry.id}")


class ManualQuotaNoticeTests(unittest.TestCase):
    def test_forecast_and_saved_retry_report_credits_and_codex_capacity(self) -> None:
        for host in ("natedev", "mac"):
            with self.subTest(host=host), ExitStack() as scope:
                case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                _ = scope.enter_context(mock.patch("socket.gethostname", return_value=host))
                _ = scope.enter_context(support.manual_quota_role(support.manual_role_name("unit")))
                _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
                case.history([(minute, 6370 - minute) for minute in range(0, 61, 10)])
                _ = case.alert()
                case.phone.reset_mock()
                case.phone.return_value = quota_alert.PushFailed("fixture phone offline")
                at = case.now + timedelta(hours=1)
                log = case.alert(at, balance="6310")
                fresh, = case.zero_pushes()
                entry = next(item for item in catalog() if item.id == "quota.codex_credits_forecast")
                run_out = at + timedelta(minutes=6310)
                expected_message = f"6,310 credits left; they run out about {run_out:%a %H:%M}."
                self.assertEqual(fresh, render_entry(entry, fresh.values))
                self.assertEqual((fresh.sender, fresh.title, fresh.body, fresh.action),
                                 ("quota_alert", "codex1 is running on paid credits", expected_message, NoActionRequired()))
                self.assertIn(expected_message, "\n".join(log))
                self.assertIn(fresh.values["destination"], "\n".join(log))
                reset = quota_alert.reset_display(refusals.KnownReset(case.now + timedelta(days=2)))
                self.assertIn(reset, fresh.values["destination"])
                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    self.assertEqual(episode.get("forecast_phone"), "due")
                    episode["forecast_notice"] = {"id": fresh.id, "values": {**fresh.values,
                        "destination": "When they run out, Codex work moves to Claude until the reset."}}
                case.phone.reset_mock()
                case.phone.return_value = quota_alert.PushSent()
                retry_log = case.alert(at + timedelta(minutes=2), balance="6310")
                retry, = case.zero_pushes()
                self.assertEqual(retry, fresh)
                self.assertIn("quota forecast_phone codex1 -> user: sent", retry_log)
                self.assertNotIn("claude", "\n".join([*log, *retry_log, *retry.values.values()]).lower())
                case.swap.assert_not_called()
                case.relay.assert_not_called()

    def test_credits_off_notices_ignore_unproved_work_on_first_delivery_and_timer_retry(self) -> None:
        outcomes = ("work moves to Claude", "we're in self-actualize mode; worker work moves to claude3")
        for saved_outcome in (None, *outcomes):
            with self.subTest(saved=saved_outcome), ExitStack() as scope:
                case = set_up_fixture(scope.callback, support.CodexZeroEpisodeFixture())
                role = support.manual_role_name("unit")
                _ = scope.enter_context(support.manual_quota_role(role))
                runner = fixture_member("showrunner", name=support.manual_role_name("runner"))
                unit = fixture_member("unit", name=role, parent=runner.id,
                    worktree=staff.PresentWorktree("natedev", case.root))
                with mock.patch.dict(os.environ):
                    fixture_session(str(unit.current_session), staff.CodexBackend(case.root / ".codex3"))
                case.select_units("claude3")
                _ = case.note(1, "off")
                reset = (case.now + timedelta(days=2)).isoformat()
                stamp = case.now.isoformat(timespec="seconds")
                receipt = {"source_account": "codex1", "weekly_reset": reset,
                    "assignment_id": f"{role}-other-assignment", "unit": role,
                    "native_session": str(unit.current_session), "native_account": "codex3"}
                saved: dict[str, object] = {"accepted_unit_work": [receipt]}
                if saved_outcome is not None:
                    saved["codex_zero"] = {"codex1": quota_alert.CodexZeroEpisode(since=stamp,
                        weekly_reset=reset, credits="off", phone="due", forecast_at=stamp,
                        notice={"id": "quota.codex_workers_stay", "values": {"account": "codex1", "outcome": saved_outcome}})}
                _ = quota_alert.STATE.write_text(json.dumps(saved))
                case.phone.return_value = quota_alert.PushFailed("fixture phone offline")

                log = case.alert()
                current, = case.zero_pushes()
                entry = next(item for item in catalog() if item.id == "quota.codex_workers_stay")
                self.assertEqual(current, render_entry(entry, current.values))
                self.assertTrue(current.values["outcome"].startswith("workers wait for Codex capacity")
                                or current.values["outcome"] == "Codex workers are paused.", current.values)
                self.assertIn(f"quota zero codex1: {current.title}", log)
                self.assertEqual(current.action, NoActionRequired())
                for unproved in ("claude3", "codex3", "accepted work"):
                    self.assertNotIn(unproved, current.title)

                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    self.assertEqual(episode["phone"], "due")
                    episode["notice"] = {"id": "quota.codex_workers_stay",
                                         "values": {"account": "codex1", "wait_until": reset}}

                saved = cast(dict[str, object], json.loads(quota_alert.STATE.read_text()))
                saved["accepted_unit_work"] = [receipt]
                _ = quota_alert.STATE.write_text(json.dumps(saved))
                retried = support.run_quota_entry(case, "natedev", "timer")
                self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
                self.assertIn(f"phone {current.id}: {current.title}", retried.stdout)
                self.assertIn("quota phone codex1 -> user: sent", retried.stdout)
                for unproved in ("claude3", "codex3", "accepted work"):
                    self.assertNotIn(unproved, retried.stdout)
                case.swap.assert_not_called()


class ManualQuotaRecoveryTests(support.CodexZeroEpisodeFixture):
    def test_mac_moves_workers_to_a_second_account_without_systemd(self) -> None:
        name = support.manual_role_name("worker")
        note = self.note(1, "off")
        selection = self.readings(self.now, spare_accounts=((2, 50, "0"),))
        owner = selection.selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        target = self.root / ".codex"
        report = next(reading.report for reading in selection.checked_homes if reading.home == target)
        choice = accounts.PickedAccount("codex2", target, 50, refusals.NoResetKnown())
        registry = conf.path("models")
        saved = registry.read_bytes()
        child_scope: list[tuple[str, str]] = []

        def record_child(_command: list[str], *, env: dict[str, str] | None = None, **_options: object) -> None:
            environment = os.environ if env is None else env
            child_scope.append((environment["HOME"], environment["QUOTA_TEST_ROLE"]))

        with (support.manual_quota_role(name),
              mock.patch("socket.gethostname", return_value="mac"),
              mock.patch.dict(os.environ),
              mock.patch.object(shutil, "which", return_value=None),
              mock.patch.object(accounts, "pick", return_value=choice),
              mock.patch.object(accounts, "_codex_live", return_value=report),
              mock.patch.object(accounts, "_launch_worker_moves", wraps=support.REAL_LAUNCH_WORKER_MOVES),
              mock.patch.object(subprocess, "Popen", side_effect=record_child) as launch):
            _ = os.environ.pop("SHUTDOWN_SYSTEMD_RUN", None)
            result = quota_alert.blocked([note], owner, self.now, selection=selection,
                window=refusals.KnownWindow("weekly"))
        launch.assert_called_once()
        request, = [move for move in moves.read_moves() if move["kind"] == "requested"]
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(Path(command[1]).name, "accounts.py")
        self.assertEqual(command[2:], ["move", "workers", "codex2", "--follow-role",
                                      "--why", request["why"], "--cause", "refusal"])
        self.assertIs(cast(object, launch.call_args.kwargs["start_new_session"]), True)
        self.assertEqual(child_scope, [(str(self.root), name)])
        self.assertEqual(self.broadcasts.commands, [])
        self.assertTrue(any(line.startswith("workers moved from codex1 to codex2:") for line in result.lines))
        self.assertEqual(accounts.role_account("workers"), accounts.CodexWorkersAccount("codex2", target))
        self.assertEqual(registry.read_bytes(), saved)

    def test_marked_refusal_timer_starts_only_private_commands(self) -> None:
        from scripts.accounts import refusal_watch
        from scripts.agents import stop_resume
        from scripts.herdr import turn_end
        from scripts.maintenance import agent_notes_job

        name = support.manual_role_name("worker")
        note = self.note(1, "off")
        selection = self.readings(self.now)
        owner = selection.selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)

        def report_refusal() -> list[str]:
            return quota_alert.blocked([note], owner, self.now, selection=selection,
                window=refusals.KnownWindow("weekly")).lines

        with (support.manual_quota_role(name),
              mock.patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(sys, "argv", ["agent_notes_job.py", "--part", "refusals"]),
              mock.patch.object(turn_end, "report_quota_refusals", side_effect=report_refusal) as stopped,
              mock.patch.object(refusal_watch, "run", return_value=[]) as general,
              mock.patch.object(stop_resume, "detached_moves", wraps=stop_resume.detached_moves) as detached,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(agent_notes_job.main(), 0)
        stopped.assert_called_once_with()
        general.assert_not_called()
        detached.assert_not_called()
        self.assertIn("quota refusal codex1 -> user: sent", output.getvalue())
        self.assertEqual(self.broadcasts.stops, [["worker_capacity.py", "stop"]])
        for command in self.broadcasts.commands:
            self.assertIn(f"--setenv=HOME={self.root}", command)
            self.assertIn(f"--setenv=QUOTA_TEST_ROLE={name}", command)

    def test_no_worker_mode_and_same_family_move_use_private_detached_commands(self) -> None:
        note = self.note(1, "off")
        role = support.manual_role_name("unit")
        registry = conf.path("models")
        before = (registry.read_bytes(), registry.stat().st_mtime_ns)
        scripts = Path(__file__).resolve().parents[1]
        scope_id = hashlib.sha256(os.fsencode(self.root)).hexdigest()[:12]
        systemd = str(self.root / "fixture-systemd-run")
        paths = {
            "HOME": str(self.root), "QUOTA_TEST_ROLE": role, "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CONFIG_HOME": str(self.root / "config"), "CONF_DIR": str(registry.parent),
            "STAFF_FILE": str(self.root / "staff.json"), "AGENT_NOTES_DIR": str(self.root),
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"), "CODEX_HOME": str(self.root / ".codex1"),
        }
        flags = [f"--setenv={key}={value}" for key, value in paths.items()]
        base = [systemd, "--user", "--collect", "--quiet", "--no-block", "--expand-environment=no"]
        working = f"--working-directory={scripts.parent}"
        python = str(scripts / "lib/py")

        with (support.manual_quota_role(role),
              mock.patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.dict(os.environ, {**paths, "SHUTDOWN_SYSTEMD_RUN": systemd}, clear=True)):
            readings = self.readings(self.now)
            owner = readings.selected_account
            assert isinstance(owner, agent_accounts.KnownCodexAccount)
            result = quota_alert.blocked([note], owner, self.now, selection=readings, window=refusals.KnownWindow("weekly"))
            self.assertIsInstance(result, quota_alert.RefusalRecordedAndRouted)
            with quota_alert.state_file() as state:
                self.assertTrue(state.get("no_worker_mode"))
            broadcast, stop = self.broadcasts.commands
            delivery = next(arg for arg in broadcast if arg.startswith("--setenv=BROADCAST_DELIVERY_ID="))
            self.assertRegex(delivery, r"^--setenv=BROADCAST_DELIVERY_ID=[0-9a-f]{32}$")
            message = quota_state.no_worker_notice()
            self.assertEqual(broadcast, [*base, working, *flags, delivery, "--", python,
                                        str(scripts / "production/broadcast.py"), "--here", "--from",
                                        quota_alert.NO_WORKER_MODE_SENDER, "--showrunners", message, "--units", message])
            self.assertEqual(stop, [*base, f"--unit={quota_alert.WORKER_STOP_UNIT}-test-{scope_id}",
                                    working, *flags, "--", python, str(scripts / "production/worker_capacity.py"), "stop"])
            _ = self.alert()
            with quota_alert.state_file() as state:
                self.assertEqual(state.get("codex_zero", {})["codex1"]["credits"], "off")
            self.broadcasts.commands.clear()
            recover_at = self.now + timedelta(minutes=2)
            readings = self.readings(recover_at, spare_left=50)
            spare = next(reading.report for reading in readings.checked_homes if reading.home == self.root / ".codex")
            with mock.patch.object(accounts, "_codex_live", return_value=spare):
                _ = self.alert(recover_at, spare_left=50)
            worker_move, = [command for command in self.broadcasts.commands if str(scripts / "accounts/accounts.py") in command]
            request, = [item for item in moves.read_moves() if item["kind"] == "requested"]
            self.assertEqual(worker_move, [*base, f"--unit=accounts-workers-move-test-{scope_id}", working, *flags,
                                          "--", python, str(scripts / "accounts/accounts.py"), "move", "workers",
                                          "codex2", "--follow-role", "--why", request["why"], "--cause", "refusal"])
            selected = accounts.role_account("workers")
            assert isinstance(selected, accounts.CodexWorkersAccount)
            self.assertEqual(selected.label, "codex2")

            self.broadcasts.commands.clear()
            _ = quota_alert.run_workers_next_moves(self.readings(recover_at, selected=2, left=50), recover_at)
            retry, = self.broadcasts.commands
            self.assertEqual(retry, [*worker_move[:-1], "auto"])

        self.swap.assert_not_called()
        self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns), before)

    def test_closed_legacy_fallback_with_credits_off_recovers_on_codex(self) -> None:
        _ = self.note(1, "off")
        readings = self.readings(self.now)
        owner = readings.selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        _ = support.seed_legacy_family_change(owner, self.now, "restoration")
        saved = cast(dict[str, object], json.loads(quota_alert.STATE.read_text()))
        stamp = self.now.isoformat(timespec="seconds")
        reset = (self.now + timedelta(days=2)).isoformat()
        saved["codex_zero"] = {"codex1": quota_alert.CodexZeroEpisode(since=stamp,
            weekly_reset=reset, credits="off", phone=stamp, forecast_at=stamp,
            notice={"id": "quota.codex_workers_stay", "values": {"account": "codex1", "outcome": "work moves to Claude"}})}
        _ = quota_alert.STATE.write_text(json.dumps(saved))
        registry = conf.path("models")
        before = registry.read_bytes(), registry.stat().st_mtime_ns

        with (mock.patch("socket.gethostname", return_value=role_map.ROLE_MAP_HOST),
              support.manual_quota_role(support.manual_role_name("unit"))):
            _ = self.alert()
            self.swap.assert_not_called()
            at = self.now + timedelta(minutes=2)
            readings = self.readings(at, spare_left=50)
            spare = next(reading.report for reading in readings.checked_homes if reading.home == self.root / ".codex")
            with mock.patch.object(accounts, "_codex_live", return_value=spare):
                _ = self.alert(at, spare_left=50)
            selected = accounts.role_account("workers")

        assert isinstance(selected, accounts.CodexWorkersAccount)
        self.assertEqual(selected.label, "codex2")
        self.swap.assert_not_called()
        self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns), before)


class CodexZeroEpisodeTests(support.CodexZeroEpisodeFixture):
    now: datetime

    def test_queued_claude_account_routes_workers_and_overrides_only_worker_launches(self) -> None:
        support.save_claude_move_target("claude4", 80, self.now)
        directory = accounts.account_dir("claude4")
        _ = next_moves.add_next_move("workers", 1, "claude4")
        _ = self.alert(left=1)
        self.swap.assert_not_called()
        self.assertEqual(next_moves.read_next_moves(), ())
        self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual(fallback.claude_account, next_moves.ClaudeWorkersTarget("claude4"))
        routed = [row for row in moves.read_journal() if row["kind"] == "routed to claude"]
        self.assertEqual(len(routed), 1)
        self.assertEqual(routed[0].get("claude_account"), "claude4")
        self.assertEqual(role_map.read_role_map().workers_claude, role_map.NamedWorkersClaudeAccount("claude4", self.now + timedelta(days=2)))
        # A caller with an invalid account must not replace the workers route.
        selected = accounts.account_for_unscoped_launch({"CLAUDE_CONFIG_DIR": str(self.root / ".claude99")}, workers=True)
        self.assertEqual(selected, accounts.NamedAccount("claude4", directory))
        with self.assertRaises(accounts.AccountsError):
            _ = accounts.account_for_unscoped_launch({"CLAUDE_CONFIG_DIR": str(self.root / ".claude99")})
        (directory / ".claude.json").unlink()
        self.assertEqual(accounts.account_for_unscoped_launch({}, workers=True),
                         accounts.NamedAccount("claude4", directory))

        # Recovery closes the shared route as well as the local fallback.
        with quota_alert.state_file() as state:
            back = quota_alert.switch_back(state, self.now + timedelta(days=8),
                self.readings(self.now + timedelta(days=8), left=100))
        self.assertIsInstance(back, quota_alert.SwitchBack)
        self.assertIsInstance(role_map.read_role_map().workers_claude, role_map.DefaultWorkersClaudeAccount)

    def test_failed_named_claude_switch_keeps_the_previous_workers_route(self) -> None:
        support.save_claude_move_target("claude4", 80, self.now)
        _ = next_moves.add_next_move("workers", 1, "claude4")
        with mock.patch.object(quota_alert, "edit_registry", return_value="fixture switch failed") as edit:
            _ = self.alert(left=1)
        edit.assert_called_once_with("agents_set_all_assignments", "claude",
                                     checked_rows=mock.ANY, checked_default_account="")
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        self.assertIsInstance(role_map.read_role_map().workers_claude, role_map.DefaultWorkersClaudeAccount)
        self.assertEqual(len(next_moves.read_next_moves()), 1)
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)

    def test_failed_route_rollback_keeps_both_errors_and_the_unseen_switch_notice(self) -> None:
        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        until = self.now + timedelta(days=2)
        note = self.note(1)
        original_write = role_map.write_role_map
        for failure in (role_map.RoleMapWriteRefused("fixture rollback refused"),
                        role_map.RoleMapUnavailable("fixture map unavailable"),
                        OSError("fixture disk full")):
            with self.subTest(failure=type(failure).__name__):
                original_write(role_map.WorkersClaudeRouteChange(
                    role_map.DEFAULT_WORKERS_CLAUDE_ACCOUNT, "reset the test route", self.now.isoformat()))

                def write_route(change: role_map.RoleMapChange | role_map.WorkersClaudeRouteChange) -> None:
                    if isinstance(change, role_map.WorkersClaudeRouteChange) and isinstance(
                            change.account, role_map.DefaultWorkersClaudeAccount):
                        raise failure
                    original_write(change)

                with quota_alert.state_file() as state:
                    state["episodes"][note.label] = {"since": self.now.isoformat(), "last": {}}
                    state["unseen"] = []
                    with (mock.patch.object(quota_alert, "edit_registry", return_value="fixture edit failed"),
                          mock.patch.object(role_map, "write_role_map", side_effect=write_route)):
                        result = quota_alert.switch_to_claude(state, note, self.now.isoformat(), owner,
                            hold=quota_alert.ScheduledMoveHold(until),
                            claude_account=next_moves.ClaudeWorkersTarget("claude4"))
                    assert isinstance(result, quota_alert.CodexWorkSwitchFailed)
                    self.assertIn("fixture edit failed", result.cause)
                    self.assertIn(f"route rollback failed: {failure}", result.cause)
                    self.assertEqual(state["episodes"][note.label].get("switch_failed"), result.cause)
                with quota_alert.state_file() as saved:
                    unseen = saved.get("unseen", [])
                    self.assertEqual(len(unseen), 1)
                    self.assertIn(result.cause, unseen[0])
                self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")

    def test_uncertain_registry_switch_keeps_the_named_route_until_the_weekly_reset(self) -> None:
        for failed_step in ("edit", "confirmation"):
            folder = self.root / f"{failed_step}-config"
            _ = shutil.copytree(conf.directory(), folder)
            with (self.subTest(failed_step=failed_step),
                  mock.patch.object(quota_alert, "STATE", self.root / f"{failed_step}-alerts.json"),
                  mock.patch.dict(os.environ, {"CONF_DIR": str(folder)})):
                _ = write_registry(conf.path("models"), base_text=REGISTRY)
                owner = self.readings(self.now).selected_account
                assert isinstance(owner, agent_accounts.KnownCodexAccount)
                until = self.now + timedelta(days=2)
                note = self.note(1)
                original_edit = quota_alert.edit_registry

                def edit_then_lose_confirmation(editor: str, *arguments: str) -> str | None:
                    result = original_edit(editor, *arguments)
                    if failed_step == "edit":
                        raise OSError("fixture edit reply lost")
                    return result

                original_read = quota_alert.registry_assignments
                with quota_alert.state_file() as state:
                    with (mock.patch.object(quota_alert, "edit_registry", side_effect=edit_then_lose_confirmation),
                          mock.patch.object(quota_alert, "registry_assignments", side_effect=[
                              original_read(), OSError("fixture confirmation failed")])):
                        result = quota_alert.switch_to_claude(state, note, self.now.isoformat(), owner,
                            hold=quota_alert.ScheduledMoveHold(until),
                            claude_account=next_moves.ClaudeWorkersTarget("claude4"))
                    self.assertIsInstance(result, quota_alert.CodexWorkSwitchFailed)
                    self.assertTrue(any("failed" in line for line in state.get("unseen", [])))
                self.assertEqual(original_read()["direct"], "claude")
                self.assertEqual(role_map.read_role_map().workers_claude,
                                 role_map.NamedWorkersClaudeAccount("claude4", until))

    def test_lost_quota_state_does_not_keep_the_named_workers_account_past_its_reset(self) -> None:
        for label in ("claude2", "claude4"):
            support.save_claude_move_target(label, 80, self.now)
        _ = next_moves.add_next_move("workers", 1, "claude4")
        _ = self.alert(left=1)
        caller = {"CLAUDE_CONFIG_DIR": str(accounts.account_dir("claude2"))}
        self.assertEqual(accounts.account_for_unscoped_launch(caller, workers=True),
                         accounts.NamedAccount("claude4", accounts.account_dir("claude4")))
        _ = quota_alert.STATE.write_text("invalid quota state")
        until = self.now + timedelta(days=2)
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)
            self.assertIsInstance(quota_alert.switch_back(state, until, self.readings(until, left=100)),
                                  quota_alert.NoCodexFallbackRestoration)
        with mock.patch.object(accounts, "datetime", wraps=datetime, now=mock.Mock(return_value=until)):
            self.assertEqual(accounts.account_for_unscoped_launch(caller, workers=True),
                             accounts.NamedAccount("claude2", accounts.account_dir("claude2")))

    def test_stale_workers_head_blocks_a_fresh_later_entry_and_notifies_once(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex3")
        later = next_moves.add_next_move("workers", 1, "codex2")
        with (mock.patch.object(quota_alert, "recipients", return_value=["director"]),
              mock.patch.object(accounts, "check_codex_target", wraps=accounts.check_codex_target) as check,
              redirect_stdout(io.StringIO()) as output):
            for minute in (0, 2):
                now = self.now + timedelta(minutes=minute)
                returned = quota_alert.run_workers_next_moves(self.stale_workers_target_readings(now), now)
                self.assertEqual(returned.workers, accounts.CodexWorkersAccount("codex1", self.root / ".codex1"))
        self.swap.assert_not_called()
        self.assertEqual([call.args[0] for call in check.call_args_list], ["codex3", "codex3"])
        self.assertEqual(next_moves.read_next_moves(), (head, later))
        self.assertEqual(moves.read_moves(), [])
        self.relay.assert_called_once()
        recipient, text, _ = cast(tuple[str, str, str | None], self.relay.call_args.args)
        self.assertEqual(recipient, "director")
        self.assertNotIn(head.id, text)
        for detail in ("workers 1", "codex3", "due", "no fresh reading",
                       (self.now - timedelta(minutes=11)).strftime("%H:%M")):
            self.assertIn(detail, text)
        self.assertIn(text, output.getvalue())
        self.phone.assert_not_called()

    def test_queued_workers_head_blocks_a_provider_refusal_fallback_swap(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex3")
        readings = self.readings(self.now, left=80)
        identity = readings.selected_account
        assert isinstance(identity, agent_accounts.KnownCodexAccount)
        with mock.patch.object(accounts, "pick", wraps=accounts.pick) as pick:
            _ = quota_alert.blocked([self.note(1, left=80)], identity, self.now,
                selection=readings, window=refusals.KnownWindow("weekly"))
        pick.assert_not_called()
        self.swap.assert_not_called()
        self.assertEqual(accounts.role_account("workers").label, "codex1")
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        waits = moves.read_moves()
        self.assertEqual([row["kind"] for row in waits], ["waited"])
        waited = waits[0]
        assert waited["kind"] == "waited"
        self.assertEqual((waited["window"], waited["subject"]), ("weekly", "workers"))
        self.assertIn(refusals.key("codex", identity.login), refusals.load())

    def test_queued_workers_head_blocks_a_credits_off_fallback_swap(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex3")
        notes = [self.note(1, "off"), self.note(2), self.note(3)]
        with (mock.patch.object(quota_alert, "recipients", return_value=["director"]),
              redirect_stdout(io.StringIO())):
            _ = quota_alert.alert(notes, self.now,
                selection=ClaudeAccountsInUse(agent_accounts.UnreadableIdentity(
                    self.root / ".claude", "fixture identity unavailable"), False, (), frozenset()),
                codex_readings=self.stale_workers_target_readings(self.now))
        self.swap.assert_not_called()
        self.assertEqual(accounts.role_account("workers").label, "codex1")
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        self.assertEqual(moves.read_moves(), [])

    def test_removing_a_queued_head_releases_the_still_zero_credits_off_fallback_once(self) -> None:
        _ = self.note(1, "off")
        head = next_moves.add_next_move("workers", 1, "codex1")
        _ = self.alert(spare_left=50)
        self.swap.assert_not_called()
        self.assertEqual(next_moves.read_next_moves(), (head,))
        next_moves.remove_next_move("workers", next_moves.GroupPosition(1))
        _ = self.alert(self.now + timedelta(minutes=2), spare_left=50)
        _ = self.alert(self.now + timedelta(minutes=4), spare_left=50)
        self.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        self.assertEqual(len([row for row in moves.read_moves() if row["kind"] == "requested"]), 1)

    def test_queued_zero_advice_stays_due_until_the_target_loses_capacity(self) -> None:
        _ = self.note(1, "off")
        head = next_moves.add_next_move("workers", 1, "codex2")

        def wait_for_move(readings: quota_alert.CodexAlertPassReadings, _now: datetime
                          ) -> quota_alert.WorkersNextMovePass:
            return quota_alert.WorkersNextMovePass(readings, moves.RecordedAutoEntries(frozenset()))

        with mock.patch.object(quota_alert, "_workers_next_move_pass", new=wait_for_move):
            _ = self.alert(spare_left=80)
            self.assertEqual(self.zero_pushes(), [])
            with quota_alert.state_file() as state:
                self.assertEqual(state.get("codex_zero", {})["codex1"]["phone"], "due")

            _ = self.alert(self.now + timedelta(minutes=1), spare_left=0)
            _ = self.alert(self.now + timedelta(minutes=2), spare_left=0)

        pushes = self.zero_pushes()
        self.assertEqual([push.id for push in pushes], ["quota.codex_workers_stay"])
        self.assertIn("codex2 has 0% left", pushes[0].message)
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.swap.assert_not_called()

    def test_workers_target_allowance_changes_below_the_same_threshold_send_one_notice(self) -> None:
        head = next_moves.add_next_move("workers", 20, "codex3")
        with mock.patch.object(quota_alert, "recipients", return_value=["director"]):
            for minute, left in ((0, 10), (2, 9)):
                now = self.now + timedelta(minutes=minute)
                readings = self.readings(now, left=1, spare_accounts=((3, left, "0"),))
                _ = quota_alert.run_workers_next_moves(readings, now)
        self.relay.assert_called_once()
        text = cast(str, self.relay.call_args.args[1])
        self.assertIn("10% left, at or below 20%", text)
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.swap.assert_not_called()
        self.phone.assert_not_called()

    def test_workers_successor_becomes_eligible_only_after_its_head_is_consumed(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex3")
        later = next_moves.add_next_move("workers", 80, "codex2")
        readings = self.readings(self.now, left=1,
            spare_accounts=((3, 50, "0"), (2, 90, "0")))
        with mock.patch.object(accounts, "check_codex_target", wraps=accounts.check_codex_target) as check:
            returned = quota_alert.run_workers_next_moves(readings, self.now)
            self.swap.assert_called_once_with("workers", "codex3", why=f"auto: {head.id}", cause="auto", worker_moves="detach",
                worker_move_journal=moves.read_moves())
            self.assertEqual(next_moves.read_next_moves(), (head, later))
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex3", "fixture move", self.now.isoformat()))
            _ = support.complete_worker_moves(returned, self.now)
            self.assertEqual(next_moves.read_next_moves(), (later,))
            self.assertEqual([call.args[0] for call in check.call_args_list], ["codex3"])
            self.assertEqual(returned.workers, accounts.CodexWorkersAccount("codex3", self.root / ".codex3"))
            self.swap.reset_mock()
            check.reset_mock()
            now = self.now + timedelta(minutes=2)
            readings = self.readings(now, selected=3, left=50,
                spare_accounts=((2, 90, "0"),))
            returned = quota_alert.run_workers_next_moves(readings, now)
        self.swap.assert_called_once_with("workers", "codex2", why=f"auto: {later.id}", cause="auto", worker_moves="detach",
            worker_move_journal=moves.read_moves())
        self.assertEqual([call.args[0] for call in check.call_args_list], ["codex2"])
        self.assertEqual(next_moves.read_next_moves(), (later,))
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "fixture move", now.isoformat()))
        _ = support.complete_worker_moves(returned, now)
        self.assertEqual(next_moves.read_next_moves(), ())
        self.assertEqual(returned.workers, accounts.CodexWorkersAccount("codex2", self.root / ".codex"))
        self.assertEqual([row["why"] for row in moves.read_moves() if row["kind"] == "requested"],
                         [f"auto: {head.id}", f"auto: {later.id}"])
        self.relay.assert_not_called()

    def test_old_paid_notices_are_rebuilt_before_retry_from_the_current_reading(self) -> None:
        from scripts.notify.push_texts import render
        for suffix in ("_credits", "_credits_last"):
            for queued in (False, True):
                with self.subTest(suffix=suffix, queued=queued):
                    quota_alert.STATE.unlink(missing_ok=True)
                    next_moves.next_moves_file().unlink(missing_ok=True)
                    _ = self.alert()
                    with quota_alert.state_file() as state:
                        episode = state.get("codex_zero", {})["codex1"]
                        episode["phone"] = "due"
                        episode["notice"] = quota_alert.ZeroEpisodeNotice(
                            id="quota." + "codex_on" + suffix, values={"file": "codex 1.md"})
                        opened = episode["since"]
                    if queued:
                        _ = next_moves.add_next_move("workers", 1, "codex1")
                    self.phone.reset_mock()
                    self.relay.reset_mock()
                    _ = self.alert(self.now + timedelta(minutes=2), balance="6310")
                    push, = self.zero_pushes()
                    expected_id = "quota.paid_credits_queued" if queued else "quota.paid_credits"
                    self.assertEqual(push.id, expected_id)
                    self.assertEqual(push, render(expected_id, **push.values))
                    self.assertEqual(push.values["credits"], "6,310")
                    with quota_alert.state_file() as state:
                        episode = state.get("codex_zero", {})["codex1"]
                        self.assertEqual(episode["since"], opened)
                        self.assertEqual(episode["notice"]["id"], "quota.paid_credits")
                        self.assertNotEqual(episode["phone"], "due")

    def test_old_paid_notice_keeps_the_earlier_reset_of_a_paid_only_spare(self) -> None:
        from scripts.notify.push_texts import render

        _ = self.alert(selected=2, spare_accounts=((1, 0, "6370"),))
        fresh, = self.zero_pushes()
        earlier_reset = quota_alert.reset_display(refusals.KnownReset(self.now + timedelta(days=2)))
        self.assertEqual(fresh.values["next_reset"], earlier_reset)
        self.assertNotEqual(fresh.values["refill"], earlier_reset)
        with quota_alert.state_file() as state:
            episode = state.get("codex_zero", {})["codex2"]
            episode["phone"] = "due"
            episode["notice"] = quota_alert.ZeroEpisodeNotice(
                id="quota." + "codex_on" + "_credits_last", values={"file": "codex2.md"})
        self.phone.reset_mock()

        _ = self.alert(self.now + timedelta(minutes=2), selected=2, spare_accounts=((1, 0, "6370"),))

        rebuilt, = self.zero_pushes()
        self.assertEqual(rebuilt, fresh)
        self.assertEqual(rebuilt, render("quota.paid_credits", **rebuilt.values))
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {})["codex2"]["notice"]["values"]["next_reset"], earlier_reset)
        self.swap.assert_not_called()

    def test_legacy_episode_keys_continue_without_a_second_opening_alert(self) -> None:
        _ = self.alert()
        original = quota_alert.STATE.read_text()
        _ = quota_alert.STATE.write_text(original.replace('"codex1":', '"codex 1":'))
        self.phone.reset_mock()
        self.relay.reset_mock()
        _ = self.alert(self.now + timedelta(minutes=2))
        self.phone.assert_not_called()
        self.relay.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertIn("codex1", state.get("codex_zero", {}))
            self.assertNotIn("codex 1", state.get("codex_zero", {}))
            state["unseen"] = ["next authorized write"]
        self.assertNotIn('"codex 1":', quota_alert.STATE.read_text())

    def test_legacy_pending_notice_retry_changes_only_account_spelling(self) -> None:
        _ = self.alert()
        self.phone.reset_mock()
        self.relay.reset_mock()
        with quota_alert.state_file() as state:
            episode = state.get("codex_zero", {})["codex1"]
            episode["phone"] = "due"
            notice = episode["notice"]
            notice["values"]["credits"] = "codex 1 :: preserve  two spaces; claude 2, codex 2!\nNext line."
            expected = render(notice["id"], **{**notice["values"],
                "credits": "codex1 :: preserve  two spaces; claude2, codex2!\nNext line."})
            episode["forecast_notice"] = quota_alert.ZeroEpisodeNotice(id="quota.codex_credits_forecast", values={
                "account": "codex 1", "horizon": "until 03:00", "forecast": "codex 1:  70 credits; keep punctuation!",
                "destination": "then claude 2 / codex 2\nnext"})
            opened = episode["since"]
        _ = self.alert(self.now + timedelta(minutes=2))
        self.phone.assert_called_once_with(expected)
        self.relay.assert_not_called()
        with quota_alert.state_file() as state:
            episode = state.get("codex_zero", {})["codex1"]
            self.assertEqual(episode["since"], opened)
            self.assertEqual(episode["notice"]["values"]["credits"],
                             "codex1 :: preserve  two spaces; claude2, codex2!\nNext line.")
            assert "forecast_notice" in episode
            self.assertEqual(episode["forecast_notice"]["values"], {
                "account": "codex1", "horizon": "until 03:00", "forecast": "codex1:  70 credits; keep punctuation!",
                "destination": "then claude2 / codex2\nnext"})

    def test_no_room_uses_the_real_paid_credits_template_once(self) -> None:
        from scripts.notify.push_texts import catalog, render_entry, user_send_argv
        entry = next(entry for entry in catalog() if entry.id == "quota.paid_credits")
        _ = self.alert()
        _ = self.alert(self.now + timedelta(minutes=2))
        push, = self.zero_pushes()
        self.assertEqual(push.id, "quota.paid_credits")
        self.assertEqual(set(push.values), {"sender", "account", "machine", "credits", "refill", "next_reset", "credit_accounts"})
        self.assertEqual(push.values["sender"], "quota_alert")
        self.assertEqual(push, render_entry(entry, push.values))
        self.assertEqual(push.values["account"], "codex1")
        self.assertIn("6,370", push.values["credits"])
        reset = quota_alert.reset_display(refusals.KnownReset(self.now + timedelta(days=2)))
        self.assertEqual(push.values["refill"], reset)
        self.assertEqual(push.values["next_reset"], reset)
        argv = user_send_argv(push)
        self.assertIn("quota.paid_credits", argv)
        self.assertIn("--text-id", argv)
        for key, value in push.values.items():
            self.assertIn(f"{key}={value}", argv)
        self.swap.assert_not_called()

    def test_real_paid_credits_notice_keeps_the_queued_move_in_control(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex1")
        with mock.patch.object(quota_alert, "switch_to_claude", side_effect=AssertionError("queued credits routed work")):
            log = self.alert()
            _ = self.note(1, "off")
            _ = self.alert(self.now + timedelta(minutes=2))
        push, = self.zero_pushes()
        self.assertIn("quota zero codex1: codex1 uses credits until move: 6,370 left", log)
        self.assertEqual(push.id, "quota.paid_credits_queued")
        self.assertEqual(push.title, "codex1 uses credits until move: 6,370 left")
        self.assertEqual(push.body, "")
        self.assertNotIn("next_reset", push.values)
        self.assertNotIn("Claude", push.body)
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.assertEqual(accounts.role_account("workers").label, "codex1")
        self.swap.assert_not_called()

    def test_unmoved_included_room_during_an_open_fallback_uses_paid_credits(self) -> None:
        from scripts.notify.push_texts import render
        owner = self.readings(self.now).selected_account
        assert isinstance(owner, agent_accounts.KnownCodexAccount)
        with quota_alert.state_file() as state:
            state["fallback"] = quota_alert.AccountCodexQuotaFallback(owner, self.now.isoformat(), ("delegate",))
        _ = self.alert(spare_left=50)
        push, = self.zero_pushes()
        self.assertEqual(push.id, "quota.paid_credits")
        self.assertEqual(push, render("quota.paid_credits", **push.values))
        self.swap.assert_not_called()

    def test_credits_on_moves_to_room_without_a_phone_or_session_notice(self) -> None:
        _ = self.alert(selected=2, spare_accounts=((1, 100, "0"),))
        self.swap.assert_called_once()
        self.assertEqual(self.swap.call_args.args, ("workers", "codex1"))
        self.phone.assert_not_called()
        self.relay.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertNotIn("codex2", state.get("codex_zero", {}))

    def test_zero_accounts_with_only_paid_credits_keep_the_workers_on_one_account(self) -> None:
        for minute in (0, 2, 4):
            _ = self.alert(self.now + timedelta(minutes=minute),
                           spare_accounts=((2, 0, "6370"), (3, 0, "6370")))
        self.swap.assert_not_called()
        push, = self.zero_pushes()
        self.assertEqual(push.values["account"], "codex1")
        self.assertFalse(any(row["kind"] == "requested" for row in moves.read_moves()))

    def test_open_paid_episode_moves_to_new_included_room_on_the_next_pass(self) -> None:
        _ = self.alert()
        self.swap.assert_not_called()
        self.phone.reset_mock()
        self.relay.reset_mock()
        _ = self.alert(self.now + timedelta(minutes=2), spare_accounts=((2, 100, "0"),))
        self.swap.assert_called_once_with("workers", "codex2",
            why="codex1 weekly usage used; move to room", cause="auto", included_only=True, worker_moves="detach")
        self.phone.assert_not_called()
        self.relay.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertNotIn("codex1", state.get("codex_zero", {}))

    def test_credits_on_does_not_move_to_a_paid_only_five_hour_window(self) -> None:
        _ = self.alert(spare_accounts=((2, 50, "6370"),), spare_five_hour=((2, 0),))
        self.swap.assert_not_called()
        self.assertEqual(len(self.zero_pushes()), 1)

    def test_credits_turned_on_during_a_queued_wait_use_room_when_the_queue_is_removed(self) -> None:
        _ = self.note(1, "off")
        head = next_moves.add_next_move("workers", 1, "codex1")
        _ = self.alert(spare_left=50)
        _ = self.note(1, "on")
        _ = self.alert(self.now + timedelta(minutes=2), spare_left=50)
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.swap.assert_not_called()
        next_moves.remove_next_move("workers", next_moves.GroupPosition(1))
        self.phone.reset_mock()
        self.relay.reset_mock()
        _ = self.alert(self.now + timedelta(minutes=4), spare_left=50)
        self.swap.assert_called_once_with("workers", "codex2",
            why="codex1 weekly usage used; move to room", cause="auto", included_only=True, worker_moves="detach")
        self.phone.assert_not_called()
        self.relay.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertNotIn("codex1", state.get("codex_zero", {}))

    def test_zero_credit_allowance_sends_one_phone_push_and_logs_without_session_delivery(self) -> None:
        self.credits.intersection_update({"codex1"})
        log = self.alert()
        self.assertEqual(len(self.zero_pushes()), 1)
        push = self.zero_pushes()[-1]
        self.relay.assert_not_called()
        self.assertEqual(push.title, "codex1 now spends paid credits: 6,370 left")
        self.assertIn("quota zero codex1: codex1 now spends paid credits: 6,370 left", log)
        self.assertEqual(push.need, "decision")
        self.assertEqual(push.action, ActionRequired(
            "To stop it, run in a natedev Claude session: /tune accounts codex_credit_accounts none"))
        self.assertEqual(push.body, "")
        self.assertEqual(push.values["refill"], quota_alert.reset_display(
            refusals.KnownReset(self.now + timedelta(days=2))))
        for minute in range(2, 32, 2):
            _ = self.alert(self.now + timedelta(minutes=minute))
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (1, 0))
        self.swap.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertIn("codex1", state["episodes"])
            episode = state.get("codex_zero", {})["codex1"]
            self.assertEqual(episode["credits"], "on")
            self.assertNotEqual(episode["phone"], "due")
            self.assertNotIn("sessions", episode)

    def test_paid_credits_with_a_self_targeting_workers_head_promise_only_the_queue(self) -> None:
        self.assert_queued_credits_wait_without_a_fallback_promise("codex1")

    def test_paid_credits_with_a_blocked_other_workers_head_promise_only_the_queue(self) -> None:
        self.assert_queued_credits_wait_without_a_fallback_promise("codex3")

    def spend_one_credit_per_minute(self, through: int) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        self.history([(minute, 6370 - minute) for minute in range(0, through + 1, 10)])

    def test_queued_workers_credit_forecast_promises_only_the_entry_and_moves_nothing(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex1")
        with mock.patch.object(quota_alert, "switch_to_claude", side_effect=AssertionError("queued forecast routed work")):
            _ = self.alert()
            self.phone.reset_mock()
            self.spend_one_credit_per_minute(60)
            _ = self.alert(self.now + timedelta(hours=1), balance="6310")
        forecast, = self.zero_pushes()
        self.assertEqual(forecast.id, "quota.codex_credits_forecast")
        run_out = self.now + timedelta(hours=1, minutes=6310)
        self.assertEqual(forecast.title, "codex1 is running on paid credits")
        self.assertEqual(forecast.message, f"6,310 credits left; they run out about {run_out:%a %H:%M}.")
        self.assertEqual(forecast.values["destination"],
                         "When credits run out, workers wait for the account move you queued.")
        for forbidden in ("codex2", "codex3", "Claude"):
            self.assertNotIn(forbidden, forecast.body)
        self.assertEqual(next_moves.read_next_moves(), (head,))
        self.swap.assert_not_called()

    def test_failed_workers_blocked_head_delivery_retries_until_it_is_delivered(self) -> None:
        head = next_moves.add_next_move("workers", 1, "codex1")
        self.relay.side_effect = ["fixture recipient unavailable", None]
        with mock.patch.object(quota_alert, "recipients", return_value=["director"]):
            for minute in (0, 2, 4):
                now = self.now + timedelta(minutes=minute)
                _ = quota_alert.run_workers_next_moves(self.readings(now), now)
                with quota_alert.state_file() as state:
                    self.assertEqual(head.id in state.get("workers_move_notices", {}), minute > 0)
        self.assertEqual(self.relay.call_count, 2)
        self.assertEqual(self.relayed_texts()[0], self.relayed_texts()[1])
        self.swap.assert_not_called()
        self.phone.assert_not_called()

    def test_paid_credit_retry_after_queue_removal_restores_the_never_queued_notice(self) -> None:
        _ = self.alert()
        expected_push, = self.zero_pushes()
        with quota_alert.state_file() as state:
            expected_notice = state.get("codex_zero", {})["codex1"]["notice"]
        for opened_while_queued in (False, True):
            with self.subTest(opened_while_queued=opened_while_queued):
                quota_alert.STATE.unlink()
                usage_store.store_file().unlink(missing_ok=True)
                next_moves.next_moves_file().unlink(missing_ok=True)
                self.phone.reset_mock()
                self.phone.side_effect = [quota_alert.PushFailed("fixture offline"),
                    quota_alert.PushFailed("fixture offline"), quota_alert.PushSent()]
                if opened_while_queued:
                    _ = next_moves.add_next_move("workers", 1, "codex1")
                _ = self.alert()
                with quota_alert.state_file() as state:
                    self.assertEqual(state.get("codex_zero", {})["codex1"]["notice"], expected_notice)
                if not opened_while_queued:
                    _ = next_moves.add_next_move("workers", 1, "codex1")
                self.assertEqual(len(next_moves.read_next_moves()), 1)
                _ = self.alert(self.now + timedelta(minutes=2))
                queued_push = self.zero_pushes()[-1]
                self.assertEqual(queued_push.id, "quota.paid_credits_queued")
                self.assertNotIn("next_reset", queued_push.values)
                from scripts.notify.push_texts import render
                self.assertEqual(queued_push, render("quota.paid_credits_queued", **queued_push.values))
                self.assertEqual(queued_push.title, "codex1 uses credits until move: 6,370 left")
                self.assertEqual(queued_push.body, "")
                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    self.assertEqual(episode["phone"], "due")
                    self.assertEqual(episode["notice"], expected_notice)
                next_moves.remove_next_move("workers", next_moves.GroupPosition(1))
                _ = self.alert(self.now + timedelta(minutes=4))
                self.assertEqual(self.zero_pushes()[-1], expected_push)
                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    self.assertNotEqual(episode["phone"], "due")
                    self.assertEqual(episode["notice"], expected_notice)
                self.phone.side_effect = None
        self.swap.assert_not_called()

    def test_credit_forecast_retry_after_queue_removal_restores_the_never_queued_notice(self) -> None:
        self.spend_one_credit_per_minute(60)
        _ = self.alert()
        _ = self.alert(self.now + timedelta(hours=1), balance="6310")
        expected_push = self.zero_pushes()[-1]
        self.assertEqual(expected_push.id, "quota.codex_credits_forecast")
        with quota_alert.state_file() as state:
            episode = state.get("codex_zero", {})["codex1"]
            assert "forecast_notice" in episode
            expected_notice = episode["forecast_notice"]
        run_out = self.now + timedelta(hours=1, minutes=6310)
        legacy_notice = quota_alert.ZeroEpisodeNotice(id=expected_notice["id"], values={
            **expected_notice["values"], "forecast": "Workers on Codex account codex1 used 60 paid credits in the last hour; "
            + f"its 6,310 credits last until about {run_out:%a %Y-%m-%d %H:%M %Z}.",
        })
        for opened_while_queued, saved_notice in ((False, expected_notice), (True, expected_notice), (False, legacy_notice)):
            with self.subTest(opened_while_queued=opened_while_queued, legacy=saved_notice == legacy_notice):
                quota_alert.STATE.unlink()
                usage_store.store_file().unlink(missing_ok=True)
                next_moves.next_moves_file().unlink(missing_ok=True)
                self.phone.reset_mock()
                self.phone.side_effect = None
                _ = self.alert()
                self.phone.reset_mock()
                self.phone.side_effect = [quota_alert.PushFailed("fixture offline"),
                    quota_alert.PushFailed("fixture offline"), quota_alert.PushSent()]
                if opened_while_queued:
                    _ = next_moves.add_next_move("workers", 1, "codex1")
                _ = self.alert(self.now + timedelta(hours=1), balance="6310")
                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    assert "forecast_notice" in episode
                    self.assertEqual(episode["forecast_notice"], expected_notice)
                    episode["forecast_notice"] = saved_notice
                if not opened_while_queued:
                    _ = next_moves.add_next_move("workers", 1, "codex1")
                self.assertEqual(len(next_moves.read_next_moves()), 1)
                _ = self.alert(self.now + timedelta(minutes=62), balance="6310")
                queued = self.zero_pushes()[-1]
                self.assertEqual(queued.message, expected_push.message)
                self.assertEqual(queued.values["destination"],
                                 "When credits run out, workers wait for the account move you queued.")
                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    assert "forecast_phone" in episode and "forecast_notice" in episode
                    self.assertEqual(episode["forecast_phone"], "due")
                    self.assertEqual(episode["forecast_notice"], saved_notice)
                next_moves.remove_next_move("workers", next_moves.GroupPosition(1))
                _ = self.alert(self.now + timedelta(minutes=64), balance="6310")
                expected_retry = replace(expected_push, values=saved_notice["values"])
                self.assertEqual(self.zero_pushes()[-1], expected_retry)
                with quota_alert.state_file() as state:
                    episode = state.get("codex_zero", {})["codex1"]
                    assert "forecast_phone" in episode and "forecast_notice" in episode
                    self.assertNotEqual(episode["forecast_phone"], "due")
                    self.assertEqual(episode["forecast_notice"], saved_notice)
                self.phone.side_effect = None
        self.swap.assert_not_called()

    def test_zero_phone_failure_retries_only_the_phone(self) -> None:
        attempts = 0

        def fail_zero_once(push: RenderedPush) -> quota_alert.PushDelivery:
            nonlocal attempts
            if push.id == "quota.codex_next_move":
                return quota_alert.PushSent()
            attempts += 1
            return quota_alert.PushFailed("offline") if attempts == 1 else quota_alert.PushSent()

        self.phone.side_effect = fail_zero_once
        _ = self.alert()
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {})["codex1"]["phone"], "due")
        _ = self.alert(self.now + timedelta(minutes=2))
        _ = self.alert(self.now + timedelta(minutes=4))
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (2, 0))

    def test_zero_credits_off_moves_once_to_the_soonest_reset_and_records_its_policy_cause(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_left=50)
        _ = self.alert(self.now + timedelta(minutes=2), spare_left=50)
        self.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        entries = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        assert entry["kind"] == "requested"
        self.assertEqual((entry["from"], entry["to"], entry["window"], entry.get("cause")),
                         ("codex1", "codex2", "weekly", "credits off"))
        self.assertEqual(entry["why"], "codex1 weekly usage used; credits off")
        push = self.zero_pushes()[-1]
        self.assertEqual(push.title, "codex1 is out; Codex work now uses codex2")
        self.assertEqual(push.message, "")
        self.assertEqual(push.body, "")

    def test_zero_credits_off_without_room_switches_to_claude_on_the_same_pass_and_records_one_notice(self) -> None:
        _ = self.note(1, "off")
        self.select_units("claude3")
        with mock.patch.object(quota_alert, "switch_to_claude", wraps=quota_alert.switch_to_claude) as fallback:
            _ = self.alert(spare_left=0)
            fallback.assert_called_once()
            self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
            self.assertEqual(quota_alert.registry_assignments()["design_roles"], "claude")
            for minute in (2, 30):
                _ = self.alert(self.now + timedelta(minutes=minute), spare_left=0)
            fallback.assert_called_once()
        self.swap.assert_not_called()
        self.assertEqual(len([entry for entry in moves.read_moves() if entry["kind"] == "no room"]), 1)
        routed = [entry for entry in moves.read_journal() if entry["kind"] == "routed to claude"]
        self.assertEqual(len(routed), 1)
        self.assertEqual(routed[0]["cause"], "credits off")
        self.assertEqual(set(routed[0]["moved"]), {"direct", "design_roles"})
        push = self.zero_pushes()[-1]
        self.assertEqual(push.message, "codex1 is empty; we're in self-actualize mode; worker work moves to claude3")
        self.assertEqual(push.posted_title, "")
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (1, 0))

    def test_zero_credits_on_without_another_account_keeps_workers_on_paid_credits(self) -> None:
        _ = self.alert(spare_left=0)
        push = self.zero_pushes()[-1]
        self.assertEqual(push.title, "codex1 now spends paid credits: 6,370 left")
        self.assertEqual(push.body, "")
        self.assertEqual(accounts.role_account("workers").label, "codex1")
        self.swap.assert_not_called()

    def test_zero_failed_swap_reports_the_failure_and_switches_to_claude_on_the_same_pass(self) -> None:
        _ = self.note(1, "off")
        self.swap.side_effect = accounts.AccountsError("server could not stop")
        with mock.patch.object(quota_alert, "switch_to_claude", wraps=quota_alert.switch_to_claude) as fallback:
            _ = self.alert(spare_left=50)
            fallback.assert_called_once()
            for minute in (2, 4, 30, 60):
                _ = self.alert(self.now + timedelta(minutes=minute), spare_left=50)
                self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
            fallback.assert_called_once()
        self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
        entries = moves.read_moves()
        requested = [entry for entry in entries if entry["kind"] == "requested"]
        failed = [entry for entry in entries if entry["kind"] == "failed"]
        self.assertEqual((len(requested), len(failed)), (1, 1))
        self.assertEqual(failed[0]["move_id"], requested[0]["move_id"])
        self.assertEqual(failed[0]["reason"], "server could not stop")
        self.assertEqual([entry for entry in entries if entry["kind"] == "no room"], [])
        self.assertEqual(self.zero_pushes()[-1].message,
                         "codex1 is empty; we're in self-actualize mode; worker work moves to the units account")
        self.swap.assert_called_once()

    def test_credits_off_fallback_hold_survives_reload_and_blocks_recovery_until_the_earliest_refill(self) -> None:
        _ = self.note(1, "off")
        log = self.alert(spare_left=0)
        until = self.now + timedelta(days=2)
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            self.assertIsInstance(fallback, quota_alert.AccountCodexQuotaFallback)
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual(fallback.hold, quota_alert.CreditsOffHold(until))
        saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
        assert "switch" in saved and "credits_off_until" in saved["switch"]
        self.assertEqual(saved["switch"]["credits_off_until"], until.isoformat())
        self.assertFalse(any("provider refusal" in line.lower() for line in log))
        # A spare regaining room does not undo the policy fallback before its hold expires.
        for checked in (self.now + timedelta(minutes=2), until - timedelta(minutes=1)):
            _ = self.alert(checked, spare_left=50)
            self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
            self.swap.assert_not_called()
        before_recovery = tuple(moves.read_moves())
        _ = self.alert(until, spare_left=50)
        recovery_requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(recovery_requests), 1)
        self.swap.assert_called_once_with("workers", "codex2", why="Codex has room again", cause="credits off", worker_moves="detach",
            worker_move_journal=(*before_recovery, *recovery_requests))
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(requests), 1)
        request = requests[0]
        assert request["kind"] == "requested"
        self.assertEqual(request.get("cause"), "credits off")

    def test_credits_off_hold_releases_on_owner_allowance_recovery(self) -> None:
        """F001: a fresh positive owner reading releases the policy hold."""
        _ = self.note(1, "off")
        _ = self.alert(spare_left=0)
        _ = self.alert(self.now + timedelta(minutes=2), left=50)
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        self.swap.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)

    def test_credits_off_hold_keeps_fallback_when_owner_readings_are_stale_unknown_or_missing(self) -> None:
        """F001: uncertainty about the owner cannot restore work onto a fresh spare."""
        _ = self.note(1, "off")
        _ = self.alert(spare_left=0)
        later = self.now + timedelta(minutes=12)
        for availability in ("stale", "unknown", "missing"):
            with self.subTest(availability=availability):
                fresh = self.readings(later, left=50)
                assert isinstance(fresh.workers, accounts.CodexWorkersAccount)
                checked: list[quota_alert.CodexHomeReading] = []
                for home in fresh.checked_homes:
                    if home.home == fresh.workers.home:
                        if availability == "missing":
                            continue
                        if availability == "unknown":
                            home.report.problem = "owner reading unavailable"
                        home = quota_alert.CodexHomeReading(home.home, home.report,
                            self.now if availability == "stale" else later)
                    checked.append(home)
                readings = quota_alert.CodexAlertPassReadings(fresh.workers, fresh.selected_account, tuple(checked))
                with mock.patch.object(self, "readings", return_value=readings):
                    _ = self.alert(later)
                self.swap.assert_not_called()
                self.assertFalse(any(entry["kind"] == "requested" for entry in moves.read_moves()))
                self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
                with quota_alert.state_file() as state:
                    self.assertIsInstance(state["fallback"], quota_alert.AccountCodexQuotaFallback)

    def worker_mode_texts(self) -> list[str]:
        return [request[3] for request in self.broadcasts]

    def test_credits_setting_edits_turn_no_worker_mode_on_and_off_and_stop_the_codex_workers(self) -> None:
        """One account at zero has a credit balance, and no other account has room."""
        accounts_conf = conf.read("accounts")
        mode_on, mode_off = accounts_conf.text("no_worker_mode_on"), accounts_conf.text("no_worker_mode_off")
        expected: list[str] = []
        with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(codex_hard_stop, "stop_live", wraps=codex_hard_stop.stop_live) as stop):
            _ = self.alert(spare_left=0)
            self.assertEqual((self.worker_mode_texts(), self.broadcasts.stops), ([], []))
            for minute, setting in ((2, "off"), (6, "on"), (10, "off")):
                with self.subTest(setting=setting, minute=minute):
                    _ = self.note(1, setting)
                    # The second pass repeats no notice and no stop.
                    for checked in (minute, minute + 2):
                        _ = self.alert(self.now + timedelta(minutes=checked), spare_left=0)
                        self.broadcasts.finish_account_cleanups()
                    expected.append(mode_on if setting == "off" else mode_off)
                    self.assertEqual(self.worker_mode_texts(), expected)
                    self.assertEqual(quota_alert.registry_assignments()["direct"], "claude" if setting == "off" else "codex")
                    with quota_alert.state_file() as state:
                        self.assertEqual(state.get("no_worker_mode", False), setting == "off")
        self.assertEqual(stop.call_count, 4)
        self.assertEqual(self.broadcasts.stops, [])
        self.assertEqual(self.broadcasts.fyi, [(producer, f"FYI, no action: {text}")
                                               for text in expected for producer in ("morty", "dwight")])
        self.swap.assert_not_called()

    def test_credits_off_checks_the_source_unless_the_workers_move_lock_is_held(self) -> None:
        source, destination = self.root / ".codex1", self.root / ".codex"
        proc = self.enterContext(isolated_hard_stop())
        pid = 34001
        environment = b"CODEX_HOME=" + os.fsencode(source)
        worker_env = write_process(proc, pid, 1, b"/opt/codex", environment)
        _ = write_process(proc, 34002, 1, b"/opt/codex", b"CODEX_HOME=" + os.fsencode(destination))
        run_lock = accounts._workers_move_lock  # pyright: ignore[reportPrivateUsage]
        for move, credits, left, worker_home, locked, scans in (
            ("confirmed", "off", 0, source, False, 1),
            ("confirmed", "off", 0, destination, False, 1),
            ("failed", "off", 0, source, False, 1),
            ("pending", "off", 0, source, False, 1),
            ("pending", "off", 0, source, True, 0),
            ("confirmed", "off", 0, source, True, 0),
            ("failed", "on", 0, source, False, 0),
            ("failed", "off", 50, source, False, 0),
            ("journal write failed", "off", 0, source, False, 1),
        ):
            with self.subTest(move=move, credits=credits, left=left, worker_home=worker_home, locked=locked):
                quota_alert.STATE.unlink(missing_ok=True)
                usage_store.store_file().unlink(missing_ok=True)
                accounts.set_role("workers", "codex1")
                self.swap.reset_mock()
                self.broadcasts.stops.clear()
                _ = self.note(1, "off")
                _ = worker_env.write_bytes(environment + b"\0")
                signaled: list[ProcessLifetime] = []
                checked: list[Path] = []

                def stop_live(home: Path, *, before_signal: codex_hard_stop.AccountCleanupStep,
                              after_signals: codex_hard_stop.AccountSignalStep,
                              recovery: tuple[ProcessLifetime, ...] = ()) -> codex_hard_stop.HardStopReport:
                    del recovery
                    checked.append(home)

                    def kill(process: ProcessLifetime) -> None:
                        with run_lock("run", wait=False) as move:
                            self.assertIs(move, file_lock.LockResult.BUSY)
                        signaled.append(process)

                    return codex_hard_stop.stop(home, root=proc, kill=kill,
                                                before_signal=before_signal, after_signals=after_signals)

                with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
                      mock.patch.object(codex_hard_stop, "stop_live", side_effect=stop_live)):
                    with run_lock("run"):
                        if move == "journal write failed":
                            with (mock.patch.object(moves, "append_move", side_effect=OSError("journal write failed")),
                                  self.assertRaisesRegex(OSError, "journal write failed")):
                                _ = self.alert(spare_left=50)
                            self.swap.assert_not_called()
                        else:
                            _ = self.alert(spare_left=50)
                            self.swap.assert_called_once()
                            _ = self.alert(self.now + timedelta(minutes=1), spare_left=50)
                    self.assertEqual(checked, [])
                    accounts.set_role("workers", "codex2")
                    _ = worker_env.write_bytes(b"CODEX_HOME=" + os.fsencode(worker_home) + b"\0")
                    if move in ("confirmed", "failed"):
                        self.finish_workers_move(succeeded=move == "confirmed")
                    _ = self.note(1, credits, left=left)
                    with run_lock("run") if locked else nullcontext():
                        _ = self.alert(self.now + timedelta(minutes=2), selected=2, left=50,
                                       spare_accounts=((1, left, "0"),))
                    self.assertEqual(checked, [source] * scans)
                    killed = [ProcessLifetime(pid, str(pid))] if scans and worker_home == source else []
                    self.assertEqual(signaled, killed)
                    with run_lock("run", wait=False) as move_after_stop:
                        self.assertIs(move_after_stop, file_lock.LockResult.ACQUIRED)
                self.broadcasts.finish_account_cleanups()
                if move != "journal write failed":
                    self.swap.assert_called_once()
                self.assertEqual(self.worker_mode_texts(), [])
                self.assertEqual(self.broadcasts.stops, [])
                with quota_alert.state_file() as state:
                    self.assertFalse(state.get("no_worker_mode", False))
                    requests = state.get("weekly_zero_stop_cleanups", {}).values()
                    self.assertEqual([request.get("unreadable_owner") for request in requests],
                                     [{"pid": process.pid, "start": process.start} for process in killed])
                    for request in requests:
                        self.assertEqual(request["home"], str(source))
                        self.assertEqual(request["workers"], [])
                        self.assertIsNone(request.get("completed"))

    def test_credits_off_with_a_failed_workers_move_starts_no_worker_mode(self) -> None:
        """A failed move to an account with room is treated like no room."""
        _ = self.note(1, "off")
        self.swap.side_effect = accounts.AccountsError("server could not stop")
        with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(codex_hard_stop, "stop_live", wraps=codex_hard_stop.stop_live) as stop):
            for minute in (0, 2, 30):
                _ = self.alert(self.now + timedelta(minutes=minute), spare_left=50)
                self.broadcasts.finish_account_cleanups()
        self.assertEqual(self.worker_mode_texts(), [conf.read("accounts").text("no_worker_mode_on")])
        self.assertEqual(stop.call_count, 3)
        self.assertEqual(self.broadcasts.stops, [])
        with quota_alert.state_file() as state:
            self.assertTrue(state.get("no_worker_mode", False))
        self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")

    def test_failed_credits_off_move_to_an_account_that_can_pay_starts_no_worker_mode(self) -> None:
        _ = self.note(1, "off")
        self.swap.side_effect = accounts.AccountsError("server could not stop")
        with (mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST),
              mock.patch.object(codex_hard_stop, "stop_live", wraps=codex_hard_stop.stop_live) as stop):
            for minute in (0, 2):
                _ = self.alert(self.now + timedelta(minutes=minute), spare_accounts=((2, 0, "166"),))
                self.broadcasts.finish_account_cleanups()
        self.swap.assert_called_once()
        self.assertEqual(stop.call_count, 2)
        self.assertEqual(self.broadcasts.stops, [])
        with quota_alert.state_file() as state:
            self.assertTrue(state.get("no_worker_mode", False))

    def test_refused_account_takes_work_again_when_credits_are_on_and_a_newer_reading_shows_a_balance(self) -> None:
        accounts_conf = conf.read("accounts")
        readings = self.readings(self.now, balance="0")
        identity = readings.selected_account
        assert isinstance(identity, agent_accounts.KnownCodexAccount)
        with mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST):
            _ = quota_alert.blocked([self.note(1)], identity, self.now, selection=readings,
                                    window=refusals.KnownWindow("weekly"))
            self.assertEqual(self.broadcasts.stops, [["worker_capacity.py", "stop"]])
            # The refusal stays unresolved while the account has no allowance and no balance.
            _ = self.alert(self.now + timedelta(minutes=2), balance="0")
            self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
            _ = self.alert(self.now + timedelta(minutes=4), balance="250")
        self.assertIn(refusals.key("codex", identity.login), refusals.load())
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        self.assertEqual(self.worker_mode_texts(), [accounts_conf.text("no_worker_mode_on"), accounts_conf.text("no_worker_mode_off")])
        self.assertEqual(self.broadcasts.stops, [["worker_capacity.py", "stop"]])
        with quota_alert.state_file() as state:
            self.assertFalse(state.get("no_worker_mode", False))

    def test_no_room_starts_no_worker_mode_and_names_the_units_account(self) -> None:
        _ = self.note(1, "off")
        self.select_units("claude3")
        with mock.patch.object(socket, "gethostname", return_value=role_map.ROLE_MAP_HOST):
            _ = self.alert(spare_left=0)
        with quota_alert.state_file() as state:
            self.assertTrue(state.get("no_worker_mode", False))
        push = self.zero_pushes()[-1]
        self.assertEqual((push.id, push.values), ("quota.codex_workers_stay", {
            "account": "codex1", "outcome": "we're in self-actualize mode; worker work moves to claude3"}))
        self.assertEqual(push.message, "codex1 is empty; we're in self-actualize mode; worker work moves to claude3")
        self.assertEqual(push.action, NoActionRequired())

    def test_an_unreadable_role_map_names_the_units_account_in_words(self) -> None:
        _ = self.note(1, "off")
        unreadable = role_map.RoleMapUnavailable("fixture role map unavailable")
        with mock.patch.object(accounts, "group_accounts", side_effect=unreadable) as groups:
            _ = self.alert(spare_left=0)
        groups.assert_called()
        self.assertEqual(self.zero_pushes()[-1].message,
                         "codex1 is empty; we're in self-actualize mode; worker work moves to the units account")

    def test_an_old_saved_workers_stay_notice_renders_with_the_new_words(self) -> None:
        cases = (("work moves to Claude", "quota.codex_workers_stay",
                  "codex1 is empty; we're in self-actualize mode; worker work moves to claude3"),
                 ("workers wait for their next entry", "quota.codex_workers_stay",
                  "codex1 is empty; workers wait for their queued move"),
                 ("work could not move", "quota.codex_refused", None))
        for outcome, expected_id, expected_message in cases:
            with self.subTest(outcome=outcome):
                self.phone.reset_mock()
                _ = self.note(1, "off")
                self.select_units("claude3")
                stamp = self.now.isoformat(timespec="seconds")
                old = quota_alert.ZeroEpisodeNotice(id="quota.codex_workers_stay", values={
                    "account": "codex1", "reset": "Tue 2026-10-20 00:58 AST", "reason": "No other Codex account has room.",
                    "outcome": outcome, "fallback": "New coding work uses Claude until the earliest Codex refill."})
                with quota_alert.state_file() as state:
                    state["codex_zero"] = {"codex1": quota_alert.CodexZeroEpisode(since=stamp,
                        weekly_reset=(self.now + timedelta(days=2)).isoformat(), credits="off", phone="due",
                        forecast_at=stamp, notice=old)}
                _ = self.alert(spare_left=0)
                pushes = self.zero_pushes()
                self.assertEqual([push.id for push in pushes], [expected_id])
                if expected_message is not None:
                    self.assertEqual(pushes[0].message, expected_message)

    def test_a_units_selection_that_is_not_claude_names_the_units_account_in_words(self) -> None:
        _ = self.note(1, "off")
        with mock.patch.object(accounts, "group_label", return_value="codex2"):
            _ = self.alert(spare_left=0)
        self.assertEqual(self.zero_pushes()[-1].message,
                         "codex1 is empty; we're in self-actualize mode; worker work moves to the units account")

    def test_failed_claude_switch_sends_the_codex_refused_text(self) -> None:
        """F006: a failed routing update cannot claim that new work moved to Claude."""
        _ = self.note(1, "off")
        with mock.patch.object(quota_alert, "edit_registry", return_value="agents_set_all_assignments: permission denied"):
            _ = self.alert(spare_left=0)
            _ = self.alert(self.now + timedelta(minutes=2), spare_left=0)
        push = self.zero_pushes()[-1]
        self.assertEqual((push.id, push.values), ("quota.codex_refused", {"account": "codex1"}))
        self.assertEqual(len(self.zero_pushes()), 1)
        self.assertNotIn("agents_set_all_assignments", push.message)
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {})["codex1"]["notice"]["id"], "quota.codex_refused")
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")

    def test_zero_refusal_waits_while_the_picker_finds_a_codex_account(self) -> None:
        _ = self.note(1, "off")
        self.swap.side_effect = accounts.AccountsError("fixture move failed")
        with mock.patch.object(quota_alert, "edit_registry", return_value="fixture switch failed"):
            _ = self.alert(spare_left=50)
            _ = self.alert(self.now + timedelta(minutes=2), spare_left=50)
            self.assertEqual(self.zero_pushes(), [])
            with quota_alert.state_file() as state:
                self.assertEqual(state.get("codex_zero", {})["codex1"]["phone"], "due")
            _ = self.alert(self.now + timedelta(minutes=4), spare_left=0)
            _ = self.alert(self.now + timedelta(minutes=6), spare_left=0)
        self.swap.assert_called_once()
        self.assertEqual([push.id for push in self.zero_pushes()], ["quota.codex_refused"])

    def test_pending_refusal_waits_when_saved_usage_shows_the_selected_account_recovered(self) -> None:
        _ = self.note(1, "off")
        self.phone.return_value = quota_alert.PushFailed("offline")
        with mock.patch.object(quota_alert, "edit_registry", return_value="fixture switch failed"):
            _ = self.alert(balance="0")
        self.assertEqual([push.id for push in self.zero_pushes()], ["quota.codex_refused"])
        self.phone.reset_mock()
        self.phone.return_value = quota_alert.PushSent()

        retry = self.now + timedelta(minutes=2)
        recovered = self.readings(retry, left=50, balance="0")
        usage_store.save([checked.report for checked in recovered.checked_homes], retry)
        no_reports = quota_alert.CodexAlertPassReadings(recovered.workers, recovered.selected_account, ())
        with mock.patch.object(self, "readings", return_value=no_reports):
            _ = self.alert(retry)

        self.assertEqual(self.zero_pushes(), [])
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {})["codex1"]["phone"], "due")

    def test_pending_refusal_uses_the_balance_when_credits_are_on(self) -> None:
        _ = self.note(1, "off")
        self.phone.return_value = quota_alert.PushFailed("offline")
        with mock.patch.object(quota_alert, "edit_registry", return_value="fixture switch failed"):
            _ = self.alert(balance="0")
        self.assertEqual([push.id for push in self.zero_pushes()], ["quota.codex_refused"])
        self.phone.reset_mock()
        self.phone.return_value = quota_alert.PushSent()

        _ = self.note(1, "on")
        _ = self.alert(self.now + timedelta(minutes=2), balance="5")
        self.assertEqual(self.zero_pushes(), [])
        retry = self.now + timedelta(minutes=4)
        _ = self.alert(retry, balance="0")

        self.assertEqual([push.id for push in self.zero_pushes()], ["quota.codex_refused"])
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {})["codex1"]["phone"], retry.isoformat())

    def test_failed_swap_keeps_accounts_diagnostics_off_the_phone(self) -> None:
        """F006: account command diagnostics belong in the journal, not on the phone."""
        _ = self.note(1, "off")
        self.select_units("claude3")
        cause = "accounts: cannot use codex2 (~/.codex): usage reading is unavailable"
        self.swap.side_effect = accounts.AccountsError(cause)
        _ = self.alert(spare_left=50)
        push = self.zero_pushes()[-1]
        self.assertEqual(push.message, "codex1 is empty; we're in self-actualize mode; worker work moves to claude3")
        self.assertEqual([entry for entry in moves.read_moves() if entry["kind"] == "no room"], [])
        self.assertTrue(any(entry["kind"] == "failed" and entry["reason"] == cause for entry in moves.read_moves()))

    def test_legacy_codex_catalog_examples_equal_notices_emitted_for_their_scenarios(self) -> None:
        """F005: reviewed example values must be the values the real alert pass emits."""
        from scripts.notify.push_texts import catalog, render_entry
        from scripts.whoami import run_out

        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        self.now = datetime(2026, 10, 14, 12, tzinfo=timezone.utc)
        owner_resets = {1: datetime(2026, 10, 20, 4, 58, tzinfo=timezone.utc),
                        2: datetime(2026, 10, 22, 11, tzinfo=timezone.utc)}
        spare_reset = datetime(2026, 10, 17, 11, tzinfo=timezone.utc)
        base_readings = self.readings
        self.select_units("claude3")
        ids = {"quota.codex_workers_moved",
               "quota.codex_workers_stay", "quota.codex_credits_forecast"}
        with mock.patch.dict(os.environ, {"USER_ZONE": "America/Curacao"}):
            for entry in catalog():
                if entry.id not in ids:
                    continue
                for example in entry.examples:
                    if example.name.startswith("manual_"):
                        continue
                    with self.subTest(id=entry.id, example=example.name):
                        quota_alert.STATE.unlink(missing_ok=True)
                        moves.store_file().unlink(missing_ok=True)
                        next_moves.next_moves_file().unlink(missing_ok=True)
                        usage_store.store_file().unlink(missing_ok=True)
                        usage_store.label_file().unlink(missing_ok=True)
                        _ = write_registry(conf.path("models"), base_text=REGISTRY)
                        self.phone.reset_mock()
                        self.relay.reset_mock()
                        self.swap.reset_mock()
                        self.swap.side_effect = None
                        source = 2 if example.name in ("codex_two", "failed_move", "unknown_use") else 1
                        target = 3 - source
                        _ = self.note(1)
                        _ = self.note(2)
                        _ = self.note(3)
                        off = entry.id in ("quota.codex_workers_moved", "quota.codex_workers_stay")
                        _ = self.note(source, "off" if off else "on")
                        accounts.set_role("workers", f"codex{source}")
                        if example.name == "queued":
                            _ = next_moves.add_next_move("workers", 1, f"codex{source}")
                        balance = "6370" if source == 1 else "2114"
                        if example.name == "unlimited":
                            balance = "unlimited"
                        unknown_balance = example.name in ("unknown", "unknown_balance")
                        no_room = example.name in ("no_room", "unknown_use")
                        target_left = 0 if source == 2 or no_room else 97
                        target_credits = "0" if no_room else "6370" if source == 2 else "2114"
                        used = 120 if source == 1 else 40
                        if example.name == "zero_use":
                            used = 0
                        observed_minutes = 20 if example.name == "unknown_use" else 60
                        numeric_balance = 6370 if source == 1 else 2114
                        _ = run_out.READINGS_LOG.write_text("".join(json.dumps({
                            "account": f"codex{source}", "at": (self.now - timedelta(minutes=age)).isoformat(),
                            "remaining": 0, "credits": numeric_balance + used * age / observed_minutes,
                        }) + "\n" for age in range(observed_minutes, -1, -10)))

                        def scenario_readings(checked: datetime, **_ignored: object) -> quota_alert.CodexAlertPassReadings:
                            readings = base_readings(checked, selected=source, balance=None if unknown_balance else balance,
                                spare_left=0, spare_accounts=((target, target_left, target_credits),))
                            for home in readings.checked_homes:
                                number = 2 if home.home.name == ".codex" else int(home.home.name.removeprefix(".codex"))
                                reset = (owner_resets[source] if number == source else
                                         spare_reset if number == 2 else owner_resets[1]
                                         if number == 1 else owner_resets[2] + timedelta(days=1))
                                left = 0 if number == source or number == 3 else target_left
                                home.report.quotas = [Quota("Weekly", 100 - left, reset)]
                                home.report.five_hour = Quota("5-hour", 0, reset)
                            return readings

                        if example.name == "failed_move":
                            self.swap.side_effect = accounts.AccountsError(
                                "accounts: cannot use codex1 (~/.codex1): usage reading is unavailable")
                        with mock.patch.object(self, "readings", side_effect=scenario_readings):
                            if entry.id == "quota.codex_credits_forecast":
                                _ = self.alert(self.now - timedelta(hours=1))
                            _ = self.alert(self.now)
                            self.phone.side_effect = None
                        if (entry.id == "quota.codex_credits_forecast"
                                and example.name != "queued" and not no_room and target_left > 0):
                            # These old examples now move to room with no notice.
                            self.swap.assert_called()
                            self.assertEqual(self.zero_pushes(), [])
                            continue
                        with quota_alert.state_file() as state:
                            episode = state.get("codex_zero", {})[f"codex{source}"]
                            if entry.id == "quota.codex_credits_forecast":
                                assert "forecast_notice" in episode
                                notice = episode["forecast_notice"]
                            else:
                                notice = episode["notice"]
                        self.assertEqual(notice["id"], entry.id)
                        if example.name == "queued":
                            self.assertNotIn("account move you queued", " ".join(notice["values"].values()))
                        else:
                            self.assertEqual(notice["values"], example.values)
                        expected_values = dict(example.values)
                        if entry.id == "quota.codex_workers_stay" and example.name == "queued":
                            expected_values["outcome"] = f"codex{source} is the current account"
                        self.assertEqual(self.zero_pushes()[-1].values, expected_values)
                        push = self.zero_pushes()[-1]
                        self.assertEqual(push, render_entry(entry, expected_values))
                        if entry.id == "quota.codex_workers_moved":
                            title = ("codex1 is out; Codex work now uses codex2" if example.name == "codex_one"
                                     else "codex2 is out; Codex now uses codex1 credits")
                            self.assertEqual(push.posted_title, title)
                            self.assertEqual(push.action, NoActionRequired())
                            self.assertEqual(push.body, "")
                            self.assertEqual(push.message, "")

    def test_credits_off_fallback_hold_uses_an_earlier_five_hour_refill(self) -> None:
        _ = self.note(1, "off")
        until = self.now + timedelta(hours=1)
        reading = self.readings(self.now, spare_left=0)
        for home in reading.checked_homes:
            home.report.five_hour = Quota("5-hour", 100, until)
        with mock.patch.object(self, "readings", return_value=reading):
            _ = self.alert(spare_left=0)
        with quota_alert.state_file() as state:
            fallback = state["fallback"]
            assert isinstance(fallback, quota_alert.AccountCodexQuotaFallback)
            self.assertEqual(fallback.hold, quota_alert.CreditsOffHold(until))
        _ = self.alert(until - timedelta(minutes=1))
        self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
        self.swap.assert_not_called()
        before_recovery = tuple(moves.read_moves())
        _ = self.alert(until, spare_left=50)
        recovery_requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(recovery_requests), 1)
        self.swap.assert_called_once_with("workers", "codex2", why="Codex has room again", cause="credits off", worker_moves="detach",
            worker_move_journal=(*before_recovery, *recovery_requests))
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")

    def test_credits_off_hold_releases_on_explicit_account_change(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_left=0)
        accounts.set_role("workers", "codex2")
        _ = self.alert(self.now + timedelta(minutes=2), selected=2, left=50)
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")
        self.swap.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertIsInstance(state["fallback"], quota_alert.NoCodexQuotaFallback)

    def test_credits_on_moves_to_included_room_before_another_accounts_credits(self) -> None:
        _ = self.alert(spare_accounts=((2, 0, "6370"), (3, 50, "0")))
        self.assertEqual(self.swap.call_args.args, ("workers", "codex3"))
        self.phone.assert_not_called()

    def test_on_credits_notice_handles_a_destination_losing_room_during_the_pass(self) -> None:
        """F009: the selected account can use paid credits when the destination loses room."""
        reason = "fixture destination lost included room"
        self.swap.side_effect = accounts.AccountsError(reason)

        with mock.patch.object(accounts, "pick", wraps=accounts.pick) as pick:
            _ = self.alert(spare_left=50)
        self.assertEqual(pick.call_count, 2)
        self.swap.assert_called_once_with("workers", "codex2",
            why="codex1 weekly usage used; move to room", cause="auto", included_only=True, worker_moves="detach")
        entries = moves.read_moves()
        requested, = [entry for entry in entries if entry["kind"] == "requested"]
        failed, = [entry for entry in entries if entry["kind"] == "failed"]
        self.assertEqual((failed["move_id"], failed["reason"]), (requested["move_id"], reason))
        push, = self.zero_pushes()
        self.assertEqual(push.id, "quota.paid_credits")
        self.assertEqual(push.title, "codex1 now spends paid credits: 6,370 left")
        self.assertEqual(push.body, "")
        self.assertEqual(quota_alert.registry_assignments()["direct"], "codex")

    def test_zero_credits_off_prefers_weekly_room_over_a_sooner_reset_on_paid_credits(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_accounts=((2, 0, "6370"), (3, 50, "0")))
        self.swap.assert_called_once_with("workers", "codex3", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        self.assertEqual(self.zero_pushes()[-1].title, "codex1 is out; Codex work now uses codex3")
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(requests), 1)
        request = requests[0]
        assert request["kind"] == "requested"
        self.assertEqual(request["to"], "codex3")

    def test_zero_credits_off_uses_a_paid_target_only_when_no_account_has_weekly_room(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_accounts=((2, 0, "6370"), (3, 0, "0")))
        self.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        push = self.zero_pushes()[-1]
        self.assertEqual(push.title, "codex1 is out; Codex now uses codex2 credits")
        self.assertEqual(push.values["funding"], "its own paid credits")

    def test_credits_off_prefers_both_windows_with_room_over_weekly_room_funded_by_credits(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_accounts=((2, 50, "6370"), (3, 40, "0")), spare_five_hour=((2, 0), (3, 100)))
        self.swap.assert_called_once_with("workers", "codex3", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        push = self.zero_pushes()[-1]
        self.assertEqual(push.title, "codex1 is out; Codex work now uses codex3")
        self.assertEqual(push.values["funding"], "40% weekly usage left")

    def test_weekly_room_with_no_five_hour_allowance_is_described_as_paid_funding(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_accounts=((2, 50, "6370"), (3, 0, "0")), spare_five_hour=((2, 0),))
        push = self.zero_pushes()[-1]
        self.assertEqual(push.title, "codex1 is out; Codex now uses codex2 credits")
        self.assertEqual(push.values["funding"], "its own paid credits")
        self.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(requests), 1)
        request = requests[0]
        assert request["kind"] == "requested"
        self.assertEqual(request.get("cause"), "credits off")

    def test_zero_reads_the_selected_accounts_setting(self) -> None:
        _ = self.note(2, "off")
        _ = self.alert()
        self.swap.assert_not_called()
        self.assertEqual(self.zero_pushes()[-1].title, "codex1 now spends paid credits: 6,370 left")
        for queued, credit_accounts, kept in (
                (False, frozenset({"codex1", "codex3", "codex2"}), "codex2 codex3"),
                (True, frozenset({"codex1"}), "none")):
            with self.subTest(queued=queued):
                quota_alert.STATE.unlink()
                self.phone.reset_mock()
                no_room = accounts.NoAccountWithRoom(accounts.NoResetKnown(), ())
                with (mock.patch.object(agent_accounts, "codex_credit_accounts",
                                        side_effect=[credit_accounts, conf.Unusable("second read")]) as read,
                      mock.patch.object(quota_alert, "_zero_destination", return_value=no_room),
                      mock.patch.object(quota_alert, "workers_entry_pending", return_value=queued)):
                    _ = self.alert()
                read.assert_called_once_with()
                push = self.zero_pushes()[-1]
                self.assertEqual(push.id, "quota.paid_credits_queued" if queued else "quota.paid_credits")
                self.assertEqual(push.values["credit_accounts"], kept)

    def test_unknown_selected_identity_preserves_an_open_zero_episode_without_resending_it(self) -> None:
        _ = self.alert()
        with quota_alert.state_file() as state:
            original = state.get("codex_zero", {})["codex1"].copy()
        reading = self.readings(self.now + timedelta(minutes=2))
        assert isinstance(reading.workers, accounts.CodexWorkersAccount)
        unknown = quota_alert.CodexAlertPassReadings(reading.workers,
            agent_accounts.UnknownCodexAccount(reading.workers.home, "sign-in temporarily unreadable"), reading.checked_homes)
        with mock.patch.object(self, "readings", return_value=unknown):
            _ = self.alert(self.now + timedelta(minutes=2))
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {})["codex1"], original)
        _ = self.alert(self.now + timedelta(minutes=4))
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (1, 0))

    def test_zero_reading_without_a_timezone_on_its_reset_opens_no_episode(self) -> None:
        reading = self.readings(self.now)
        for home in reading.checked_homes:
            home.report.quotas = [Quota("Weekly", 100, (self.now + timedelta(days=2)).replace(tzinfo=None))]
        with mock.patch.object(self, "readings", return_value=reading):
            _ = self.alert()
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {}), {})
        self.swap.assert_not_called()
        self.phone.assert_not_called()

    def test_zero_edited_from_credits_on_to_off_moves_once_on_the_next_pass_without_forecasts(self) -> None:
        _ = self.alert()
        opening = self.zero_pushes()[-1]
        _ = self.note(1, "off")
        _ = self.alert(self.now + timedelta(minutes=2), spare_left=50)
        self.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        with quota_alert.state_file() as state:
            forecast_at = state.get("codex_zero", {})["codex1"]["forecast_at"]
        requests = [entry for entry in moves.read_moves() if entry["kind"] == "requested"]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get("cause"), "credits off")
        for minutes in (4, 60, 120):
            _ = self.alert(self.now + timedelta(minutes=minutes))
        self.swap.assert_called_once()
        self.assertEqual(len([entry for entry in moves.read_moves() if entry["kind"] == "requested"]), 1)
        pushes = [cast(RenderedPush, call.args[0]) for call in self.phone.call_args_list]
        self.assertEqual(sum(push.id == opening.id for push in pushes), 1)
        self.assertFalse(any("forecast" in push.id for push in pushes))
        with quota_alert.state_file() as state:
            episode = state.get("codex_zero", {})["codex1"]
            self.assertEqual(episode["credits"], "off")
            self.assertEqual(episode["forecast_at"], forecast_at)
            self.assertNotIn("forecast_phone", episode)

    def test_zero_edited_from_on_to_off_without_room_switches_to_claude_on_the_next_pass(self) -> None:
        _ = self.alert(spare_left=0)
        _ = self.note(1, "off")
        with mock.patch.object(quota_alert, "switch_to_claude", wraps=quota_alert.switch_to_claude) as fallback:
            _ = self.alert(self.now + timedelta(minutes=2), spare_left=0)
            fallback.assert_called_once()
            self.assertEqual(quota_alert.registry_assignments()["direct"], "claude")
            _ = self.alert(self.now + timedelta(hours=1), spare_left=0)
            fallback.assert_called_once()
        self.swap.assert_not_called()
        self.assertEqual(len(self.zero_pushes()), 1)
        with quota_alert.state_file() as state:
            self.assertNotIn("forecast_phone", state.get("codex_zero", {})["codex1"])

    def test_credit_edit_after_workers_move_does_not_start_a_forecast_or_another_move(self) -> None:
        _ = self.note(1, "off")
        _ = self.alert(spare_left=50)
        accounts.set_role("workers", "codex2")
        _ = self.note(1, "on")
        for minutes in (2, 60, 120):
            _ = self.alert(self.now + timedelta(minutes=minutes), selected=2, left=50)
        self.swap.assert_called_once_with("workers", "codex2", why="codex1 weekly usage used; credits off", cause="credits off", worker_moves="detach")
        self.assertEqual(len(self.zero_pushes()), 1)
        self.relay.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertNotIn("codex1", state.get("codex_zero", {}))

    def test_zero_does_not_open_from_a_stale_selected_snapshot(self) -> None:
        readings = self.readings(self.now)
        note = self.note(1)
        _ = quota_alert.alert([note], self.now + timedelta(minutes=10, seconds=1),
            selection=ClaudeAccountsInUse(agent_accounts.UnreadableIdentity(Path.home() / ".claude", "fixture identity unavailable"), False, (), frozenset()),
            codex_readings=readings)
        self.phone.assert_not_called()
        self.relay.assert_not_called()
        self.swap.assert_not_called()
        with quota_alert.state_file() as state:
            self.assertEqual(state.get("codex_zero", {}), {})

    def test_zero_opening_names_unlimited_or_unknown_balance(self) -> None:
        for balance, title in (
            ("unlimited", "codex1 now spends paid credits: no limit"),
            (None, "codex1 uses credits: balance unknown"),
        ):
            with self.subTest(balance=balance):
                quota_alert.STATE.unlink(missing_ok=True)
                self.phone.reset_mock()
                _ = self.alert(balance=balance)
                self.assertEqual(self.zero_pushes()[-1].title, title)
                self.assertEqual(self.zero_pushes()[-1].body, "")

    def test_zero_enters_from_a_low_episode_without_restored_acknowledgement_or_repeats(self) -> None:
        _ = self.alert(left=1)
        with quota_alert.state_file() as state:
            self.assertIn("codex1", state["episodes"])
        self.phone.reset_mock()
        self.relay.reset_mock()
        _ = self.alert(self.now + timedelta(minutes=2))
        _ = self.alert(self.now + timedelta(minutes=32))
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (1, 0))
        self.assertFalse(any("Quota restored:" in text or "/quota_ack" in text for text in self.relayed_texts()))
        with quota_alert.state_file() as state:
            self.assertIn("codex1", state["episodes"])

    def test_zero_closes_silently_after_recovery_swap_away_or_weekly_reset(self) -> None:
        for close in ("recovered", "swapped", "reset"):
            with self.subTest(close=close):
                quota_alert.STATE.unlink(missing_ok=True)
                accounts.set_role("workers", "codex1")
                _ = self.alert()
                self.phone.reset_mock()
                self.relay.reset_mock()
                if close == "recovered":
                    _ = self.alert(self.now + timedelta(minutes=2), left=80)
                elif close == "swapped":
                    accounts.set_role("workers", "codex2")
                    _ = self.alert(self.now + timedelta(minutes=2), selected=2, left=80)
                else:
                    _ = self.alert(self.now + timedelta(days=2))
                self.phone.assert_not_called()
                self.relay.assert_not_called()
                with quota_alert.state_file() as state:
                    self.assertNotIn("codex1", state.get("codex_zero", {}))

    def test_zero_forecasts_at_an_hour_and_only_the_first_forecast_goes_to_the_phone(self) -> None:
        _ = self.alert()
        self.phone.reset_mock()
        self.relay.reset_mock()
        self.spend_one_credit_per_minute(60)
        _ = self.alert(self.now + timedelta(minutes=58), balance="6310")
        self.phone.assert_not_called()
        self.relay.assert_not_called()
        log = self.alert(self.now + timedelta(hours=1), balance="6310")
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (1, 0))
        push = self.zero_pushes()[-1]
        self.assertTrue(any(push.body in line for line in log), log)
        run_out = self.now + timedelta(hours=1, minutes=6310)
        self.assertEqual(push.title, "codex1 is running on paid credits")
        self.assertEqual(push.message, f"6,310 credits left; they run out about {run_out:%a %H:%M}.")
        self.assertIn("Claude", push.values["destination"])
        self.assertEqual(self.relayed_texts(), [])
        self.spend_one_credit_per_minute(120)
        _ = self.alert(self.now + timedelta(hours=2), balance="6250")
        _ = self.alert(self.now + timedelta(hours=2, minutes=2), balance="6250")
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (1, 0))

    def test_zero_first_forecast_phone_failure_retries_without_an_extra_forecast_relay(self) -> None:
        _ = self.alert()
        self.phone.reset_mock()
        self.relay.reset_mock()
        self.phone.side_effect = [quota_alert.PushFailed("offline"), quota_alert.PushSent()]
        self.history([(0, 6370), (60, 6370)])
        _ = self.alert(self.now + timedelta(hours=1))
        _ = self.alert(self.now + timedelta(hours=1, minutes=2))
        _ = self.alert(self.now + timedelta(hours=1, minutes=4))
        self.assertEqual((len(self.zero_pushes()), self.relay.call_count), (2, 0))
        self.assertEqual(self.zero_pushes()[-1].message, "6,370 credits left; none used in the last hour.")

    def test_zero_forecast_names_unknown_usage_when_observations_do_not_cover_the_hour(self) -> None:
        _ = self.alert()
        self.phone.reset_mock()
        self.history([(40, 6370), (60, 6360)])
        _ = self.alert(self.now + timedelta(hours=1), balance="6360")
        self.assertEqual(self.zero_pushes()[-1].message, "6,360 credits left; the run-out time is unknown.")

    def test_zero_forecast_uses_the_observed_half_hour_for_its_run_out_rate(self) -> None:
        _ = write_config_fixture(conf.path("accounts"), "rate.lookback_minutes=60\n")
        _ = self.alert()
        self.phone.reset_mock()
        # Skip the empty balance and the purchase in the first half hour.
        self.history([(0, 0), (15, 0), (30, 120), (40, 110), (50, 100), (60, 90)])
        with mock.patch.dict(os.environ, {"USER_ZONE": "America/Phoenix"}):
            _ = self.alert(self.now + timedelta(hours=1), balance="90")
        run_out = self.now + timedelta(hours=2, minutes=30) - timedelta(hours=7)
        self.assertEqual(self.zero_pushes()[-1].message, f"90 credits left; they run out about {run_out:%a %H:%M}.")

    def test_zero_forecast_names_unlimited_and_unknown_current_credit_balances(self) -> None:
        for balance, expected in (
            ("unlimited", "Paid credits have no limit."),
            (None, "No credit balance; the run-out time is unknown."),
        ):
            with self.subTest(balance=balance):
                quota_alert.STATE.unlink(missing_ok=True)
                usage_store.store_file().unlink(missing_ok=True)
                _ = self.alert()
                self.phone.reset_mock()
                _ = self.alert(self.now + timedelta(hours=1), balance=balance)
                self.assertEqual(self.zero_pushes()[-1].message, expected)


if __name__ == "__main__":
    _ = unittest.main()
