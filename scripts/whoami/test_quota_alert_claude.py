"""Quota alerts: claude."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import unittest
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from collections.abc import Generator, Mapping
from types import SimpleNamespace
from typing import cast
from unittest import mock

from scripts.lib import conf
from scripts.lib.process_stop import ProcessLifetime
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import codex_hard_stop, staff
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop, write_process
from scripts.whoami import quota_alert_test_support as support
from scripts.whoami import quota_alert
from scripts.whoami import agent_accounts
from scripts.whoami.agent_accounts import ClaudeAccountsInUse, Quota, Report
from scripts.whoami import agent_notes
from scripts.whoami import session_table
from scripts.whoami import note_file
from scripts.whoami import account
from scripts.whoami import usage_store
from scripts.whoami.account_test_support import create_claude_account
from scripts.whoami.note_file import read_note
from scripts.accounts import accounts, moves, next_moves, refusals, role_map
from scripts.notify.user_action import ActionRequired
from scripts.whoami.quota_alert_test_support import Notes

setUpModule = support.setUpModule


class QuotaFixtureTests(unittest.TestCase):
    def test_class_setup_uses_the_seed_config_folder(self) -> None:
        class Fixture(support.SeededQuotaReminderFixture):
            pass

        paths: list[Path] = []

        def record_config_path(_fixture: support.QuotaReminderFixture) -> None:
            paths.append(conf.path("showrunners"))

        self.addCleanup(Fixture.doClassCleanups)
        with mock.patch.object(support.QuotaReminderFixture, "prepare_files", new=record_config_path):
            Fixture.setUpClass()

        self.assertEqual(paths, [Fixture.seed / "config" / "showrunners.conf"])


class QuotaAlertTests(support.SeededQuotaReminderFixture):
    def claude_zero_fixture(self, credit_accounts: str, *, left: float = 0,
                            at: datetime | None = None, reset: datetime | None = None
                            ) -> tuple[quota_alert.AgentNote, agent_accounts.NumberedAccount, ClaudeAccountsInUse]:
        _ = write_config_fixture(conf.path("accounts"), f"claude_credit_accounts={credit_accounts}\n")
        label, login = "claude3", "empty@example.invalid"
        create_claude_account(label, login)
        home = accounts.account_dir(label)
        note = self.note(f"{label}.md", "active", str(left), login=login)
        owner = agent_accounts.NumberedAccount(label, home, login)
        usage_store.save([Report("Claude", email=login, quotas=[
            Quota("Weekly", 100 - left, reset or self.now + timedelta(days=2))])], at or self.now)
        selection = ClaudeAccountsInUse(owner, True, (), frozenset({login}))
        return note, owner, selection

    def linked_implicit_home(self, directory: Path, login: str) -> Path:
        home = self.root / "alternate-home"
        home.mkdir()
        (home / ".claude").symlink_to(directory, target_is_directory=True)
        _ = (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
        return home

    def test_claude_weekly_zero_moves_with_the_prepared_entry(self) -> None:
        note, owner, selection = self.claude_zero_fixture("none")
        target, login = "claude2", "target@example.invalid"
        create_claude_account(target, login)
        usage_store.save([Report("Claude", email=login, quotas=[
            Quota("Weekly", 10, self.now + timedelta(days=2))])], self.now)
        target_home = accounts.account_dir(target)
        _ = (target_home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture", "expiresAt": int((self.now + timedelta(days=1)).timestamp() * 1000)}}))
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        _ = accounts.set_group_account("showrunners", owner.label, why="fixture", now=self.now)
        entry = next_moves.ClaudeGroupMove("fixture", "units", 0, next_moves.FixedHold(0), target, self.now)
        next_moves.write_next_moves((entry,))
        member = accounts.LiveGroupMember("fixture-session", "fixture", "units", owner.home)
        staff_row = staff.StaffRow(staff.StaffId("fixture-staff"), "unit", member.name, staff.STAFF_ROOT,
                                   current_session=staff.StaffId(member.session_id))
        progress = moves.MoveProgress("fixture-batch", "units", target, "fixture", moves.MoveInitiator.AUTOMATIC, self.now, (
            moves.MoveMemberProgress(moves.MoveMember(staff_row.id, member.name), moves.MemberMoving(self.now, target),
                                     moves.MoveMemberKind.STAFF),
            moves.MoveMemberProgress(moves.MoveMember("queued-session", "queued"), moves.MoveQueued()),
            moves.MoveMemberProgress(moves.MoveMember("failed-session", "failed"),
                                     moves.MemberMoveFailed(self.now, timedelta(), "fixture failure")),
        ))

        @contextmanager
        def pin(process: ProcessLifetime) -> Generator[int]:
            yield process.pid

        sessions = {2001: member.session_id, 2002: "showrunner-session", 2003: "failed-session", 2004: "queued-session"}
        observer = mock.Mock(poll=mock.Mock(return_value=[(2002, select.POLLIN), (2003, select.POLLIN)]))
        with (isolated_hard_stop() as proc,
              mock.patch.object(accounts, "live_group_members", return_value={"units": [member]}),
              mock.patch.object(accounts, "move_sessions", return_value=()) as move,
              mock.patch.object(moves, "read_move_progress", return_value=(progress,)),
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((staff_row,))),
              mock.patch.object(staff, "runtime_id", side_effect=sessions.__getitem__),
              mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send,
              mock.patch.object(select, "poll", return_value=observer)):
            for pid in sessions:
                _ = write_process(proc, pid, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(owner.home))
            _ = self.alert([note], self.now, selection=selection)
        move.assert_called_once_with(("fixture-session",), target, why=f"{owner.label} at 0%", cause="auto",
                                     intent=moves.SelectedGroupMove("units", mock.ANY, mock.ANY))
        self.assertCountEqual(send.call_args_list, [mock.call(2002, signal.SIGKILL), mock.call(2003, signal.SIGKILL)])
        self.assertEqual(accounts.group_accounts().get("units"), target)
        self.assertEqual(accounts.group_accounts().get("showrunners"), owner.label)
        self.assertEqual(next_moves.read_next_moves(), ())

    def test_claude_weekly_zero_stops_and_records_only_the_exhausted_account(self) -> None:
        note, owner, selection = self.claude_zero_fixture("claude2")
        other = self.root / "other-home"
        other.mkdir()
        stopped: list[int] = []

        @contextmanager
        def pin(process: ProcessLifetime) -> Generator[int]:
            self.assertEqual(process, ProcessLifetime(2001, "2001"))
            yield 51

        def send(descriptor: int, sent: signal.Signals) -> None:
            self.assertEqual(sent, signal.SIGKILL)
            saved = cast(quota_alert.StoredState, json.loads(quota_alert.STATE.read_text()))
            request, = saved.get("weekly_zero_stop_cleanups", {}).values()
            self.assertEqual(request, {"agent": "claude", "home": str(owner.home), "workers": [],
                                       "awaiting_exit": [{"pid": 2001, "start": "2001"}]})
            stopped.append(descriptor)

        with isolated_hard_stop() as proc:
            environment = b"CLAUDE_CONFIG_DIR=" + os.fsencode(owner.home)
            _ = write_process(proc, 2001, 1, b"/opt/claude", environment)
            _ = write_process(proc, 2002, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(other))
            _ = write_process(proc, 2003, 1, b"/opt/codex", environment)
            observer = mock.Mock(register=mock.Mock(), unregister=mock.Mock(),
                                 poll=mock.Mock(return_value=[(51, select.POLLIN)]))
            with (mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
                  mock.patch.object(signal, "pidfd_send_signal", side_effect=send, create=True),
                  mock.patch.object(select, "poll", return_value=observer),
                  redirect_stdout(StringIO()) as log):
                _ = self.alert([note], self.now, selection=selection)
            self.assertIn(f"quota-alert: sent SIGKILL to pid 2001 for {owner.label}.", log.getvalue())
        self.assertEqual(stopped, [51])
        self.assertEqual(self.broadcasts.stops, [])

    def test_natedev_protects_mac_members_only_after_the_prepared_selection(self) -> None:
        from scripts.accounts import refusal_watch

        note, owner, _local_selection = self.claude_zero_fixture("none")
        selection = ClaudeAccountsInUse(agent_accounts.UnreadableIdentity(self.root / ".claude", "fixture"),
                                        False, (), frozenset())
        target = "claude2"
        create_claude_account(target, "target@example.invalid")
        unit = staff.StaffRow(staff.StaffId("unit-row"), "unit", "unit", staff.STAFF_ROOT,
                              current_session=staff.StaffId("unit-session"))
        queued = next_moves.ClaudeGroupMove("fixture", "units", 0, next_moves.FixedHold(0), target, self.now)
        next_moves.write_next_moves((queued,))

        for prepared in (False, True):
            _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
            requests: list[codex_hard_stop.MacClaudeStopRequest] = []

            def decide(_now: datetime, *, moved_groups: frozenset[role_map.ClaudeGroup],
                       source_readings: Mapping[str, refusals.FreshReading]) -> list[str]:
                self.assertNotIn("units", moved_groups)
                self.assertEqual(source_readings[owner.label].weekly.left, 0)
                if prepared:
                    _ = accounts.set_group_account("units", target, why="fixture", now=self.now,
                                                   origin=accounts.AutoOrigin())
                return []

            def mac(arguments: tuple[str, ...], *, machine: str, lease: role_map.RequestChannelLease) -> str:
                self.assertEqual(machine, "mac")
                self.assertGreater(lease.seconds, 0)
                action, payload = arguments
                self.assertEqual(action, "claude-stop-local")
                requests.append(codex_hard_stop.MacClaudeStopRequest.decode(payload))
                return '{"killed":[],"failures":[],"awaiting_exit":[],"unverified":[]}'

            with (self.subTest(prepared=prepared),
                  mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
                  mock.patch.object(refusal_watch, "run_auto_moves", side_effect=decide) as move,
                  mock.patch.object(accounts, "read_mac_claude_weekly", return_value={}),
                  mock.patch.object(role_map, "ssh_role_map", side_effect=mac),
                  mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((unit,))),
                  mock.patch.object(codex_hard_stop, "stop_live") as local_stop):
                self.assertEqual(quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now), [])
            move.assert_called_once()
            local_stop.assert_not_called()
            self.assertEqual([request.home_name for request in requests], [".claude3", ".claude"])
            expected: frozenset[str] = frozenset((unit.id, unit.current_session)) if prepared else frozenset()
            self.assertEqual([request.protection.sessions for request in requests], [expected, expected])
            self.assertEqual([request.weekly_zero.login for request in requests], [owner.login, owner.login])

    def test_mac_stop_claims_only_the_groups_on_the_empty_account_and_retries_after_no_reply(self) -> None:
        note, owner, selection = self.claude_zero_fixture("none")
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        create_claude_account("claude2", "other@example.invalid")
        _ = accounts.set_group_account("showrunners", "claude2", why="fixture", now=self.now)
        requests: list[str] = []

        def assert_claims() -> None:
            with self.assertRaises(accounts.GroupMoveBusy), accounts.claim_group_selection("units"):
                self.fail("The units claim was released before the Mac stop.")
            self.assertEqual(moves.group_lock_holder("units"), "the quota check")
            for group in ("showrunners", "producers"):
                with accounts.claim_group_selection(group):
                    pass

        def stop_live(_home: agent_accounts.ClaudeConfigHome, *_args: object, **_options: object) -> codex_hard_stop.HardStopReport:
            assert_claims()
            return codex_hard_stop.HardStopReport((), ())

        local_stop = mock.Mock(side_effect=stop_live)

        def mac(arguments: tuple[str, ...], *, machine: str, lease: role_map.RequestChannelLease) -> str:
            self.assertEqual(machine, "mac")
            request = codex_hard_stop.MacClaudeStopRequest.decode(arguments[1])
            requests.append(request.home_name)
            self.assertEqual(local_stop.call_count, 1 if len(requests) == 1 else 2)
            self.assertEqual(local_stop.call_args.args, (agent_accounts.claude_home_for_directory(owner.home),))
            assert_claims()
            if len(requests) == 1:
                raise subprocess.TimeoutExpired("fixture Mac stop", lease.seconds)
            return '{"killed":[],"failures":[],"awaiting_exit":[],"unverified":[]}'

        with (mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
              mock.patch.object(accounts, "read_mac_claude_weekly", return_value={}),
              mock.patch.object(role_map, "ssh_role_map", side_effect=mac),
              mock.patch.object(codex_hard_stop, "stop_live", local_stop)):
            self.assertEqual(quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now),
                             ["quota-alert: claude3: Mac stop not confirmed for .claude3; retry next pass."])
            self.assertEqual(quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now), [])
        self.assertEqual(requests, [".claude3", ".claude3", ".claude"])
        for group in accounts.CLAUDE_GROUPS:
            with accounts.claim_group_selection(group):
                pass

    def test_mac_only_zero_drives_the_prepared_move_and_the_stop(self) -> None:
        note, owner, selection = self.claude_zero_fixture("none")
        alternate = self.linked_implicit_home(owner.home, owner.login)
        target = "claude2"
        target_login = "target@example.invalid"
        create_claude_account(target, target_login)
        target_home = accounts.account_dir(target)
        _ = (target_home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture", "expiresAt": int((self.now + timedelta(days=1)).timestamp() * 1000)}}))
        reset = (self.now + timedelta(days=2)).isoformat()
        week = usage_store.StoredWindow(left=0, at=self.now.isoformat(), resets=reset)
        usage_store.write({target_login: {"weekly": {**week, "left": 90}}})
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        entry = next_moves.ClaudeGroupMove("fixture", "units", 0, next_moves.FixedHold(0), target, self.now)
        next_moves.write_next_moves((entry,))
        member = accounts.LiveGroupMember("fixture-session", "fixture", "units", owner.home)
        unit = staff.StaffRow(staff.StaffId("unit-row"), "unit", member.name, staff.STAFF_ROOT,
                              current_session=staff.StaffId(member.session_id))
        requests: list[codex_hard_stop.MacClaudeStopRequest] = []

        def mac(arguments: tuple[str, ...], *, machine: str, lease: role_map.RequestChannelLease) -> str:
            self.assertEqual(machine, "mac")
            self.assertEqual(lease.seconds, timedelta(days=2).total_seconds())
            self.assertEqual(accounts.group_accounts().get("units"), target)
            requests.append(codex_hard_stop.MacClaudeStopRequest.decode(arguments[1]))
            return '{"killed":[],"failures":[],"awaiting_exit":[],"unverified":[]}'

        with (isolated_hard_stop() as proc,
              mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
              mock.patch.object(accounts, "read_mac_claude_weekly", return_value={owner.login: {"weekly": week}}),
              mock.patch.object(role_map, "ssh_role_map", side_effect=mac),
              mock.patch.object(accounts, "live_group_members", return_value={"units": [member]}),
              mock.patch.object(accounts, "move_sessions", return_value=()) as move,
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((unit,))),
              mock.patch.object(codex_hard_stop, "stop_live", return_value=codex_hard_stop.HardStopReport((), ())) as local_stop):
            _ = write_process(proc, 2001, 1, b"/opt/claude", b"HOME=" + os.fsencode(alternate))
            log = quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now)
        self.assertEqual(log, [f"units: auto: fixture; move from {owner.label} to {target}"])
        move.assert_called_once()
        self.assertEqual([call.args[0] for call in local_stop.call_args_list], [
            agent_accounts.claude_home_for_directory(owner.home),
            agent_accounts.ClaudeConfigHome(alternate / ".claude", agent_accounts.ClaudeConfigLayout.IMPLICIT),
        ])
        self.assertEqual([item.home_name for item in requests], [f".{owner.label}", ".claude"])
        self.assertEqual([item.weekly_zero.observed_at for item in requests], [self.now] * 2)
        self.assertEqual([item.protection.sessions for item in requests], [frozenset((unit.id, unit.current_session))] * 2)
        self.assertNotIn(owner.login, usage_store.load())

    def test_freshest_nonzero_on_either_machine_prevents_a_move_and_stop(self) -> None:
        from scripts.accounts import refusal_watch

        note, owner, selection = self.claude_zero_fixture("none")
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        earlier = (self.now - timedelta(seconds=20)).isoformat()
        latest = self.now.isoformat()
        resets = (self.now + timedelta(days=2)).isoformat()
        for local_at, local_left, mac_at, mac_left in (
            (earlier, 0, latest, 25),
            (latest, 25, earlier, 0),
            (latest, 0, latest, 25),
        ):
            local_week = usage_store.StoredWindow(left=local_left, at=local_at, resets=resets)
            mac_week = usage_store.StoredWindow(left=mac_left, at=mac_at, resets=resets)
            usage_store.write({owner.login: {"weekly": local_week}})
            with (self.subTest(local=local_week, mac=mac_week),
                  mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
                  mock.patch.object(accounts, "read_mac_claude_weekly", return_value={owner.login: {"weekly": mac_week}}),
                  mock.patch.object(refusal_watch, "run_auto_moves") as move,
                  mock.patch.object(role_map, "ssh_role_map") as stop_mac,
                  mock.patch.object(codex_hard_stop, "stop_live") as stop_local):
                self.assertEqual(quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now), [])
                move.assert_not_called()
                stop_mac.assert_not_called()
                stop_local.assert_not_called()

    def test_failed_mac_usage_read_leaves_local_stops_enabled(self) -> None:
        note, _owner, selection = self.claude_zero_fixture("none")
        with (mock.patch.object(accounts, "is_mac_stop_authority", return_value=True),
              mock.patch.object(accounts, "read_mac_claude_weekly", side_effect=OSError("fixture offline")),
              mock.patch.object(role_map, "ssh_role_map") as stop_mac,
              mock.patch.object(codex_hard_stop, "stop_live", return_value=codex_hard_stop.HardStopReport((), ())) as stop_local):
            self.assertEqual(quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now),
                             ["quota-alert: Mac Claude usage unavailable; Mac stops deferred until the next pass."])
        stop_mac.assert_not_called()
        stop_local.assert_called_once()

    def test_mac_has_no_local_claude_credit_decision_pass(self) -> None:
        note, _owner, selection = self.claude_zero_fixture("none")
        with (mock.patch.object(quota_alert, "sys", SimpleNamespace(platform="darwin")),
              mock.patch.object(role_map, "is_role_map_host", return_value=False),
              mock.patch.object(role_map, "ssh_role_map") as transport,
              mock.patch.object(codex_hard_stop, "stop_live") as local_stop):
            self.assertEqual(quota_alert.enforce_claude_credit_use([note], selection, clock=lambda: self.now), [])
        transport.assert_not_called()
        local_stop.assert_not_called()

    def test_explicit_default_claude_folder_uses_its_own_sign_in_for_launch_and_stop(self) -> None:
        note, owner, _ = self.claude_zero_fixture("claude2")
        implicit_login = "implicit@example.invalid"
        _ = self.note("claude2.md", "active", "100", login=implicit_login)
        home = accounts.main_config_dir()
        home.mkdir(exist_ok=True)
        for config, login in ((home.parent / ".claude.json", implicit_login), (home / ".claude.json", owner.login)):
            _ = config.write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
        selection = ClaudeAccountsInUse(accounts.account_identity(home), True, (), frozenset())

        with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(home)}),
              mock.patch.object(accounts, "launch_shell_environment", return_value={}),
              mock.patch.object(accounts, "_launch_program", return_value="/fixture/claude"),
              mock.patch.object(accounts, "_exec_agent", return_value=0) as execute,
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(accounts.main(["exec", "--bare", "claude"]), 2)
            self.assertIn(f"{owner.label} has credit use off", errors.getvalue())
            execute.assert_not_called()

        @contextmanager
        def pin(process: ProcessLifetime) -> Generator[int]:
            yield process.pid

        observer = mock.Mock(poll=mock.Mock(return_value=[(2001, select.POLLIN)]))
        with (isolated_hard_stop() as proc,
              mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send,
              mock.patch.object(select, "poll", return_value=observer)):
            _ = write_process(proc, 2001, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(home))
            _ = write_process(proc, 2002, 1, b"/opt/claude", b"HOME=" + os.fsencode(home.parent))
            _ = self.alert([note], self.now, selection=selection)
        send.assert_called_once_with(2001, signal.SIGKILL)

    def test_claude_weekly_zero_stops_linked_implicit_home_with_credits_off(self) -> None:
        note, owner, _ = self.claude_zero_fixture("none")
        alternate = self.linked_implicit_home(owner.home, owner.login)
        selection = ClaudeAccountsInUse(accounts.account_identity(accounts.main_config_dir()), True, (), frozenset())
        observer = mock.Mock(poll=mock.Mock(return_value=[(2001, select.POLLIN)]))
        with (isolated_hard_stop() as proc,
              mock.patch.object(codex_hard_stop, "pin_process", return_value=nullcontext(2001)) as pin,
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send,
              mock.patch.object(select, "poll", return_value=observer)):
            _ = write_process(proc, 2001, 1, b"/opt/claude", b"HOME=" + os.fsencode(alternate))
            _ = self.alert([note], self.now, selection=selection)
        pin.assert_called_once_with(ProcessLifetime(2001, "2001"))
        send.assert_called_once_with(2001, signal.SIGKILL)

    def test_claude_weekly_zero_spares_linked_implicit_home_with_credits_on(self) -> None:
        note, owner, selection = self.claude_zero_fixture("claude2")
        paid_login = "paid@example.invalid"
        paid_note = self.note("claude2.md", "active", "0", login=paid_login)
        usage_store.save([Report("Claude", email=paid_login, quotas=[Quota("Weekly", 100,
            self.now + timedelta(days=2))])], self.now)
        alternate = self.linked_implicit_home(owner.home, paid_login)
        observer = mock.Mock(poll=mock.Mock(return_value=[(2001, select.POLLIN)]))
        with (isolated_hard_stop() as proc,
              mock.patch.object(codex_hard_stop, "pin_process", return_value=nullcontext(2001)) as pin,
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send,
              mock.patch.object(select, "poll", return_value=observer)):
            _ = write_process(proc, 2001, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(owner.home))
            _ = write_process(proc, 2002, 1, b"/opt/claude", b"HOME=" + os.fsencode(alternate))
            _ = self.alert([note, paid_note], self.now, selection=selection)
        pin.assert_called_once_with(ProcessLifetime(2001, "2001"))
        send.assert_called_once_with(2001, signal.SIGKILL)

    def test_busy_claude_group_defers_only_its_members_before_claims_are_published(self) -> None:
        note, owner, selection = self.claude_zero_fixture("none")
        create_claude_account("claude2", "target@example.invalid")
        _ = write_config_fixture(conf.path("shutdown"), "# whole: 1..\nkill_grace_seconds=2\n")
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        unit = staff.StaffRow(staff.StaffId("unit-row"), "unit", "unit", staff.STAFF_ROOT,
                              current_session=staff.StaffId("unit-session"))
        runner = staff.StaffRow(staff.StaffId("runner-row"), "showrunner", "runner", staff.STAFF_ROOT,
                                current_session=staff.StaffId("runner-session"))
        sessions = {2001: unit.current_session, 2002: runner.current_session}

        @contextmanager
        def pin(process: ProcessLifetime) -> Generator[int]:
            yield process.pid

        observer = mock.Mock(poll=mock.Mock(return_value=[(2002, select.POLLIN)]))
        with (accounts.claim_group_selection("units") as claim, isolated_hard_stop() as proc,
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((unit, runner))),
              mock.patch.object(staff, "runtime_id", side_effect=sessions.__getitem__),
              mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send,
              mock.patch.object(select, "poll", return_value=observer)):
            _ = accounts.set_group_account("units", "claude2", why="fixture", now=self.now, held_claim=claim)
            self.assertEqual(moves.read_move_progress(), ())
            for pid in sessions:
                _ = write_process(proc, pid, 1, b"/opt/claude", b"CLAUDE_CONFIG_DIR=" + os.fsencode(owner.home))
            _ = self.alert([note], self.now, selection=selection)
        send.assert_called_once_with(2002, signal.SIGKILL)

    def test_unreadable_staff_defers_uncertain_processes_and_continues_other_accounts(self) -> None:
        note, owner, selection = self.claude_zero_fixture("none")
        label, login = "claude4", "other-empty@example.invalid"
        create_claude_account(label, login)
        other = accounts.account_dir(label)
        other_note = self.note(f"{label}.md", "active", "0", login=login)
        usage_store.save([Report("Claude", email=login, quotas=[Quota("Weekly", 100, self.now + timedelta(days=2))])],
                         self.now)
        other_account = agent_accounts.NumberedAccount(label, other, login)
        selection = ClaudeAccountsInUse(owner, True, (agent_accounts.CheckedNamedClaudeAccount(label, other, other_account),),
                                        frozenset({owner.login, login}))
        _ = write_config_fixture(conf.path("shutdown"), "# whole: 1..\nkill_grace_seconds=2\n")
        member = moves.MoveMemberProgress(moves.MoveMember("unit-row", "unit"), moves.MoveQueued(),
                                          moves.MoveMemberKind.STAFF)
        progress = moves.MoveProgress("fixture-batch", "units", "claude2", "fixture", moves.MoveInitiator.AUTOMATIC,
                                      self.now, (member,))
        sessions = {2001: "unit-session", 2002: "", 2003: ""}

        @contextmanager
        def pin(process: ProcessLifetime) -> Generator[int]:
            yield process.pid

        observer = mock.Mock(poll=mock.Mock(return_value=[(2003, select.POLLIN)]))
        with (isolated_hard_stop() as proc, redirect_stderr(StringIO()) as errors,
              mock.patch.object(moves, "read_move_progress", return_value=(progress,)),
              mock.patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("fixture staff unreadable")),
              mock.patch.object(staff, "runtime_id", side_effect=sessions.__getitem__),
              mock.patch.object(codex_hard_stop, "pin_process", side_effect=pin),
              mock.patch.object(signal, "pidfd_send_signal", create=True) as send,
              mock.patch.object(select, "poll", return_value=observer)):
            for pid, directory, command in ((2001, owner.home, b"/opt/claude"), (2002, owner.home, b"/opt/claude"),
                                             (2003, other, b"/opt/claude\0--print")):
                _ = write_process(proc, pid, 1, command, b"CLAUDE_CONFIG_DIR=" + os.fsencode(directory))
            _ = self.alert([note, other_note], self.now, selection=selection)
        send.assert_called_once_with(2003, signal.SIGKILL)
        self.assertEqual(errors.getvalue().count("cannot check Claude move coverage: fixture staff unreadable"), 1)

    def test_invalid_claude_credit_policy_reports_once_and_disables_enforcement(self) -> None:
        from scripts.accounts import refusal_watch

        note, owner, selection = self.claude_zero_fixture("all claude2")
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        with (redirect_stderr(StringIO()) as errors, mock.patch.object(refusal_watch, "run_auto_moves") as move,
              mock.patch.object(codex_hard_stop, "stop_live") as stop):
            self.assertIsInstance(agent_accounts.claude_credits_setting("claude1"), agent_accounts.CreditsOn)
            self.assertIsInstance(agent_accounts.claude_credits_setting("claude2"), agent_accounts.CreditsOn)
            _ = self.alert([note], self.now, selection=selection)
        self.assertEqual(errors.getvalue().count("Credits stay on for every Claude account."), 1)
        move.assert_not_called()
        stop.assert_not_called()

    def test_claude_weekly_zero_with_credits_on_does_not_move_or_stop(self) -> None:
        from scripts.accounts import refusal_watch

        note, owner, selection = self.claude_zero_fixture("claude3")
        _ = accounts.set_group_account("units", owner.label, why="fixture", now=self.now)
        for value in ("claude3", "all"):
            with self.subTest(value=value):
                _ = write_config_fixture(conf.path("accounts"), f"claude_credit_accounts={value}\n")
                with (mock.patch.object(refusal_watch, "run_auto_moves") as move,
                      mock.patch.object(codex_hard_stop, "stop_live") as stop):
                    _ = self.alert([note], self.now, selection=selection)
                move.assert_not_called()
                stop.assert_not_called()

    def test_claude_stop_requires_a_current_zero_reading(self) -> None:
        old = self.now - timedelta(minutes=11)
        note, owner, selection = self.claude_zero_fixture("none", at=old)
        _ = write_config_fixture(conf.path("accounts"), "usage_stale_minutes=10\n")
        for at, reset, left in ((old, self.now + timedelta(days=1), 0),
                                (self.now, self.now, 0),
                                (self.now, self.now + timedelta(days=8), 0),
                                (self.now, self.now + timedelta(days=1), 1)):
            with self.subTest(at=at, reset=reset, left=left):
                usage_store.save([Report("Claude", email=owner.login, quotas=[Quota("Weekly", 100 - left, reset)])], at)
                with mock.patch.object(codex_hard_stop, "stop_live") as stop:
                    _ = self.alert([note], self.now, selection=selection)
                stop.assert_not_called()
        usage_store.save([Report("Claude", email=owner.login, quotas=[Quota("Weekly", 100,
            self.now + timedelta(days=1))])], self.now)
        with isolated_hard_stop(), mock.patch.object(quota_alert, "_stop_claude_account", return_value=None) as stop:
            _ = self.alert([note], self.now, selection=selection)
        stop.assert_called_once()
        target = cast(object, stop.call_args.args[1])
        assert isinstance(target, quota_alert.ClaudeStopTarget)
        self.assertEqual(target.config, agent_accounts.claude_home_for_directory(owner.home))
        self.assertEqual(target.identity, owner)
        self.assertEqual(target.evidence.source.weekly.at, self.now)

    def test_claude_reminder_pushes_once_at_two_percent_without_session_repeat_or_restore(self) -> None:
        _ = conf.path("showrunners").write_text(conf.path("showrunners").read_text().replace("threshold_percent=1", "threshold_percent=2"))
        _ = self.alert([self.note("claude2.md", "active", "3")], self.now)
        self.assertEqual(self.noted, [])
        _ = self.alert([self.note("claude2.md", "active", "2")], self.now + timedelta(minutes=2))
        self.assertEqual(len(self.noted), 1)
        self.assertEqual(self.noted[0].body, "")
        self.assertEqual(self.noted[0].title, "claude2 (units) has 2% left with no move")
        self.assertEqual(self.noted[0].action, ActionRequired("Move it on the Accounts page."))
        for minute, left in ((4, "1"), (32, "1"), (120, "null"), (122, "1")):
            _ = self.alert([self.note("claude2.md", "active", left)], self.now + timedelta(minutes=minute))
        self.assertEqual(len(self.noted), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pushed, [])
        _ = self.alert([self.note("claude2.md", "active", "80")], self.now + timedelta(minutes=124))
        self.assertEqual((self.sent, len(self.noted)), ([], 1))
        _ = self.alert([self.note("claude2.md", "active", "2")], self.now + timedelta(minutes=126))
        self.assertEqual(len(self.noted), 2)
        self.assertEqual(self.sent, [])

    def test_claude_reminder_keeps_the_full_label_and_formats_whole_percent(self) -> None:
        label = "claude123456789012345678"
        for left, expected in (
            ("0", "0%"), ("-0", "0%"), ("0.9", "<1%"), ("1.9", "1%"),
            ("99.6", "99%"), ("100", "100%"), ("100.1", "unknown"),
        ):
            with self.subTest(left=left):
                note = self.note(f"{label}.md", "active", left)
                self.assertEqual(quota_alert.percent(note, whole=True), expected)
        _ = self.alert([self.note(f"{label}.md", "active", "0.9")], self.now)
        self.assertEqual([push.title for push in self.noted], [f"{label} (units) has <1% left with no move"])

    def test_claude_account_used_only_by_producers_records_a_status_note(self) -> None:
        note = self.note("claude2.md", "active", "1")
        _ = note.path.write_text(note.path.read_text().replace("role: unit", "role: producer"))
        loaded = note_file.read_note(note.path)
        assert isinstance(loaded, note_file.Note)
        self.assertEqual(loaded.get_list("role"), ("producer",))

        log = self.alert([loaded], self.now)

        self.assertIn("quota status claude2: no Claude group uses this account", log)
        self.assertEqual((self.noted, self.pushed, self.sent), ([], [], []))

    def test_self_targeting_entry_does_not_silence_the_two_percent_claude_reminder(self) -> None:
        _ = conf.path("showrunners").write_text(conf.path("showrunners").read_text().replace("threshold_percent=1", "threshold_percent=2"))
        entry = next_moves.add_next_move("units", 1, "claude2")
        note = self.note("claude2.md", "active", "2")
        for minute in (0, 2, 32):
            _ = self.alert([note], self.now + timedelta(minutes=minute))
        self.assertEqual([push.values["account"] for push in self.noted], ["claude2"])
        self.assertEqual((self.sent, self.pushed), ([], []))
        self.assertEqual(next_moves.read_next_moves(), (entry,))

    def test_claude_account_used_only_by_ungrouped_sessions_sends_no_phone_reminder(self) -> None:
        note = self.note("claude2.md", "inactive", "1")
        _ = note.path.write_text(note.path.read_text().replace("sessions: 0", "sessions: 2"))
        note = note_file.read_note(note.path)
        assert isinstance(note, note_file.Note)
        self.assertTrue(note_file.in_use(note))
        self.assertEqual(note.get_list("role"), ())
        self.assertEqual(next_moves.read_next_moves(), ())
        for minute in (0, 2, 32):
            _ = self.alert([note], self.now + timedelta(minutes=minute))
        self.assertEqual((self.noted, self.pushed, self.sent), ([], [], []))

    def test_self_targeting_claude_head_with_a_later_move_still_sends_the_reminder(self) -> None:
        head = next_moves.add_next_move("units", 1, "claude2")
        later = next_moves.add_next_move("units", 1, "claude3")
        note = self.note("claude2.md", "active", "1")
        for minute in (0, 2, 32):
            _ = self.alert([note], self.now + timedelta(minutes=minute))
        self.assertEqual([push.id for push in self.noted], ["quota.claude_next_move"])
        self.assertEqual(self.noted[0].values["account"], "claude2")
        self.assertEqual(next_moves.read_next_moves(), (head, later))
        self.assertEqual((self.sent, self.pushed), ([], []))

    def test_claude_reminder_checks_the_current_model_and_the_first_entry(self) -> None:
        self.configure_move_models()
        head = next_moves.add_next_move("units", 1, "claude3")
        later = next_moves.add_next_move("units", 1, "claude1")
        self.save_move_target("claude1", 80, self.now)
        note = self.note("claude2.md", "active", "1")
        selection = accounts.claude_account_selection(usage_only=True)
        cases = ((80, 80, "opus", 0, False), (80, 0, "opus", 0, False),
                 (80, 0, "fable", 0, True), (0, 80, "opus", 0, True),
                 (None, 80, "opus", 0, True), (80, 80, "opus", 300, True))
        for left, fable, model, age_minutes, sends in cases:
            with self.subTest(left=left, fable=fable, model=model, age_minutes=age_minutes):
                self.configure_move_models(units=model)
                self.save_move_target("claude3", left, self.now - timedelta(minutes=age_minutes), fable=fable)
                notice = quota_alert.claude_next_move_push(note, selection, self.now)
                self.assertEqual(isinstance(notice, quota_alert.UserPush), sends)
        self.assertEqual(next_moves.read_next_moves(), (head, later))

    def test_a_fallback_with_room_covers_a_claude_move(self) -> None:
        self.configure_move_models()
        head = next_moves.add_next_move("units", 1, "claude3", fallback_targets=("claude1",))
        self.save_move_target("claude3", 0, self.now)
        self.save_move_target("claude1", 80, self.now)
        note = self.note("claude2.md", "active", "1")

        _ = self.alert([note], self.now)
        self.assertEqual(self.noted, [])
        with quota_alert.state_file() as state:
            self.assertEqual(state["episodes"]["claude2"].get("push"), "due")

        self.save_move_target("claude1", 0, self.now)
        _ = self.alert([note], self.now + timedelta(minutes=1))
        self.assertEqual([push.id for push in self.noted], ["quota.claude_next_move"])
        self.assertIn("claude3 has 0% left", self.noted[0].title)
        self.assertEqual(next_moves.read_next_moves(), (head,))

    def test_claude_reminder_requires_a_reading_after_the_five_hour_reset(self) -> None:
        self.configure_move_models()
        _ = next_moves.add_next_move("units", 1, "claude3")
        note = self.note("claude2.md", "active", "1")
        selection = accounts.claude_account_selection(usage_only=True)
        reset = self.now - timedelta(seconds=1)
        five = usage_store.StoredWindow(left=0, at=(reset - timedelta(minutes=1)).isoformat(),
                                      resets=reset.isoformat())
        self.save_move_target("claude3", 80, self.now, five_hour=five)
        self.assertIsInstance(quota_alert.claude_next_move_push(note, selection, self.now), quota_alert.UserPush)

        fresh = usage_store.StoredWindow(left=100, at=self.now.isoformat(),
                                        resets=(reset + timedelta(hours=5)).isoformat())
        self.save_move_target("claude3", 80, self.now, five_hour=fresh)
        self.assertEqual(quota_alert.claude_next_move_push(note, selection, self.now),
                         quota_alert.QuotaStatusNote("claude2", "what happens next is set up"))

    def test_unreadable_target_refusals_leave_the_role_uncovered_and_the_pass_continues(self) -> None:
        self.configure_move_models()
        self.save_move_target("claude3", 80, self.now)
        head = next_moves.add_next_move("units", 1, "claude3")
        path = refusals.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("[]")
        errors = StringIO()
        with (redirect_stderr(errors),
              mock.patch.object(quota_alert, "token_alerts", return_value=["later timer work"]) as tokens):
            log = self.alert([self.note("claude2.md", "active", "1")], self.now)

        self.assertIn("refusal store must be an object", errors.getvalue())
        self.assertEqual([push.id for push in self.noted], ["quota.claude_next_move"])
        self.assertIn("later timer work", log)
        tokens.assert_called_once_with(self.now)
        self.assertEqual(next_moves.read_next_moves(), (head,))

    def test_claude_reminder_is_suppressed_only_when_every_group_on_the_account_has_an_entry(self) -> None:
        self.configure_move_models()
        self.save_move_target("claude3", 80, self.now)
        self.save_move_target("claude1", 80, self.now)
        note = self.note("claude2.md", "active", "1")
        _ = note.path.write_text(note.path.read_text().replace("role: unit", "role: [units, showrunners]"))
        note = note_file.read_note(note.path)
        assert isinstance(note, note_file.Note)
        unit = next_moves.add_next_move("units", 1, "claude3")
        _ = next_moves.add_next_move("showrunners", 1, "claude1")
        _ = self.alert([note], self.now)
        self.save_move_target("claude3", 80, self.now + timedelta(minutes=30))
        self.save_move_target("claude1", 80, self.now + timedelta(minutes=30))
        _ = self.alert([note], self.now + timedelta(minutes=30))
        self.assertEqual((self.noted, self.sent, self.pushed), ([], [], []))
        next_moves.remove_next_move("showrunners", next_moves.GroupPosition(1))
        _ = self.alert([note], self.now + timedelta(minutes=32))
        self.assertEqual(len(self.noted), 1)
        _ = self.alert([note], self.now + timedelta(minutes=64))
        self.assertEqual(len(self.noted), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(next_moves.read_next_moves(), (unit,))

    def test_legacy_acknowledgement_does_not_silence_a_new_claude_next_move_reminder(self) -> None:
        _ = quota_alert.STATE.write_text(json.dumps({"episodes": {"claude2": {
            "since": self.now.isoformat(), "acknowledged": self.now.isoformat(), "push": "due", "last": {}}}}))
        _ = self.alert([self.note("claude2.md", "active", "1")], self.now)
        self.assertEqual(len(self.noted), 1)
        self.assertEqual(self.sent, [])
        document = cast(dict[str, object], json.loads(quota_alert.STATE.read_text()))
        episodes = cast(dict[str, dict[str, object]], document["episodes"])
        self.assertNotIn("acknowledged", episodes["claude2"])

    def test_claude_phone_failure_retries_delivery_without_sending_sessions_anything(self) -> None:
        self.push_errors.append(quota_alert.PushFailed("fixture offline"))
        note = self.note("claude2.md", "active", "1")
        first = self.alert([note], self.now)
        self.assertIn("quota push claude2 -> user: not delivered: fixture offline", first)
        _ = self.alert([note], self.now + timedelta(minutes=2))
        _ = self.alert([note], self.now + timedelta(minutes=32))
        self.assertEqual(len(self.noted), 2)
        self.assertEqual(self.sent, [])

    def test_low_notes_include_roles_or_sessions_but_exclude_unused_accounts(self) -> None:
        role_only = self.note("claude1.md", "active", "1")
        session_only = self.note("claude2.md", "inactive", "1")
        spare = self.note("claude3.md", "inactive", "1")
        _ = session_only.path.write_text(session_only.path.read_text().replace("sessions: 0", "sessions: 2"))
        session_only = read_note(session_only.path)
        assert isinstance(session_only, note_file.Note)
        notes = [role_only, session_only, spare]
        self.assertEqual([note.label for note in quota_alert.low(notes, 5, now=self.now)], ["claude1", "claude2"])

    def test_alert_opens_episodes_for_role_only_and_peer_sessions_only_accounts(self) -> None:
        """F001: a note's role or peer session count suffices without a local session."""
        role_only = self.note("claude1.md", "active", "1", login="role@example.invalid")
        peer_only = self.note("claude2.md", "inactive", "1", login="peer@example.invalid")
        _ = peer_only.path.write_text(peer_only.path.read_text().replace("sessions: 0", "sessions: 2"))
        peer_only = read_note(peer_only.path)
        assert isinstance(peer_only, note_file.Note)
        selection = ClaudeAccountsInUse(
            agent_accounts.NumberedAccount("claude3", Path.home() / ".claude", "local@example.invalid"),
            True, (), frozenset(),
        )

        _ = self.alert([role_only, peer_only], self.now, selection=selection)

        with quota_alert.state_file() as state:
            self.assertEqual(set(state["episodes"]), {"claude1", "claude2"})
        self.assertEqual(self.sent, [])
        self.assertEqual({push.values["account"] for push in self.noted}, {"claude1"})

    def test_alert_does_not_open_an_episode_for_an_unused_default_account(self) -> None:
        """F001: the default login alone does not make an unused note eligible."""
        note = self.note("claude1.md", "inactive", "1")
        selection = ClaudeAccountsInUse(
            agent_accounts.NumberedAccount("claude1", Path.home() / ".claude", "someone@example.com"),
            False, (), frozenset(),
        )

        _ = self.alert([note], self.now, selection=selection)

        with quota_alert.state_file() as state:
            self.assertEqual(state["episodes"], {})
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pushed, [])
        self.assertEqual(self.noted, [])

    def test_claude_role_changes_do_not_repeat_the_phone_reminder_before_quota_recovers(self) -> None:
        for minute, state, left in ((0, "active", "1"), (2, "inactive", "1"),
                                    (4, "active", "1"), (6, "active", "80"), (8, "active", "1")):
            _ = self.alert([self.note("claude1.md", state, left)], self.now + timedelta(minutes=minute))
            self.assertEqual(len(self.noted), 2 if minute == 8 else 1)
        self.assertEqual(self.sent, [])

    def test_sessions_on_multiple_accounts_each_get_their_accounts_alerts(self) -> None:
        from scripts.message import sessions
        self.configure_claude_roles()
        owners = [sessions.SessionRecord(pid=pid, sessionId=str(pid), name=str(pid),
                  messagingSocketPath="/fixture.sock", updatedAt=1, tmux="", formerNames=[])
                  for pid in (10001, 10003)]
        identities = {10001: account.Account("claude", "spare@example.invalid", "claude1"),
                      10003: account.Account("claude", "unit@example.invalid", "claude3")}
        notes: Notes = [self.note("claude1.md", "active", "0", login="spare@example.invalid"),
                        self.note("claude2.md", "active", "0", login="showrunner@example.invalid"),
                        self.note("claude3.md", "active", "0", login="unit@example.invalid")]
        def observed_account(pid: int, *, home_state: account.LegacyHomeLogin | account.ConfigOnlyHome) -> account.Account | None:
            identity = identities.get(pid)
            if (identity is not None and isinstance(home_state, account.LegacyHomeLogin)
                    and identity.login.casefold() == home_state.account.login.casefold()):
                return home_state.account
            return identity
        with (mock.patch.object(sessions, "live_sessions", return_value=owners),
              mock.patch.object(account, "account_of", side_effect=observed_account)):
            _ = self.alert(notes, self.now)
        for label in ("claude1", "claude2", "claude3"):
            self.assertTrue(any(push.values["account"] == label for push in self.noted))
        with quota_alert.state_file() as state:
            self.assertEqual(set(state["episodes"]), {"claude1", "claude2", "claude3"})

    def test_collected_readings_remind_the_unfit_group_account_but_not_ungrouped_external_sessions(self) -> None:
        from scripts.message import sessions
        from scripts.whoami import five_hour
        self.configure_claude_roles()
        _ = accounts.set_group_account("units", "claude3", why="fixture units", now=self.now)
        unfit = accounts.account_dir("claude3")
        (unfit / "projects").unlink()
        external = self.root / "retained account"
        external.mkdir()
        owners = [sessions.SessionRecord(pid=pid, sessionId=str(pid), name=str(pid),
            messagingSocketPath="/fixture.sock", updatedAt=1, tmux="", formerNames=[]) for pid in (10001, 10003)]
        directories = {10001: external, 10003: unfit}
        logins = {self.root / ".claude": "showrunner@example.invalid", accounts.account_dir("claude2"): "showrunner@example.invalid",
                  unfit: "unit@example.invalid",
                  external: "external@example.invalid", accounts.account_dir("claude1"): "spare@example.invalid"}
        _ = self.note("claude4.md", "inactive", "90", login="external@example.invalid")
        _ = self.note("claude3.md", "inactive", "90", login="unit@example.invalid")
        _ = self.note("claude2.md", "active", "90", login="showrunner@example.invalid")
        def process_directory(pid: int) -> account.ConfiguredClaudeFolder | account.ProcessEnvironmentUnread:
            directory = directories.get(pid)
            return account.ConfiguredClaudeFolder(directory) if directory is not None else account.ProcessEnvironmentUnread("fixture")
        def process_account(pid: int, *, home_state: account.LegacyHomeLogin | account.ConfigOnlyHome) -> account.Account | None:
            directory = directories.get(pid)
            if directory == Path.home() / ".claude" and isinstance(home_state, account.LegacyHomeLogin):
                return home_state.account
            return account.Account("claude", logins[directory], "fixture") if directory is not None else None
        def live(directory: Path, *, use_disk_identity: bool = False) -> Report:
            self.assertTrue(use_disk_identity)
            return Report("Claude", email=logins[directory], quotas=[Quota("Weekly", 100,
                datetime.now(timezone.utc) + timedelta(days=2))], source=agent_accounts.ClaudeDirectorySource(directory))
        with (mock.patch.object(sessions, "live_sessions", return_value=owners),
              mock.patch.object(account, "account_of", side_effect=process_account),
              mock.patch.object(account, "process_config_dir", side_effect=process_directory)):
            selection = accounts.claude_account_selection()
        with (mock.patch.object(agent_accounts, "claude_live", side_effect=live),
              mock.patch.object(agent_accounts, "codex_homes", return_value=[]),
              mock.patch.object(five_hour, "watch", return_value=[]),
              mock.patch.object(session_table, "live_sessions", return_value=session_table.ReadSessions({
                  label: (session_table.SessionRow(label, "freestanding", "natedev", "~/project", label),)
                  for label in ("claude3", "claude4")}, frozenset()))):
            _ = agent_notes.update_alert_pass(selection, self.root / ".codex")
        _ = self.alert(list(note_file.read_notes()), datetime.now(timezone.utc), selection=selection)
        self.assertEqual({push.values["account"] for push in self.noted}, {"claude3"})
        with quota_alert.state_file() as state:
            self.assertIn("claude4", state["episodes"])
        self.assertEqual(self.sent, [])

    def test_alert_uses_the_updaters_role_value_without_resolving_again(self) -> None:
        """Update and alert can share the same run's role value."""
        self.configure_claude_roles()
        unit = self.note("claude3.md", "active", "0", login="unit@example.invalid")
        roles = accounts.claude_account_selection()
        self.set_claude_activity("claude1")
        with mock.patch.object(accounts, "claude_account_selection", side_effect=AssertionError("roles resolved twice")):
            _ = self.alert([unit], self.now, selection=roles)
        self.assertEqual(self.sent, [])
        self.assertEqual([push.values["account"] for push in self.noted], ["claude3"])

    def test_refusal_uses_supplied_selection_without_resolving_again(self) -> None:
        self.configure_claude_roles()
        note = self.note("codex1.md", "active", "0")
        selection = self.alert_readings([note], self.now)
        registry = conf.path("models")
        before = (registry.read_bytes(), registry.stat().st_mtime_ns, self.assignments())
        self.set_claude_activity("claude1")
        with (mock.patch.dict(os.environ, {"QUOTA_TEST_ROLE": support.manual_role_name("unit")}),
              mock.patch.object(quota_alert, "observe_workers_home",
                                side_effect=AssertionError("account selection read twice")) as select,
              mock.patch.object(quota_alert, "_save_codex_readings", wraps=quota_alert._save_codex_readings) as save):  # pyright: ignore[reportPrivateUsage]
            owner = selection.selected_account
            assert isinstance(owner, agent_accounts.KnownCodexAccount)
            with quota_alert.state_file() as state:
                state["refusal_notices"] = {str(owner.home): quota_alert.KnownRefusalNotice(
                    kind="known", login=owner.login, label=owner.label, push=self.now.isoformat())}
            lines = self.block([note], self.now, selection=selection)
        select.assert_not_called()
        save.assert_called_once_with(selection, self.now)
        self.assertEqual((registry.read_bytes(), registry.stat().st_mtime_ns, self.assignments()), before)
        self.assertNotIn("switched to claude", "\n".join(lines).lower())
        self.assertEqual((len(self.sent), len(self.pushed)), (0, 0))

    def test_recovery_does_not_announce_a_different_healthy_claude_account(self) -> None:
        self.configure_claude_roles()
        unit = self.note("claude3.md", "active", "0", login="unit@example.invalid")
        main = self.note("claude2.md", "active", "80", login="showrunner@example.invalid")
        _ = self.alert([unit, main], self.now)
        self.sent.clear()
        unit = self.note("claude3.md", "inactive", "0", login="unit@example.invalid")
        _ = self.alert([unit, main], self.now + timedelta(minutes=2))
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    _ = unittest.main()
