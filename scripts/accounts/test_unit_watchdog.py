"""Recover production units with scratch accounts and fake launch and send leaves."""
from __future__ import annotations

import json
import io
import os
import runpy
import signal
import shlex
import shutil
import subprocess
from subprocess import run as run_process
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone, tzinfo
from dataclasses import replace
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Literal, cast, final, override
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo
from uuid import uuid4

import sys


GIT: str = shutil.which("git") or "git"

from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.fixture_test_support import FixtureConfiguration, set_up_fixture
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
from scripts.accounts import accounts, move_faults, moves, next_moves, outage_alerts, refusal_watch, role_map, unit_watchdog
from scripts.accounts import test_refusal_watch as fixtures
from scripts.production import fake_unit_host, showrunners, staff
from scripts.mac_test.mac_ssh_test_support import real_exit_codes
from scripts.message import sessions as reader_sessions
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import (
    StaffTestCase, fixture_member, fixture_runtime_id, isolated_staff_file, showrunner_relationship,
    recorded_unit, write_staff_launch_accounts,
)
from scripts.lib.test_models_registry import write_registry
from scripts.agents import remote, shutdown_failures, stop_results, stop_resume
from scripts.notify.push_texts import RenderedPush
from scripts.agents.launch_names import LaunchNames, LaunchNamesNotRead
from scripts.agents import pane_record as hook_pane_record

from scripts.agents import inventory, pane_record
from scripts.herdr import pane_reader, herdr, pane_launch
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.herdr.test_herdr import ClaudeForegroundSocket
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.message import codex_daemon, review_hold, roster, send, session_records, sessions
from scripts.production import codex_hard_stop, session_staff, stall_watch, unit_lookup
from scripts.whoami import quota_alert
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import conf, limit_stops, process_supervisor, script_prompts
from scripts.lib.process_stop import ProcessLifetime
from scripts.notify.push_texts import user_send_argv
from scripts.maintenance.settings import settings
from scripts.whoami import account as whoami_account, agent_accounts
NOW = fixtures.NOW


class RecoveryChildImportTests(unittest.TestCase):
    def test_recovery_child_imports_with_only_home_and_path(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            child = subprocess.run(
                [str(Path(unit_watchdog.__file__).resolve().parents[1] / "lib/py"), "-m", "scripts.accounts.unit_watchdog", "--recover"],
                cwd="/",
                env={"HOME": home, "PATH": os.environ["PATH"]},
                capture_output=True, text=True, timeout=10, check=False,
            )
        self.assertEqual(child.returncode, 1, child.stdout + child.stderr)
        self.assertEqual(child.stdout, "")
        self.assertNotIn("ModuleNotFoundError", child.stderr)
        self.assertNotIn("Traceback", child.stderr)
        self.assertEqual(child.stderr, "usage: unit_watchdog --recover <account> <session> <result> <source>\n")


sources = unit_watchdog._sources  # pyright: ignore[reportPrivateUsage]
restart = unit_watchdog._restart  # pyright: ignore[reportPrivateUsage]


class QualifiedRecoveryTests(StaffTestCase):
    private_model_config: bool = True

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf",
                                 "# range: 1..\ndelivery_receipt_days=7\n")

    def fence_fixture_owner(self, owner: staff.StaffOwner) -> staff.StaffRow:
        record = staff.snapshot()
        assert isinstance(owner.row.ownership, staff.RecordedOwnership)
        fenced = replace(owner.row, ownership=replace(owner.row.ownership, fenced=True))
        write_text_atomic(self.staff_file, replace(
            record, rows=tuple(fenced if row.id == fenced.id else row for row in record.rows)).encode())
        return fenced

    def test_watchdog_selects_the_test_unit_route_by_kind(self) -> None:
        live_parent = fixture_member("showrunner", name="fixture-live-parent")
        test_parent = fixture_member("test_showrunner", name="fixture-test-parent")
        live = fixture_member("unit", name="fixture-live", parent=live_parent.id,
                              worktree=staff.PresentWorktree("natedev", self.root / "live"))
        test = fixture_member("test_unit", name="fixture-test", parent=test_parent.id,
                              worktree=staff.PresentWorktree("natedev", self.root / "test"))
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text('{"units":"claude2","test":{"claude":"claude3"}}')
        with (patch.object(unit_watchdog, "local_machine", return_value="natedev"),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "role_account", return_value=accounts.NamedAccount("claude2", self.root / ".claude2")),
              patch.object(pane_record, "launch_for_session", return_value={"ended": False})):
            live_source = sources()[live_parent.name, live.name]
            test_source = sources(kind="test_unit")[test_parent.name, test.name]
        assert isinstance(live_source, unit_watchdog.RecoverySource)
        assert isinstance(test_source, unit_watchdog.RecoverySource)
        self.assertEqual((live_source.kind, live_source.label), ("unit", "claude2"))
        self.assertEqual((test_source.kind, test_source.label), ("test_unit", "claude3"))

    def test_watchdog_checks_a_retained_test_unit_without_the_live_listing(self) -> None:
        parent = fixture_member("test_showrunner", name="fixture-test-parent")
        test = fixture_member("test_unit", name="fixture-test", parent=parent.id)
        test_owner = unit_watchdog._checked_test_unit  # pyright: ignore[reportPrivateUsage]
        with (patch.object(unit_lookup, "every_labeled_session", side_effect=AssertionError("live unit listing")),
              patch.object(unit_lookup, "observed_session_labels",
                           return_value=session_staff.SessionLabelObservations(())),
              patch.object(unit_lookup, "member_sources", return_value=session_staff.MemberSources(()))):
            self.assertIsInstance(test_owner(parent.name, test.id), unit_lookup.ProvedAbsentUnit)

    def test_queued_recovery_leaves_the_successor_alone(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id)
        first = staff.publish_owner(director, director.current_session, "claude", "natedev", started_at=NOW)
        owner = staff.resolve_owner(staff.snapshot(), director.id)
        assert isinstance(owner, staff.StaffOwner)
        successor = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))
        with (patch.object(unit_watchdog, "local_machine", return_value="natedev"),
              patch.object(stop_resume, "resume") as resume,
              patch.object(sessions, "session_liveness") as live):
            fenced = self.fence_fixture_owner(owner)
            reason = unit_watchdog._restart("claude4", first.id, first.id, owner.generation)  # pyright: ignore[reportPrivateUsage]
            assert isinstance(reason, str)
            self.assertIn("owner transfer is fenced", reason)
            _ = staff.publish_owner(fenced, successor, "codex", "mac", started_at=NOW + timedelta(minutes=1))
            reason = unit_watchdog._restart("claude4", first.id, first.id, owner.generation)  # pyright: ignore[reportPrivateUsage]
            assert isinstance(reason, str)
            self.assertIn("recovery owner changed", reason)
        live.assert_not_called()
        resume.assert_not_called()

    def test_queued_recovery_requires_a_native_stop_after_its_pane_is_absent(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        cases = (
            ("stopped", herdr.StoppedConversation(), sessions.SessionNotLive(), ""),
            ("live", herdr.LiveConversation("codex", (123,)), sessions.LiveSessionProcess(123), ""),
            ("unknown", herdr.UnknownConversation("native scan unreadable"),
             sessions.SessionLivenessUnknown("native scan unreadable"), "native scan unreadable"),
        )
        families: tuple[staff.NativeFamily, ...] = ("codex", "claude")
        for family in families:
            director = fixture_member("test_unit", name=f"{prefix}-{family}", parent=parent.id)
            _ = staff.publish_owner(director, director.current_session, family, "natedev", started_at=NOW)
            owner = staff.resolve_owner(staff.snapshot(), director.id)
            assert isinstance(owner, staff.StaffOwner)
            observations = session_staff.LabeledProductions({}, members={parent.name: (director.name,)},
                                                            staff_owners={parent.name: {director.name: owner}})
            for native, codex, claude, expected in cases:
                with (self.subTest(family=family, native=native),
                      patch.object(unit_watchdog, "local_machine", return_value="natedev"),
                      patch.object(remote, "local_machine", return_value="natedev"),
                      patch.object(unit_watchdog, "_checked_test_unit",
                                   return_value=observations.checked_unit(parent.name, director.name)),
                      patch.object(herdr, "read_conversation", return_value=codex),
                      patch.object(sessions, "session_liveness", return_value=claude),
                      patch.object(stop_resume, "resume",
                                   return_value=stop_results.ClaudeUp(director.current_session, "w1:p1", family)) as resume):
                    reason = unit_watchdog._restart("fixture", director.id, director.id, owner.generation)  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(reason, expected)
                    if native == "stopped":
                        resume.assert_called_once_with(director.current_session, why=unit_watchdog.RECOVERY_REASON,
                                                       to=None)
                    else:
                        resume.assert_not_called()

    def test_live_unit_recovers_on_the_program_and_account_of_its_row(self) -> None:
        parent = fixture_member("showrunner", name="fixture-live-parent")
        absent = session_staff.LabeledProductions({}, members={parent.name: ("claude-unit", "codex-unit")})
        cases: tuple[tuple[staff.NativeFamily, str, str | None], ...] = (
            ("claude", "claude2", "claude2"), ("codex", "codex1", None))
        for family, account, target in cases:
            row = fixture_member("unit", name=f"{family}-unit", parent=parent.id,
                                 worktree=staff.PresentWorktree("natedev", self.root / family))
            if family == "codex":
                record = staff.snapshot()
                row = replace(row, ownership=staff.RecordedOwnership(1, family, "natedev"))
                write_text_atomic(self.staff_file, replace(
                    record, rows=tuple(row if member.id == row.id else member for member in record.rows)).encode())
            with (self.subTest(family=family),
                  patch.object(unit_watchdog, "local_machine", return_value="natedev"),
                  patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(accounts, "role_account",
                               return_value=accounts.NamedAccount("claude2", self.root / ".claude2")),
                  patch.object(pane_record, "launch_for_session", return_value={"ended": False}),
                  patch.object(unit_watchdog, "_fresh_units", return_value=absent),
                  patch.object(accounts, "exhausted_account", return_value=accounts.AccountHasQuota()) as quota,
                  patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()) as codex_liveness,
                  patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()) as claude_liveness,
                  patch.object(stop_resume, "resume", return_value=stop_results.ClaudeUp(
                      row.current_session, "w1:p1", account)) as resume):
                source = sources()[parent.name, row.name]
                assert isinstance(source, unit_watchdog.RecoverySource)
                self.assertEqual((source.family, source.label, source.generation), (family, account, 0))
                self.assertEqual(restart(source.label, row.id, row.id), "")
                self.assertEqual(quota.call_args.args[0], account)
                resume.assert_called_once_with(row.current_session, why=unit_watchdog.RECOVERY_REASON, to=target)
                self.assertEqual((codex_liveness.called, claude_liveness.called), (family == "codex", family == "claude"))
                if family == "codex":
                    codex_liveness.return_value = herdr.LiveConversation("codex", (123,))
                    self.assertEqual(restart(source.label, row.id, row.id), "")
                    resume.assert_called_once()
                    self.check_live_codex_account(parent.name, source, account)

    def check_live_codex_account(self, production: str, source: unit_watchdog.RecoverySource, account: str) -> None:
        """A recovered Codex unit reports the account of its process."""
        unit = source.session["unit"]
        pane = session_staff.LabeledSession(
            unit, session_staff.ClaudeNotRunning(), herdr.HerdrPlace("agents", "w1:p1"),
            process=session_staff.ProvedCodexPaneProcess(123, "codex"),
            identity=session_staff.LiveSession(source.session["session_id"]))
        home = self.root / f".{account}"
        with (patch.object(unit_watchdog, "_fresh_units", return_value=session_staff.LabeledProductions(
                  {production: {unit: pane}}, members={production: (unit,)})) as live,
              patch.object(whoami_account, "process_codex_home",
                           return_value=whoami_account.ProcessCodexHome(home)),
              patch.object(accounts, "codex_home_label", return_value=account) as label):
            observations = unit_watchdog._recovery_observations  # pyright: ignore[reportPrivateUsage]
            token = observations.set(live)
            try:
                self.assertEqual(unit_watchdog._live_account(production, unit, source), account)  # pyright: ignore[reportPrivateUsage]
                label.assert_called_once_with(home)
            finally:
                observations.reset(token)

    def test_watchdog_restarts_after_an_unusable_claim_expires(self) -> None:
        groups = checked_groups_file(role_map.groups_file())
        groups.parent.mkdir(parents=True, exist_ok=True)
        _ = groups.write_text('{"units":"claude2","test":{"claude":"claude3"}}')
        cases: tuple[tuple[Literal["unit", "test_unit"], str], ...] = (("unit", "claude2"), ("test_unit", "claude3"))
        for kind, account in cases:
            parent = fixture_member("showrunner" if kind == "unit" else "test_showrunner", name=f"{kind}-parent")
            for other_session in (True, False):
                name = f"director-{uuid4().hex[:8]}"
                row = fixture_member(kind, name=name, parent=parent.id,
                                     worktree=staff.PresentWorktree("natedev", self.root / name))
                driver = moves.NativeGroupMove(row.id, str(uuid4()) if other_session else row.current_session)
                request = moves.MemberMoveRequest(uuid4().hex, "fixture-revision", "claude1", driver)
                _ = moves.queue_member_move(row.id, request)
                _ = moves.admit_member_move(row.id, request, request.revision)
                with (self.subTest(kind=kind, other_session=other_session),
                      patch.object(unit_watchdog, "local_machine", return_value="natedev"),
                      patch.object(role_map, "is_role_map_host", return_value=True),
                      patch.object(accounts, "role_account", return_value=accounts.NamedAccount("claude2", self.root / ".claude2")),
                      patch.object(pane_record, "launch_for_session", return_value={"ended": True}),
                      patch.object(unit_watchdog, "_checked_test_unit", return_value=unit_lookup.ProvedAbsentUnit()),
                      patch.object(unit_watchdog, "_fresh_units", return_value=session_staff.LabeledProductions(
                          {}, members={parent.name: (name,)})),
                      patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
                      patch.object(stop_resume, "resume", return_value=stop_results.ClaudeUp(
                          row.current_session, "w1:p1", account)) as resume):
                    source = sources(kind=kind)[parent.name, name]
                    assert isinstance(source, unit_watchdog.RecoverySource)
                    self.assertEqual(restart(source.label, row.current_session, row.id), unit_watchdog.RecoveryPending())
                    resume.assert_not_called()
                    os.utime(moves.member_move_claim_folder() / moves.native_row_key(row.id), (1, 1))
                    self.assertEqual(restart(source.label, row.current_session, row.id), "")
                    resume.assert_called_once_with(row.current_session, why=unit_watchdog.RECOVERY_REASON, to=account)

    def test_watchdog_resumes_only_the_admitted_account_move(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id)
        _ = staff.publish_owner(director, director.current_session, "claude", "natedev", started_at=NOW)
        owner = staff.resolve_owner(staff.snapshot(), director.id)
        assert isinstance(owner, staff.StaffOwner)
        observations = session_staff.LabeledProductions({}, members={parent.name: (director.name,)},
                                                        staff_owners={parent.name: {director.name: owner}})
        request = moves.MemberMoveRequest("fixture-move", "fixture-revision", "claude2",
                                          moves.NativeGroupMove(director.id, director.current_session))
        _ = moves.queue_member_move(director.id, request)
        _ = moves.admit_member_move(director.id, request, request.revision, source_account="claude1")
        latest = moves.PendingMoveRequest(moves.MoveMember(director.current_session, director.name),
                                          moves.LatestMoveRequest("fixture-move", "claude2"))
        with (patch.object(unit_watchdog, "local_machine", return_value="natedev"),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(unit_watchdog, "_checked_test_unit",
                           return_value=observations.checked_unit(parent.name, director.name)),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(stop_resume, "resume") as resume,
              patch.object(stop_resume, "move_sessions", return_value=[
                  stop_results.ClaudeUp(director.current_session, "w1:p1", "claude2")]) as move):
            newer = replace(latest, request=moves.LatestMoveRequest("newer-move", "claude3"))
            with patch.object(moves, "read_pending_move_request", return_value=newer):
                self.assertEqual(restart("claude3", director.current_session, director.id, owner.generation),
                                 unit_watchdog.RecoveryPending())
            move.assert_not_called()
            with patch.object(moves, "read_pending_move_request", return_value=latest):
                self.assertEqual(restart("claude3", director.current_session, director.id, owner.generation), "")
            move.assert_called_once_with([director.current_session], "claude2", why=unit_watchdog.RECOVERY_REASON,
                                         request=latest, intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT,
                                         operation="fixture-move")
            resume.assert_not_called()

    def test_watchdog_recovers_the_saved_move_after_the_source_host_is_lost(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id,
                                  worktree=staff.PresentWorktree("natedev", self.root))
        first = staff.publish_owner(director, director.current_session, "claude", "natedev", started_at=NOW)
        original = staff.resolve_owner(staff.snapshot(), director.id)
        assert isinstance(original, staff.StaffOwner)
        operation = uuid4().hex
        request = moves.MemberMoveRequest(operation, "fixture-revision", "claude2",
                                          moves.NativeGroupMove(director.id, director.current_session))
        authority_store = self.root / "source" / "moves.jsonl"
        destination_store = self.root / "destination" / "moves.jsonl"
        with patch.object(moves, "store_file", return_value=authority_store):
            _ = moves.queue_member_move(director.id, request)
            claim = moves.admit_member_move(director.id, request, request.revision, source_account="claude1")
            assert isinstance(claim, moves.MemberMoveClaim)
            moves.write_latest_request(director.current_session,
                moves.LatestMoveRequest(operation, "claude2", explicit_group_scope=True), name=director.name)

        def authority_command(arguments: tuple[str, ...]) -> str:
            self.assertEqual(arguments[:2], ("member-move-claim", "recover"))
            with (patch.object(moves, "store_file", return_value=authority_store),
                  patch.object(role_map, "is_role_map_host", return_value=True),
                  redirect_stdout(io.StringIO()) as reply):
                self.assertEqual(accounts.main(list(arguments)), 0)
            return reply.getvalue()

        with (patch.object(unit_watchdog, "local_machine", return_value="mac"),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()) as live,
              patch.object(stop_resume, "resume") as resume):
            reason = restart("claude1", first.current_session, first.id, original.generation)
            assert isinstance(reason, str)
            self.assertIn("recovery owner changed", reason)
            live.assert_not_called()
            fenced = self.fence_fixture_owner(original)
            adopted = staff.publish_owner(fenced, first.current_session, "claude", "mac",
                                          started_at=NOW + timedelta(minutes=1))
            owner = staff.resolve_owner(staff.snapshot(), adopted.id)
            assert isinstance(owner, staff.StaffOwner)
            observed = session_staff.LabeledProductions({}, members={parent.name: (adopted.name,)},
                                                        staff_owners={parent.name: {adopted.name: owner}})
            with (patch.object(remote, "local_machine", return_value="mac"),
                  patch.object(unit_watchdog, "_checked_test_unit",
                               return_value=observed.checked_unit(parent.name, adopted.name)),
                  patch.object(pane_record, "launch_for_session", return_value=None),
                  patch.object(moves, "store_file", return_value=destination_store),
                  patch.object(role_map, "is_role_map_host", return_value=False),
                  patch.object(role_map, "ssh_role_map", side_effect=authority_command) as authority):
                self.assertIs(moves.read_member_move_claims(adopted.id).admitted, moves.NoAdmittedMemberMove.NONE)
                self.assertIsInstance(moves.read_pending_move_request(adopted.current_session), moves.NoLatestMoveRequest)
                source = unit_watchdog._sources(kind="test_unit")[(parent.name, adopted.name)]  # pyright: ignore[reportPrivateUsage]
                assert isinstance(source, unit_watchdog.RecoverySource)
                self.assertEqual(source.label, "claude2")
                authority.assert_called_once_with(("member-move-claim", "recover", adopted.id, adopted.current_session))
                with (patch.object(pane_record, "read_strict", return_value={}),
                      patch.object(stop_resume, "_read_move_source",
                                   return_value=stop_results.StopFailed(adopted.current_session, "fixture source read")) as read):
                    self.assertEqual(restart(source.label, adopted.current_session, adopted.id, owner.generation),
                                     "fixture source read")
                    read.assert_called_once()
                pending = moves.read_pending_move_request(adopted.current_session)
                assert isinstance(pending, moves.PendingMoveRequest)
                self.assertEqual(pending.request.source_account, "claude1")
                self.assertTrue(pending.request.generation)
                for outcome, expected in (
                    (stop_results.StopFailed(adopted.current_session, "the stop failed"), "the stop failed"),
                    (stop_results.ResumeFailed(adopted.current_session, "the launch failed"), "the launch failed"),
                    (stop_results.ResumePending(adopted.current_session, "claude2", "the launch is pending"),
                     unit_watchdog.RecoveryPending("the launch is pending")),
                    (stop_results.ClaudeUp(adopted.current_session, "w1:p1", "claude2"), ""),
                ):
                    with self.subTest(outcome=outcome), patch.object(stop_resume, "move_sessions", return_value=[outcome]) as move:
                        self.assertEqual(restart(source.label, adopted.current_session, adopted.id, owner.generation), expected)
                        move.assert_called_once_with([adopted.current_session], "claude2", why=unit_watchdog.RECOVERY_REASON,
                                                     request=pending, intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT,
                                                     operation=operation)
                newer = moves.LatestMoveRequest("newer-move", "claude3")
                moves.write_latest_request(adopted.current_session, newer, name=adopted.name)
                _ = moves.queue_member_move(adopted.id, replace(request, operation=newer.request_id, account=newer.target))
                self.assertEqual(restart(source.label, adopted.current_session, adopted.id, owner.generation),
                                 unit_watchdog.RecoveryPending())
                self.assertEqual(moves.read_latest_request(adopted.current_session), newer)
                resume.assert_not_called()
                os.utime(moves.member_move_claim_folder() / moves.native_row_key(adopted.id), (1, 1))
                with patch.object(stop_resume, "resume", return_value=stop_results.ClaudeUp(
                        adopted.current_session, "w1:p2", "claude3")) as recover:
                    self.assertEqual(restart(source.label, adopted.current_session, adopted.id, owner.generation), "")
                    recover.assert_called_once_with(adopted.current_session, why=unit_watchdog.RECOVERY_REASON, to=None)
                self.assertEqual(moves.read_latest_request(adopted.current_session), newer)
            resume.assert_not_called()

    def test_quota_signal_rechecks_the_move_claim_and_account_capacity(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id)
        _ = staff.publish_owner(director, director.current_session, "codex", "natedev", started_at=NOW)
        lifetime = ProcessLifetime(12345, "fixture-start")
        process = codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(lifetime, "/bin/codex", ("codex", "resume")), lifetime)
        prepare = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
        account_home = self.root / ".codex1"
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "shutdown.conf")
        write_claims = moves._write_member_move_claims  # pyright: ignore[reportPrivateUsage]
        send_signal = Mock()
        lock_checks: list[str] = []
        held: set[str] = set()

        @contextmanager
        def lock(name: str) -> Generator[None]:
            held.add(name)
            lock_checks.append(name)
            try:
                yield
            finally:
                held.remove(name)

        def authority(_owner: staff.StaffOwner) -> None:
            self.assertEqual(held, set())
            lock_checks.append("authority")

        def quota(_agent: str, _home: Path, _now: datetime) -> str:
            self.assertEqual(held, set())
            lock_checks.append("quota")
            return "codex1"

        with (patch.object(moves, "store_file", return_value=self.root / "claim-fixture" / "moves.jsonl"),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(codex_hard_stop, "leader_session",
                           return_value=codex_hard_stop.RecordedCodexSession(director.current_session)),
              patch.object(staff, "slot_operation", return_value=lock("staff row")),
              patch.object(staff, "require_current_owner", side_effect=authority),
              patch.object(moves, "claim_lock", side_effect=lambda: lock("claim")),
              patch.object(accounts, "try_quota_member_move", return_value=False),
              patch.object(accounts, "quota_stop_account", side_effect=quota)):
            plan = prepare(account_home, "codex", (process,), send_signal, recovery=frozenset({lifetime}))
            with patch.object(accounts, "quota_stop_account", return_value=""):
                has_capacity = prepare(account_home, "codex", (process,), send_signal, recovery=frozenset({lifetime}))
            with lock("quota state"), lock("workers move"):
                for driver in (moves.PaneWorkerMove.PANE, moves.ProfileFamilyMove.SWITCH):
                    request = moves.MemberMoveRequest("fixture", "revision", "codex2", driver)
                    claimed = moves.MemberMoveClaims(1, admitted=moves.MemberMoveClaim(request, 1, "codex1"))
                    write_claims(director.id, claimed)
                    with (self.subTest(driver=driver),
                          self.assertRaisesRegex(PermissionError, "account move owns")):
                        plan.signal(process)
                write_claims(director.id, moves.MemberMoveClaims(1))
                with self.assertRaisesRegex(PermissionError, "has capacity"):
                    has_capacity.signal(process)
                send_signal.assert_not_called()
                plan.signal(process)
                send_signal.assert_called_once_with(process)
        self.assertEqual(lock_checks, ["authority", "quota", "authority", "quota state", "workers move",
                                       "claim", "claim", "claim"])

    def test_quota_signal_requires_an_exact_native_claim_when_no_staff_row_matches(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id)
        _ = staff.publish_owner(director, director.current_session, "codex", "natedev", started_at=NOW)
        leader = ProcessLifetime(12345, "fixture-start")
        process = codex_hard_stop.AccountStopProcess(
            codex_hard_stop.AccountProcess(leader, "/bin/codex", ("codex", "exec", "--ephemeral")), leader)
        request = moves.MemberMoveRequest("fixture", "revision", "codex3",
                                          moves.NativeGroupMove(director.id, director.current_session))
        _ = moves.queue_member_move(director.id, request)
        claim = moves.admit_member_move(director.id, request, request.revision, source_account="codex1")
        assert isinstance(claim, moves.MemberMoveClaim)
        send_signal = Mock()
        owner_guard = codex_hard_stop._owner_stop_signal  # pyright: ignore[reportPrivateUsage]
        with (patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(codex_hard_stop, "leader_session", return_value=codex_hard_stop.CodexSessionUnreadable.CURRENT)):
            guard = owner_guard(self.root / ".codex1", "codex", (process,), send_signal)
            guard.signal(process)
            with patch.object(staff, "local_snapshot", side_effect=staff.StaffAbsent("no staff file")):
                absent = owner_guard(self.root / ".codex1", "codex", (process,), send_signal)
                absent.signal(process)
            self.assertEqual(send_signal.call_count, 2)
            send_signal.reset_mock()
        with (patch.object(codex_hard_stop, "leader_session",
                           return_value=codex_hard_stop.RecordedCodexSession(director.current_session)),
              patch.object(staff, "local_snapshot", side_effect=staff.StaffAbsent("no staff file"))):
            exact = owner_guard(self.root / ".codex1", "codex", (process,), send_signal)
            with self.assertRaisesRegex(PermissionError, "an account move owns the session"):
                exact.signal(process)
        send_signal.assert_not_called()

    def test_mac_recovery_timeout_publishes_the_failure_for_the_next_pass(self) -> None:
        result_path = self.root / "mac-result.json"
        with (patch.object(unit_watchdog, "_recovery_seconds", return_value=60),
              patch.object(process_supervisor, "run", side_effect=subprocess.TimeoutExpired("fixture recovery", 60))):
            _ = unit_watchdog._supervise_mac_recovery(["fixture", "session", str(result_path), "source", "1"])  # pyright: ignore[reportPrivateUsage]
        job = unit_watchdog.RecoveryJob(result=str(result_path), started=NOW.isoformat())
        outcome = unit_watchdog._recovery_result(job, NOW)  # pyright: ignore[reportPrivateUsage]
        assert isinstance(outcome, unit_watchdog.RecoveryFinished)
        self.assertTrue(outcome.timed_out)
        self.assertIn("time limit", outcome.failure)

    def test_only_a_typed_pending_result_marks_a_recovery_pending(self) -> None:
        result = self.root / "fixture-recovery.json"
        job = unit_watchdog.RecoveryJob(result=str(result), started=NOW.isoformat())
        for payload, pending in (("account move pending: fixture failure", False),
                                 (unit_watchdog.RecoveryPending("fixture detail"), True)):
            with self.subTest(payload=payload), patch.object(unit_watchdog, "_restart", return_value=payload):
                unit_watchdog._finish_recovery("fixture", "session", result, "source")  # pyright: ignore[reportPrivateUsage]
                outcome = unit_watchdog._recovery_result(job, NOW)  # pyright: ignore[reportPrivateUsage]
                assert isinstance(outcome, unit_watchdog.RecoveryFinished)
                self.assertEqual(outcome.pending, pending)

    def test_notice_retry_keeps_its_receipt_after_director_transfer(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id)
        first = staff.publish_owner(director, director.current_session, "codex", "natedev", started_at=NOW)
        successor = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))
        sent: list[str] = []
        forwarded: list[tuple[str, int]] = []
        daemon = codex_daemon.CodexDaemon(self.root / "daemon", self.root / "codex.sock")
        world = PaneWorld()
        world.bind_process_root(self)
        pane_notice = "Fixture notice while the first pane lock is busy"
        config_dir = Path(os.environ["CONF_DIR"])
        _ = write_config_fixture(config_dir / "script_prompts.conf")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.root / "codex")})))
        world.add(first, "w1:p1", family="codex")

        def visible(thread: str, host: str, *, pane: str = "") -> roster.Roster:
            return roster.Roster([roster.RosterEntry(
                host, "codex", "unit director", director.name, "idle",
                roster.Messageable(f"codex:{thread}"), str(self.root), roster.NoShowrunner(),
                roster.DirectsUnit(director.name), roster.NotAWorker(),
                thread=roster.CodexThread(thread), daemon=daemon,
                pane=herdr.HerdrPlace(world.session, pane) if pane else roster.NoHerdrPane())], [])

        def queue(peer: codex_daemon.CodexDaemon, thread: str, text: str, **options: object
                  ) -> codex_daemon.Queued | codex_daemon.QueueFailed | codex_daemon.QueueUnconfirmed:
            self.assertEqual(peer.socket, self.root / "codex.sock")
            self.assertIn("Fixture notice", text)
            self.assertGreater(cast(float, options["timeout"]), 0)
            if "unavailable before the first request" in text:
                return codex_daemon.QueueFailed("fixture could not connect")
            cast(Callable[[], None], options["before_request"])()
            if thread == first.current_session:
                if "rejected on the first host" in text:
                    return codex_daemon.QueueFailed("fixture rejection")
                if "unconfirmed on the first host" in text:
                    return codex_daemon.QueueUnconfirmed("fixture uncertainty")
            sent.append(thread)
            return codex_daemon.Queued()

        def transport(command: list[str], body: str, timeout: float) -> tuple[int, str, str]:
            arguments = shlex.split(command[-1])
            start = arguments.index("--no-accounting")
            self.assertGreater(timeout, 0)
            with (patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.1 12345 192.0.2.2 22"}),
                  patch.object(send, "STATE", self.root / "peer-message"),
                  patch.object(send, "machine", return_value="mac"),
                  patch.object(roster, "roster", return_value=visible(
                      successor, "mac", pane="w1:p2" if body == pane_notice else ""))):
                inbound = send.parse([*arguments[start:], "--text", body])
                forwarded.append((command[-2], inbound.owner_generation))
                result = send.send(inbound)
            return send.EXIT[result.outcome], f"{result.outcome.upper()}: {result.detail}\n", ""

        first_delivery = f"{prefix}-notice-1"
        options = send.parse(["--announcement", "--from", parent.name, "--to", f"staff:{director.id}",
                              "--delivery-id", first_delivery, "--text", "Fixture notice"])
        with (real_exit_codes(), patch.object(send, "STATE", self.root / "message"),
              patch.object(send, "machine", return_value="natedev"),
              patch.object(roster, "roster", return_value=visible(first.current_session, "natedev")),
              patch.object(codex_daemon, "client_attached", return_value=codex_daemon.ClientPresence.ATTACHED),
              patch.object(codex_daemon, "queue", side_effect=queue),
              patch.object(herdr, "Herdr", return_value=world),
              patch.object(pane_reader, "native_process", side_effect=world.native_process),
              patch.object(send, "run", side_effect=transport)):
            self.assertEqual(send.send(options).outcome, "sent")
            self.assertTrue(staff.delivery_recorded(director.id, first_delivery))
            for detail in ("unavailable before the first request", "rejected on the first host"):
                with self.subTest(queue_failure=detail), patch.object(review_hold, "start_kept_delivery") as wake:
                    failure = options._replace(delivery_id=f"{prefix}-{detail.split()[0]}",
                                               text=f"Fixture notice {detail}")
                    result = send.send(failure)
                    self.assertEqual(result.outcome, "kept", result.detail)
                    # The pause lock can also wake the director for an earlier retry.
                    recipients = [call.args[0] for call in wake.call_args_list]
                    self.assertEqual(recipients.count(parent.id), 1)
                    self.assertEqual(set(recipients), {parent.id, director.id})
                    originals = send.read_queue(send.queue_path(send.staff_queue_key(director.id)))
                    self.assertEqual(sum(entry["text"] == send.body_text(failure) for entry in originals), 1)
                    notices = send.read_queue(send.queue_path(send.staff_queue_key(parent.id)))
                    self.assertEqual(sum(send.body_text(failure) in notice["text"] for notice in notices), 1)
                    self.assertFalse(staff.delivery_recorded(director.id, failure.delivery_id))
            interrupted = options._replace(delivery_id=f"{prefix}-accepted")
            with patch.object(staff, "confirm_delivery", side_effect=OSError("receipt write interrupted")):
                self.assertEqual(send.send(interrupted).outcome, "pending")
            prepared = options._replace(delivery_id=f"{prefix}-prepared")
            with patch.object(send, "_send_with_review", side_effect=OSError("interrupted before transport")):
                with self.assertRaisesRegex(OSError, "interrupted before transport"):
                    _ = send.send(prepared)
            rejected = options._replace(delivery_id=f"{prefix}-rejected", text="Fixture notice rejected on the first host")
            with patch.object(staff, "release_delivery", side_effect=OSError("rejected attempt not yet released")):
                with self.assertRaisesRegex(OSError, "rejected attempt not yet released"):
                    _ = send.send(rejected)
            ambiguous = options._replace(delivery_id=f"{prefix}-ambiguous",
                                         text="Fixture notice unconfirmed on the first host")
            self.assertEqual(send.send(ambiguous).outcome, "kept")
            self.assertFalse(staff.delivery_recorded(director.id, ambiguous.delivery_id))
            queued, = send.read_queue(send.queue_for(f"codex:{first.current_session}"))
            self.assertEqual((queued["key"], queued["text"]), (ambiguous.delivery_id, ambiguous.text))
            busy = options._replace(delivery_id=f"{prefix}-busy-pane", text=pane_notice)
            lock_target = send.Message(f"codex:{first.current_session}", prefix, "", pane_notice, busy.delivery_id)
            with (patch.object(roster, "roster", return_value=visible(first.current_session, "natedev", pane="w1:p1")),
                  send.delivery_turn(lock_target, codex_pane=True) as acquired):
                self.assertTrue(acquired)
                pending = send.send(busy)
            self.assertEqual(pending.outcome, "pending")
            self.assertFalse(any(command[:2] == ("agent", "prompt") for command in world.commands))
            saved = staff.snapshot().by_id(director.id)
            assert saved is not None
            self.assertEqual(saved.pending_deliveries[busy.delivery_id].phase, staff.DeliveryPhase.PREPARED)
            owner = staff.resolve_owner(staff.snapshot(), director.id)
            assert isinstance(owner, staff.StaffOwner)
            replaced = options._replace(delivery_id=f"{prefix}-replaced-before-input")
            start_delivery = staff.start_delivery

            def replace_reservation(attempt: staff.DeliveryReservation, *, retention: staff.DeliveryStartRetention) -> bool:
                updated = staff.reserve_delivery(owner, attempt.delivery_id)
                self.assertIsInstance(updated, staff.DeliveryReservation)
                return start_delivery(attempt, retention=retention)

            with (patch.object(roster, "roster", return_value=visible(first.current_session, "natedev", pane="w1:p1")),
                  patch.object(staff, "start_delivery", side_effect=replace_reservation),
                  patch.object(script_prompts, "record", wraps=script_prompts.record) as record_prompt):
                self.assertEqual(send.send(replaced).outcome, "retry")
            record_prompt.assert_not_called()
            self.assertFalse(any(command[:2] == ("agent", "prompt") for command in world.commands))
            self.assertFalse(send.read_key_states().get(replaced.delivery_id, {"last": {}}).get("pending"))
            fenced = self.fence_fixture_owner(owner)
            replacement = staff.publish_owner(fenced, successor, "codex", "mac", started_at=NOW + timedelta(minutes=1))
            world.add(replacement, "w1:p2", family="codex")
            self.assertEqual(send.send(options).outcome, "skipped")
            for saved, expected in ((interrupted, "skipped"), (prepared, "sent"), (rejected, "sent"), (busy, "sent")):
                with self.subTest(proof=saved.delivery_id):
                    result = send.send(saved)
                    self.assertEqual(result.outcome, expected, result.detail)
                    self.assertTrue(staff.delivery_recorded(director.id, saved.delivery_id))
                    self.assertEqual(send.send(saved).outcome, "skipped")
            self.assertEqual(send.send(ambiguous).outcome, "sent")
            self.assertTrue(staff.delivery_recorded(director.id, ambiguous.delivery_id))
            self.assertEqual(send.send(ambiguous).outcome, "skipped")
            stale = send.parse(["--to", f"codex:{first.current_session}", "--here", "--skip-closed",
                                "--from", prefix, "--text", "Fixture notice for the fixed address"])
            with (patch.object(roster, "roster", return_value=visible(successor, "mac")),
                  patch.object(send, "machine", return_value="mac")):
                self.assertEqual(send.send(stale).outcome, "absent")
                twin = send.parse(["--to", f"staff:{director.id}", "--here", "--from", prefix,
                                   "--delivery-id", f"{prefix}-logical", "--text", send.body_text(stale)])
                self.assertEqual(send.send(twin).outcome, "sent")
                self.assertEqual(send.send(twin).outcome, "skipped")
                self.assertTrue(staff.delivery_recorded(director.id, twin.delivery_id))
            dispatch = f"worker-completion:{prefix}-dispatch:done"
            second = send.parse([
                "--announcement", "--from", prefix, "--to", f"codex:{first.current_session}",
                "--key", dispatch, "--recipient-key", f"staff:{director.id}",
                "--text", "Fixture notice for the original dispatch",
            ])._replace(sender_origin=send.ForwardedSender(send.CodexSender(first.current_session)))
            self.assertEqual(send.send(second._replace(owner_generation=owner.generation)).outcome, "failed")
            self.assertEqual(send.send(second).outcome, "sent")
            self.assertTrue(staff.delivery_recorded(director.id, dispatch))
            self.assertEqual(send.send(second).outcome, "skipped")
        self.assertEqual(sent, [first.current_session, first.current_session, successor, successor, successor, successor, successor])
        assert isinstance(replacement.ownership, staff.RecordedOwnership)
        self.assertEqual(forwarded, [("mac", replacement.ownership.generation)] * 6)
        self.assertEqual([command[2] for command in world.commands if command[:2] == ("agent", "prompt")], ["w1:p2"])

    def test_notice_proof_write_failure_blocks_retry_past_the_cutoff(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "machines.conf")
        prefix = f"i1716-{uuid4().hex[:8]}-5a"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        director = fixture_member("test_unit", name=f"{prefix}-director", parent=parent.id)
        first = staff.publish_owner(director, director.current_session, "codex", "natedev", started_at=NOW)
        owner = staff.resolve_owner(staff.snapshot(), director.id)
        assert isinstance(owner, staff.StaffOwner)
        daemon = codex_daemon.CodexDaemon(self.root / "daemon", self.root / "codex.sock")
        delivered: list[str] = []
        unproved: list[staff.DeliveryReservation] = []
        delivery_id = f"{prefix}-notice"
        options = send.parse(["--announcement", "--from", prefix, "--to", director.id, "--recipient-kind", "test_unit",
                              "--delivery-id", delivery_id, "--text", "Fixture recovery notice"])

        def visible(thread: str) -> roster.Roster:
            return roster.Roster([roster.RosterEntry(
                "natedev", "codex", "unit director", director.name, "idle",
                roster.Messageable(f"codex:{thread}"), str(self.root), roster.NoShowrunner(),
                roster.DirectsUnit(director.name), roster.NotAWorker(),
                thread=roster.CodexThread(thread), daemon=daemon)], [])

        def queue(_daemon: codex_daemon.CodexDaemon, thread: str, _text: str, *,
                  before_request: Callable[[], None], **_options: object) -> codex_daemon.Queued:
            before_request()
            delivered.append(thread)
            return codex_daemon.Queued()

        def lose_proof(reservation: staff.DeliveryReservation, proof: staff.DeliveryProof) -> bool:
            self.assertEqual(delivered, [first.current_session])
            self.assertEqual((reservation.delivery_id, proof), (delivery_id, "accepted"))
            unproved.append(reservation)
            raise OSError("fixture could not save the acceptance proof")

        with (patch.object(send, "STATE", self.root / "message"),
              patch.object(send, "machine", return_value="natedev"),
              patch.object(roster, "roster", return_value=visible(first.current_session)) as observed,
              patch.object(codex_daemon, "client_attached", return_value=codex_daemon.ClientPresence.ATTACHED),
              patch.object(codex_daemon, "queue", side_effect=queue)):
            with patch.object(staff, "mark_delivery_proof", side_effect=lose_proof):
                result = send.send(options)
            self.assertEqual(delivered, [first.current_session])
            reservation, = unproved
            self.assertEqual(result.outcome, "pending", result.detail)
            successor = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))
            current = staff.resolve_owner(staff.snapshot(), director.id)
            assert isinstance(current, staff.StaffOwner)
            self.assertEqual(current.generation, owner.generation)
            _ = staff.publish_owner(self.fence_fixture_owner(current), successor, "codex", "natedev",
                                    started_at=NOW + timedelta(minutes=1))
            observed.return_value = visible(successor)
            self.assertEqual(send.send(options).outcome, "pending")
            saved = staff.snapshot().by_id(director.id)
            assert saved is not None
            witnessed_start = saved.pending_deliveries[delivery_id].started_at
            self.assertNotIsInstance(witnessed_start, staff.UndatedDeliveryStart)
            assert not isinstance(witnessed_start, staff.UndatedDeliveryStart)
            after_cutoff = witnessed_start + timedelta(days=9)

            class ReceiptClock(datetime):
                @classmethod
                @override
                def now(cls, tz: tzinfo | None = None) -> datetime:
                    return after_cutoff.astimezone(tz) if tz is not None else after_cutoff.replace(tzinfo=None)

            with patch.object(staff, "datetime", ReceiptClock):
                retry = send.send(options)
                self.assertEqual(retry.outcome, "pending", retry.detail)
                self.assertIn(delivery_id, retry.detail)
                self.assertFalse(staff.delivery_recorded(director.id, delivery_id))
                self.assertEqual(delivered, [first.current_session])
                self.assertTrue(staff.mark_delivery_proof(reservation, "accepted"))
                self.assertEqual(send.send(options).outcome, "skipped")
                self.assertTrue(staff.delivery_recorded(director.id, delivery_id))
        self.assertEqual(delivered, [first.current_session])


@final
class UnitWatchdogTests(unittest.TestCase):
    shared_move = staticmethod(stop_resume.move_sessions)
    shared_resume = staticmethod(stop_resume.resume)
    fixture: fixtures.RefusalWatchTests = fixtures.RefusalWatchTests()
    home: Path = Path()
    doc: Path = Path()
    runs: Path = Path()
    units: dict[str, inventory.Session] = {}
    finished: set[str] = set()
    retired: set[str] = set()
    commands: list[list[str]] = []
    notices: list[str] = []
    refused: set[str] = set()
    pending: list[list[str]] = []
    finish_jobs: bool = True

    @override
    def setUp(self) -> None:
        _ = self.enterContext(redirect_stdout(io.StringIO()))
        _ = self.enterContext(redirect_stderr(io.StringIO()))
        self.fixture = set_up_fixture(self.addCleanup, fixtures.RefusalWatchTests())
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory())) / "conf"
        FixtureConfiguration.capture(Path(os.environ["CONF_DIR"])).copy_to(configuration)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))
        _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config/shutdown.conf",
                                     configuration / "shutdown.conf")
        self.home = self.fixture.home
        _ = self.enterContext(patch.object(send, "STATE", self.home / "state/message"))
        write_staff_launch_accounts(self.home, claude="claude1")
        _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf")
        _ = self.enterContext(isolated_staff_file(self.home / "staff.json", {}))
        _ = showrunner_relationship("fixture")
        self.doc = self.home / "fixture-production.md"
        self.units = {}
        self.runs = self.home / "runs"
        self.runs.mkdir()
        self.finished = set()
        self.retired = set()
        self.commands = []
        self.notices = []
        self.refused = set()
        self.pending = []
        self.finish_jobs = True
        _ = self.enterContext(patch.object(staff, "local_snapshot", side_effect=self.current_staff))
        _ = self.enterContext(patch.object(staff, "initial_snapshot", side_effect=self.current_staff))
        _ = self.enterContext(patch.object(pane_record, "RECORD_DIR", self.home / "panes"))
        _ = self.enterContext(patch.object(hook_pane_record, "RECORD_DIR", self.home / "panes"))
        # A stop publishes a prompt cancellation; keep it in the fixture home even when stall_watch was imported first.
        _ = self.enterContext(patch.object(stall_watch, "STATE_DIR", self.home / "stall-watch"))
        _ = self.enterContext(patch.object(stop_resume, "resume", side_effect=self.resume))
        _ = self.enterContext(patch.object(sessions, "session_liveness", side_effect=self.session_liveness))
        _ = self.enterContext(patch.object(unit_lookup, "runs_dir", return_value=self.runs))
        _ = self.enterContext(patch.object(unit_lookup, "every_labeled_session", side_effect=self.marked))
        _ = self.enterContext(patch.object(showrunners, "registered_showrunners", return_value=showrunners.ShowrunnerDiscovery([
            showrunners.Showrunner(session="fixture-showrunner", socket="/fixture.sock", name="fixture", zone="UTC", doc=str(self.doc))])))
        _ = self.enterContext(patch.object(showrunners, "tell", side_effect=self.tell))
        _ = self.enterContext(patch.object(quota_alert, "tell_user", return_value=quota_alert.PushSent()))
        _ = self.enterContext(patch.object(stop_resume, "_send_move_push"))
        _ = self.enterContext(patch.object(move_faults, "send", return_value=True))
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=self.command))
        _ = self.enterContext(patch.object(pane_reader, "herdr_binary", return_value=MISSING_HERDR_BIN))
        _ = self.enterContext(patch.object(pane_reader.HerdrReader, "panes", return_value=[]))
        _ = self.enterContext(patch.object(herdr.Herdr, "agents", return_value=[]))
        _ = self.enterContext(patch.object(herdr.Herdr, "close_restore_placeholders"))
        _ = self.fixture.groups(units="claude2")
        # Every account read, launch permission and message leaf is provided by the fixture.
        self.assertEqual(accounts.setup("claude4"), [])
        _ = (accounts.account_dir("claude4") / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "four@example.invalid"}}))
        _ = (self.home / "notes/claude4.md").write_text("---\nlogin: four@example.invalid\n---\n")
        self.fixture.reading("four@example.invalid", 80)
        # The units group selects the account that every unit launch below uses.
        _ = self.fixture.groups(units="claude4")
        self.write_doc()

    def session_liveness(self, identity: str,
                         ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
        registry = sessions.read_registry()
        with patch.object(session_records, "running_session", return_value=True):
            return session_records.session_liveness(identity, registry)

    def write_doc(self) -> None:
        for name in self.units:
            tree = self.home / name
            member = next((row for row in self.fixture.membership().find(kind="unit") if row.name == name), None)
            if member is None:
                member = recorded_unit("fixture", name, tree, self.doc, plan="docs/plan.md")
            if name in self.retired:
                _ = staff.set_worktree(member.id, staff.RemovedWorktree(local_machine(), tree), expected=member.worktree)
            tree.mkdir(exist_ok=True)
            _ = run_process([GIT, "init", "-b", "fixture", str(tree)], check=True, capture_output=True)
            events: list[dict[str, object]] = [{"event_type": "run_started", "owner_staff_id": member.id,
                                              "working_dir": str(tree), "run_started_at": 1}]
            if name in self.finished:
                events.append({"event_type": "run_finished"})
            _ = (self.runs / (name + ".jsonl")).write_text("\n".join(json.dumps(event) for event in events))
        _ = self.doc.write_text("# Fixture\n")

    def add_unit(self, name: str, *, label: str = "claude4") -> inventory.Session:
        owner = self.fixture.owner(name, host="unit", label=label)
        Path(cast(str, owner["cwd"])).mkdir(parents=True, exist_ok=True)
        self.units[name] = owner
        self.write_doc()
        entry = pane_record.launch(name, name, cast(str, owner["cwd"]),
            {"CLAUDE_CONFIG_DIR": str(accounts.account_dir(label)), ('' + 'SHOWRUNNER_' + 'UNIT'): "fixture",
             ('' + 'SHOWRUNNER_' + 'UNIT_ID'): name}, ["claude", "-n", owner["name"]])
        write_text_atomic(accounts.account_dir(label) / "projects/fixture" / f"{owner['session_id']}.jsonl", "")
        pane_record.write("shared", entry)
        identity = accounts.account_identity(accounts.account_dir(label))
        assert isinstance(identity, agent_accounts.NumberedAccount)
        return owner

    def marked(self) -> unit_lookup.LabeledProductions:
        known = {entry["sessionId"] for entry in self.fixture.live}
        found: dict[str, unit_lookup.LabeledSession] = {}
        for name, owner in self.units.items():
            claude = (unit_lookup.LiveClaude(owner["name"], owner["session_id"], "/fixture.sock", owner["pid"])
                      if owner["session_id"] in known else unit_lookup.ClaudeNotRunning())
            found[name] = unit_lookup.LabeledSession(name, claude,
                unit_lookup.Place("shared", name), identity=unit_lookup.LiveSession(owner["session_id"]))
        return unit_lookup.group_labeled_sessions((unit for unit in found.values()),
                                                  record=self.current_staff())

    def die(self, *names: str) -> None:
        self.fixture.live[:] = [entry for entry in self.fixture.live if entry["sessionId"] not in names]

    def revive(self, identity: str, label: str) -> None:
        owner = self.units[identity]
        owner["config_dir"] = str(accounts.account_dir(label))
        self.die(identity)
        self.fixture.live.append(sessions.SessionRecord(pid=owner["pid"], sessionId=identity, name=owner["name"],
            procStart=owner["proc_start"], messagingSocketPath="/fixture.sock", updatedAt=1, tmux="", formerNames=[]))

    def tell(self, _name: str, _key: str, text: str, *, sender: str = "") -> str:
        _ = sender
        self.notices.append(text)
        return "told fixture"

    def resume(self, identity: str, *, why: str, to: str, client: object = None) -> stop_resume.ClaudeUp | stop_resume.ResumeFailed:
        del client
        self.assertEqual(why, "unit watchdog recovery")
        self.commands.append(["resume", identity, "--to", to, "--only", identity])
        if not Path(cast(str, self.units[identity]["cwd"])).is_dir():
            return stop_resume.ResumeFailed(identity, "folder no longer exists")
        if to in self.refused:
            return stop_resume.ResumeFailed(identity, "fixture refused")
        self.revive(identity, to)
        return stop_resume.ClaudeUp(identity, identity, to)

    def command(self, argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if argv[0] == "git":
            return run_process([GIT, *argv[1:]], capture_output=True, text=True, check=False)
        if argv[:2] == ["bash", "-c"] and argv[3:4] == ["launch-settings"]:
            return run_process(argv, input=cast(str, options["input"]), env=cast(dict[str, str], options["env"]),
                               capture_output=True, text=True, check=False)
        self.assertIn("--recover", argv)
        self.assertLessEqual(cast(float, options["timeout"]), 5)
        self.assertIn("--no-block", argv)
        self.assertIn("--user", argv)
        self.pending.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def complete_jobs(self) -> None:
        if self.finish_jobs:
            pending, self.pending = self.pending, []
            for argv in pending:
                offset = argv.index("--recover")
                with patch.object(staff, "snapshot", side_effect=self.current_staff):
                    unit_watchdog._finish_recovery(argv[offset + 1], argv[offset + 2], Path(argv[offset + 3]), argv[offset + 4])  # pyright: ignore[reportPrivateUsage]

    def pass_at(self, minute: int, *, dry_run: bool = False, exited: unit_watchdog.ExitRecovery | None = None) -> list[str]:
        if not dry_run:
            self.complete_jobs()
        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            return unit_watchdog.run(NOW + timedelta(minutes=minute), dry_run=dry_run, exited=exited)

    def recover_queued(self, source: unit_watchdog.RecoverySource) -> tuple[str | unit_watchdog.RecoveryPending, list[list[str]]]:
        self.commands.clear()
        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            failure = unit_watchdog._restart(source.label, source.session["session_id"], source.identity)  # pyright: ignore[reportPrivateUsage]
        return failure, self.commands

    def test_partial_discovery_keeps_unobserved_recovery_and_checks_healthy_units(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        _ = self.pass_at(0)
        saved = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        saved["missing"] = unit_watchdog.DownOutage(
            first_seen=NOW.isoformat(), alert_context=unit_watchdog.RecoveryOwner(production="missing", unit="beta"),
            job=unit_watchdog.RecoveryJob(result=str(self.home / "pending-result"), started=NOW.isoformat(), source="fixture"))
        unit_watchdog._write_state(saved)  # pyright: ignore[reportPrivateUsage]
        runner = showrunners.Showrunner(session="fixture-showrunner", socket="/fixture.sock", name="fixture",
                                       zone="UTC", doc=str(self.doc))
        partial = showrunners.ShowrunnerDiscovery([runner], (
            showrunners.ShowrunnerLookupFailure("missing", "fixture lookup unavailable"),))
        with patch.object(showrunners, "registered_showrunners", return_value=partial):
            with self.assertRaisesRegex(OSError, "fixture lookup unavailable"):
                _ = self.pass_at(2)
        current = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(current["missing"], saved["missing"])
        self.assertIn("job", current["alpha"], "the healthy production must still start recovery")
        self.complete_jobs()
        self.assertEqual(len(self.commands), 1)

    def test_test_discovery_reports_one_failure_after_live_recovery_dispatch(self) -> None:
        from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive

        _ = self.add_unit("alpha")
        self.die("alpha")
        _ = self.pass_at(0)

        def discover(report: Callable[[str], None], *, kind: Literal["unit", "test_unit"] = "unit"
                     ) -> dict[tuple[str, str], unit_watchdog.RecoverySource | unit_watchdog.NoRecovery]:
            if kind == "test_unit":
                self.assertIn("job", unit_watchdog._read_state()["alpha"])  # pyright: ignore[reportPrivateUsage]
                lock = unit_watchdog._state_file().with_suffix(".lock")  # pyright: ignore[reportPrivateUsage]
                self.assertIs(probe_existing_exclusive(lock), LockAvailability.AVAILABLE)
                raise OSError("fixture test lookup failed")
            return sources(report, kind=kind)

        with patch.object(unit_watchdog, "_sources", side_effect=discover):
            lines = self.pass_at(2)
            exit_report = self.pass_at(2, exited=unit_watchdog.ExitRecovery("alpha", None))
        self.assertEqual([line for line in lines if "fixture test lookup failed" in line],
                         ["watchdog: test unit discovery: fixture test lookup failed"])
        self.assertFalse(any("test lookup" in line for line in exit_report))
        self.complete_jobs()
        self.assertEqual(len(self.commands), 1)

    def test_interrupted_cleanup_resumes_without_sending_notices_to_live_sessions(self) -> None:
        for name in ("alpha", "beta", "gamma"):
            _ = self.add_unit(name)
        self.die("alpha", "beta", "gamma")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        write = unit_watchdog._write_state  # pyright: ignore[reportPrivateUsage]
        def interrupted(state: dict[str, unit_watchdog.DownOutage]) -> None:
            write(state)
            raise SystemExit("notes pass killed")
        with patch.object(unit_watchdog, "_write_state", side_effect=interrupted):
            with self.assertRaisesRegex(SystemExit, "notes pass killed"):
                _ = self.pass_at(4)
        self.assertEqual(set(unit_watchdog._read_state()), {"beta", "gamma"})  # pyright: ignore[reportPrivateUsage]
        _ = self.pass_at(6)
        self.assertEqual(self.notices, [])
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(self.commands), 3)

    def test_live_outages_are_cleared_in_one_pass_without_a_notice_queue(self) -> None:
        for name in ("alpha", "beta", "gamma"):
            _ = self.add_unit(name)
        self.die("alpha", "beta", "gamma")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        _ = self.pass_at(4)
        self.assertEqual(self.notices, [])
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(self.commands), 3)

    def test_live_outages_keep_the_failure_ids_of_both_sessions(self) -> None:
        active_ids: dict[str, str] = {}
        for name, account_label in (("alpha", "claude3"), ("beta", "claude4")):
            _ = self.add_unit(name)
            notice = shutdown_failures.prepare(name, unit_watchdog.RestartFailureNotice(
                account=account_label, generation="first", session=name, reference=name))
            active_ids[name] = notice.get("failure_id", "")
        self.die("alpha", "beta")
        _ = self.pass_at(0)
        self.revive("alpha", "claude3")
        _ = self.pass_at(1, dry_run=True)
        _ = self.pass_at(1)
        _ = self.pass_at(2)
        _ = self.pass_at(3)
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        for name in ("alpha", "beta"):
            failure = shutdown_failures.active(name)
            self.assertIsInstance(failure, shutdown_failures.ActiveRestartFailure)
            assert isinstance(failure, shutdown_failures.ActiveRestartFailure)
            self.assertEqual(failure.id, active_ids[name])

    def test_standalone_watchdog_and_manual_retries_share_one_accepted_notice(self) -> None:
        _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config/notify.conf",
                                     Path(os.environ["CONF_DIR"]) / "notify.conf")
        _ = self.add_unit("alpha")
        self.die("alpha")
        self.refused.add("claude4")
        notice = unit_watchdog.RestartFailureNotice(account="claude4", generation="first",
                                                    session="alpha", reference="alpha")
        outcomes: list[str] = []
        window = conf.read("accounts").whole("move.alert_repeat_minutes")

        def push(text: RenderedPush, key: str) -> bool:
            argv = user_send_argv(text, key=key)
            result = send.send(send.parse(["--here", *argv[2:], "--repeat-minutes", str(window)]))
            outcomes.append(result.outcome)
            return result.outcome in ("sent", "skipped")

        with (patch.object(stop_resume, "_send_move_push", side_effect=push),
              patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel,
              patch.object(send, "now", return_value=NOW) as send_clock):
            self.assertTrue(stop_resume.send_restart_failure("alpha", notice))
            first = shutdown_failures.active("alpha")
            self.assertIsInstance(first, shutdown_failures.ActiveRestartFailure)
            assert isinstance(first, shutdown_failures.ActiveRestartFailure)
            _ = self.pass_at(0)
            exited = unit_watchdog.ExitRecovery("alpha", {**notice, "generation": "watchdog"})
            _ = self.pass_at(1, exited=exited)
            self.assertTrue(exited.managed)
            outage = unit_watchdog._read_state()["alpha"]  # pyright: ignore[reportPrivateUsage]
            assert "restart_notices" in outage
            saved = outage["restart_notices"][first.id]
            self.assertEqual(saved.get("failure_id"), first.id)
            lines = self.pass_at(2)
            self.assertTrue(any("fixture refused" in line for line in lines))
            self.revive("alpha", "claude4")
            _ = self.pass_at(3)
            self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
            send_clock.return_value = NOW + timedelta(minutes=window + 60)
            self.assertTrue(stop_resume.send_restart_failure("alpha", {**notice, "generation": "manual"}))
            self.assertEqual(shutdown_failures.active("alpha"), first)
        self.assertEqual(outcomes, ["sent"])
        channel.assert_called_once()

    def test_idle_rerun_sends_nothing_and_preserves_completed_state(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        for minute in (0, 2, 4):
            _ = self.pass_at(minute)
        path = self.home / ".local/state/accounts/unit_watchdog.json"
        saved, written = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(showrunners, "tell") as told:
            self.assertEqual(self.pass_at(6), [])
            self.assertEqual(self.pass_at(8), [])
        told.assert_not_called()
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(path.stat().st_mtime_ns, written)
        self.assertEqual(self.notices, [])
        self.assertEqual(len(self.commands), 1)

    @contextmanager
    def stop_process_leaves(self) -> Generator[None]:
        proc = self.home / "stop-proc"
        for owner in self.units.values():
            fake_unit_host.process({"HERDR_PROC": str(proc)}, owner["pid"], 1, ["claude"], {}, cwd=self.home)

        def reader_liveness(identity: str) -> (
                reader_sessions.LiveSessionProcess | reader_sessions.SessionNotLive | reader_sessions.SessionLivenessUnknown):
            observed = self.session_liveness(identity)
            if isinstance(observed, sessions.SessionLivenessUnknown):
                return reader_sessions.SessionLivenessUnknown(observed.reason)
            return (reader_sessions.LiveSessionProcess(observed.pid) if isinstance(observed, sessions.LiveSessionProcess)
                    else reader_sessions.SessionNotLive())

        unread_names = LaunchNamesNotRead()

        def tab(reference: str, *, names: LaunchNames | LaunchNamesNotRead = unread_names) -> herdr.TabSession:
            _ = names
            row = self.current_staff().by_member_reference(reference)
            identity = str(row.current_session) if row is not None else reference
            return herdr.TabSession(identity, self.units[identity]["name"], "fixture", identity)

        def signal_claude(pid: int, requested: int) -> None:
            self.assertEqual(requested, signal.SIGTERM)
            self.die(*(name for name, owner in self.units.items() if owner["pid"] == pid))

        def process(pid: int, started: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            self.assertEqual(started, "fixture-start")
            return (sessions.LiveSessionProcess(pid) if any(entry["pid"] == pid for entry in self.fixture.live)
                    else sessions.SessionNotLive())

        def native_process(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
            self.assertEqual(kind, "claude")
            owner = next(entry for entry in self.fixture.live if entry["pid"] == pid)
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(owner["sessionId"]), "fixture-start", {})

        def panes() -> list[pane_reader.PaneIdentity]:
            return [{"pane_id": identity, "terminal_id": "terminal-" + identity, "workspace_id": "fixture",
                     "tab_id": "tab-" + identity, "label": owner["name"], "session_id": identity}
                    for identity, owner in self.units.items()]

        def process_info(*arguments: str) -> dict[str, object]:
            identity = arguments[-1]
            owner = self.units[identity]
            live = isinstance(self.session_liveness(identity), sessions.LiveSessionProcess)
            pid = owner["pid"] if live else 998042
            return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": pid,
                "foreground_processes": [{"pid": pid, "name": "claude" if live else "zsh",
                                          "argv": ["claude"] if live else ["zsh"]}]}}

        with (patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
              patch.object(pane_reader, "_PLATFORM", "linux"),
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, ())),
              patch.object(reader_sessions, "session_liveness", side_effect=reader_liveness),
              patch.object(herdr, "shared_session", return_value="shared"),
              patch.object(pane_reader, "native_process", side_effect=native_process),
              patch.object(pane_reader.HerdrReader, "panes", side_effect=panes),
              patch.object(pane_reader.HerdrReader, "result", side_effect=process_info),
              patch.object(pane_record, "seed", return_value=0),
              patch.object(stop_resume, "_tab_of", side_effect=tab),
              patch.object(sessions, "process_start", return_value="fixture-start"),
              patch.object(sessions, "process_liveness", side_effect=process),
              # This fixture supplies signals; shutdown tests check the workspace guard.
              patch.object(stop_resume, "_signal_process", side_effect=signal_claude),
              patch.object(os, "kill", side_effect=signal_claude)):
            yield

    def test_public_stop_keeps_a_unit_down_across_watchdog_ticks(self) -> None:
        owner = self.add_unit("alpha")
        _ = self.add_unit("beta")
        with self.stop_process_leaves():
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped("alpha", owner["pid"]))
        for minute in (0, 2, 4):
            _ = self.pass_at(minute)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.pending, [])
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, {"beta"})
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(pane_record.read("shared")["alpha"].get("ended", False))
        self.assertFalse(pane_record.read("shared")["beta"].get("ended", False))

    def test_failed_move_starts_watchdog_recovery_at_once_on_the_group_account(self) -> None:
        self.check_failed_move_recovery(clear=False)

    def test_clear_keeps_the_failed_group_move_for_watchdog_recovery(self) -> None:
        self.check_failed_move_recovery(clear=True)

    def check_failed_move_recovery(self, clear: bool) -> None:
        _ = self.add_unit("alpha")
        # The launch is on claude4 and the units group selects claude2, so the result shows which one recovery uses.
        _ = self.fixture.groups(units="claude2")
        with (self.stop_process_leaves(), patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}),
              patch.object(staff, "snapshot", side_effect=self.current_staff),
              patch.object(stop_resume, "resume", return_value=stop_resume.ResumeFailed("alpha", "never started"))):
            intent = moves.ExplicitMoveTarget.GROUP_ACCOUNT if clear else moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
            self.assertEqual(self.shared_move(["alpha"], "claude2", why="account move", intent=intent),
                             [stop_resume.ResumePending("alpha", "claude2", "never started")])
        self.assertFalse(pane_record.read("shared")["alpha"].get("ended", False))
        # After its row lock closes, the move hands the unit to the watchdog, which starts it on the group account.
        self.assertEqual(len(self.pending), 1)
        self.assertEqual(self.pending[0][self.pending[0].index("--recover") + 1], "claude2")
        self.assertEqual(len(self.notices), 1)
        if clear:
            batch, = moves.read_move_progress()
            self.assertEqual(moves.clear_moves(batch.batch_id), 1)
        with patch.object(stop_resume, "move_sessions", self.shared_move):
            for minute in (0, 2, 4):
                _ = self.pass_at(minute)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude2", "--only", "alpha"]])
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, {"alpha"})

    def test_move_keeps_a_unit_running_when_its_restart_cannot_be_proved(self) -> None:
        _ = self.add_unit("alpha")
        blocked = replace(self.marked(), registry_failures=("fixture registry unreadable",))
        refusal = f"{stop_resume._NO_RESTART_PROOF}: fixture registry unreadable"  # pyright: ignore[reportPrivateUsage]
        with (self.stop_process_leaves(), patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}),
              patch.object(unit_lookup, "every_labeled_session", return_value=blocked),
              patch.object(stop_resume, "resume") as resume):
            self.assertEqual(self.shared_move(["alpha"], "claude2", why="account move"),
                             [stop_resume.StopFailed("alpha", refusal)])
        resume.assert_not_called()
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, {"alpha"})
        self.assertEqual(self.pending, [])

    def test_live_move_holds_watchdog_recovery_until_row_release(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        _ = self.pass_at(0)
        row = self.current_staff().by_current_session("alpha")
        assert row is not None
        with staff.slot_operation(row.id, row.name), staff.mark_row_move(row.id, "claude2"):
            _ = self.pass_at(2)
            self.assertEqual(self.pending, [])
            with patch.object(staff, "snapshot", side_effect=self.current_staff):
                failure = unit_watchdog._restart("claude4", "alpha", row.id)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(failure, "account move in progress")
            self.assertEqual(self.commands, [])
        _ = self.pass_at(4)
        self.assertEqual(len(self.pending), 1)
        self.complete_jobs()
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])

    def test_recovery_holds_the_row_from_the_liveness_read_through_the_resume(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        row = self.current_staff().by_current_session("alpha")
        assert row is not None

        def liveness(_session: str) -> sessions.SessionNotLive:
            self.assertIsInstance(staff.row_activity(row.id), staff.RowBusy)
            return sessions.SessionNotLive()

        def resume(session: str, **_options: object) -> stop_resume.ClaudeUp:
            self.assertIsInstance(staff.row_activity(row.id), staff.RowBusy)
            return stop_resume.ClaudeUp(session, "fixture-pane", "claude4")

        with (patch.object(staff, "snapshot", side_effect=self.current_staff),
              patch.object(sessions, "session_liveness", side_effect=liveness) as observed,
              patch.object(stop_resume, "resume", side_effect=resume) as resumed):
            failure = unit_watchdog._restart("claude4", row.current_session, row.id)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(failure, "")
        observed.assert_called_once_with(row.current_session)
        resumed.assert_called_once_with(row.current_session, why="unit watchdog recovery", to="claude4")
        self.assertIsInstance(staff.row_activity(row.id), staff.RowAvailable)

    def test_explicit_resume_after_public_stop_allows_recovery_of_a_later_crash(self) -> None:
        from scripts.production import session_staff

        owner = self.add_unit("alpha")
        _ = self.fixture.groups(units="claude2")
        member = next(row for row in self.fixture.membership().find(kind="unit") if row.name == "alpha")
        record = staff.StaffSnapshot(tuple(
            replace(row, current_session=staff.StaffId(owner["session_id"])) if row.id == member.id else row
            for row in staff.snapshot().rows))

        def start(tab: herdr.TabSession, entry: pane_launch.CurrentLaunch, label: str, message: str) -> sessions.LiveSessionProcess:
            self.assertIn("maintenance", message)
            self.assertEqual((tab.pane_id, entry["session_id"], label), ("alpha", "alpha", "claude2"))
            environment = {**entry["environment"], "HERDR_ENV": "1", "HERDR_SESSION": "shared",
                           "HERDR_PANE_ID": tab.pane_id, "CLAUDE_CONFIG_DIR": entry["environment"]["CLAUDE_CONFIG_DIR"]}
            payload = json.dumps({"session_id": "alpha", "cwd": owner["cwd"]})
            proof = ClaudeForegroundSocket("shared", tab.pane_id, owner["pid"])
            with (patch.dict(os.environ, environment),
                  patch.object(pane_reader, "session_socket_request", side_effect=proof.request),
                  patch.object(os, "getppid", return_value=owner["pid"]),
                  patch.object(staff, "runtime_id", return_value=owner["session_id"]),
                  patch.object(sys, "stdin", io.StringIO(payload)),
                  patch.object(hook_pane_record, "process_arguments",
                               return_value=["claude", *stop_resume.resume_arguments(entry)])):
                with self.assertRaises(SystemExit) as exited:
                    _ = runpy.run_path(str(stop_resume.SCRIPTS / "hooks/session-start-pane-record.py"), run_name="__main__")
                self.assertEqual(exited.exception.code, 0)
            self.revive("alpha", label)
            return sessions.LiveSessionProcess(owner["pid"])

        config = accounts.account_dir("claude2")
        with self.stop_process_leaves():
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped("alpha", owner["pid"]))
            self.assertTrue(pane_record.read("shared")["alpha"].get("ended", False))
            panes = self.marked().units.get("fixture", {})
            evidence = session_staff.SessionLabelObservations(tuple(panes.values()))
            with (patch.object(stop_resume, "_start_session", side_effect=start),
                  patch.object(unit_lookup, "observed_session_labels", return_value=evidence),
                  patch.object(herdr.Herdr, "retitle", return_value=False) as retitle,
                  patch.object(staff, "initial_snapshot", return_value=record),
                  patch.object(stop_resume, "_detach")):
                result = self.shared_resume("alpha", why="maintenance complete")
                row = record.by_current_session(owner["session_id"])
                assert row is not None
                retitle.assert_called_once_with("alpha", row.name)
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        entry = pane_record.read("shared")["alpha"]
        self.assertFalse(entry.get("ended", False))
        self.assertEqual((entry.get("staff_id"), str(cast(staff.SessionHome, pane_launch.config_home(entry)).path)), (member.id, str(config)))
        self.assertFalse(any(name.startswith("SHOWRUNNER_") for name in entry["environment"]))
        self.die("alpha")
        for minute in (0, 2, 4):
            _ = self.pass_at(minute)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude2", "--only", "alpha"]])
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, {"alpha"})

    def test_crashed_unit_without_any_record_resumes_in_its_tab_on_the_group_account(self) -> None:
        _ = self.add_unit("alpha")
        for path in (self.home / "shutdown").rglob("*.json"):
            path.unlink()
        self.die("alpha")
        with redirect_stderr(io.StringIO()):
            _ = self.pass_at(0)
            self.assertEqual(self.commands, [])
            _ = self.pass_at(2)
            _ = self.pass_at(4)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])
        self.assertEqual(self.notices, [])
        self.assertEqual({item["sessionId"] for item in self.fixture.live}, {"alpha"})

    def test_crashed_unit_without_a_pane_launch_record_stays_down(self) -> None:
        _ = self.add_unit("alpha")
        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            self.assertEqual(pane_record.forget_unit("alpha"), ["shared:alpha"])
        self.die("alpha")
        with patch.object(pane_record, "launch_for_session", wraps=pane_record.launch_for_session) as launches:
            lines = self.pass_at(0)
        launches.assert_called_once_with("alpha")
        self.assertEqual(self.pass_at(2, dry_run=True), [])
        self.assertEqual(self.pending, [])
        for minute in (2, 4):
            lines.extend(self.pass_at(minute))
        self.assertEqual(lines, [])
        self.assertEqual(self.commands, [])
        self.assertEqual({item["sessionId"] for item in self.fixture.live}, set())
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]

    def test_missing_folder_without_a_pane_launch_record_stays_down(self) -> None:
        owner = self.add_unit("alpha")
        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            self.assertEqual(pane_record.forget_unit("alpha"), ["shared:alpha"])
        self.die("alpha")
        folder = owner["cwd"]
        assert isinstance(folder, str)
        Path(folder).rmdir()
        lines: list[str] = []
        for minute in (0, 2, 4):
            lines.extend(self.pass_at(minute))
        self.assertEqual(lines, [])
        self.assertEqual(self.commands, [])
        self.assertEqual(self.fixture.live, [])

    def test_crashed_unit_with_a_live_launch_record_restarts(self) -> None:
        _ = self.add_unit("alpha")
        self.assertFalse(pane_record.read("shared")["alpha"].get("ended", False))
        self.die("alpha")
        for minute in (0, 2, 4):
            _ = self.pass_at(minute)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])
        self.assertEqual({item["sessionId"] for item in self.fixture.live}, {"alpha"})
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]

    def test_crashed_unit_waits_while_its_account_has_no_quota(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        empty = accounts.ExhaustedAccount("claude4", NOW + timedelta(days=1))
        with patch.object(accounts, "exhausted_account", return_value=empty) as read:
            for minute in (0, 2, 4):
                _ = self.pass_at(minute)
            self.assertEqual(self.commands, [])
            self.assertEqual(read.call_args.args[0], "claude4")
        for minute in (6, 8, 10):
            _ = self.pass_at(minute)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])

    def test_newest_ended_launch_keeps_a_unit_down_and_removes_its_outage(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        self.assertEqual(self.pass_at(0), [])
        entry = pane_record.read("shared")["alpha"]
        entry["written_at"] = "2026-10-30T01:00:00+00:00"
        pane_record.write("shared", entry)
        ended = entry.copy()
        ended.update(pane_id="new-alpha", ended=True, written_at="2026-10-31T01:00:00+00:00")
        pane_record.write("shared", ended)
        for minute in (2, 4):
            self.assertEqual(self.pass_at(minute), [])
        self.assertEqual(self.commands, [])
        self.assertEqual(self.pending, [])
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]

    def test_older_launch_without_an_end_mark_still_recovers_its_conversation(self) -> None:
        _ = self.add_unit("alpha")
        path = pane_record.record_path("shared")
        entries = cast(dict[str, dict[str, object]], json.loads(path.read_text()))
        _ = entries["alpha"].pop("ended")
        _ = path.write_text(json.dumps(entries))
        self.die("alpha")
        for minute in (0, 2, 4):
            _ = self.pass_at(minute)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])
        self.assertEqual(self.notices, [])

    def test_recordless_crash_alerts_once_and_a_new_live_generation_allows_the_next_alert(self) -> None:
        _ = self.add_unit("alpha")
        self.refused.add("claude4")
        self.die("alpha")
        with patch.object(quota_alert, "tell_user", return_value=quota_alert.PushSent()) as phone:
            for minute in (0, 2, 4, 6, 8):
                _ = self.pass_at(minute)
            phone.assert_not_called()
            self.assertNotIn("alerted", unit_watchdog._read_state()["alpha"])  # pyright: ignore[reportPrivateUsage]
            self.revive("alpha", "claude4")
            _ = self.pass_at(10)
            self.die("alpha")
            for minute in (12, 14, 16, 18):
                _ = self.pass_at(minute)
            self.assertEqual(phone.call_count, 0)

    def queued_unit(self) -> unit_watchdog.RecoverySource:
        _ = self.add_unit("alpha")
        self.die("alpha")
        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            source = unit_watchdog._sources()[("fixture", "alpha")]  # pyright: ignore[reportPrivateUsage]
        assert isinstance(source, unit_watchdog.RecoverySource)
        return source

    def test_group_account_decides_recovery_account_after_a_moved_launch(self) -> None:
        _ = self.add_unit("alpha")
        old = pane_record.resume_launch(pane_record.read("shared")["alpha"])
        old["written_at"] = "2026-10-30T01:00:00+00:00"
        pane_record.write("shared", old)
        moved = pane_record.launch("new-alpha", "alpha", old["cwd"],
            {"CLAUDE_CONFIG_DIR": str(accounts.account_dir("claude2")), ('' + 'SHOWRUNNER_' + 'UNIT'): "fixture",
             ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "alpha"}, ["claude", "-n", "alpha"])
        pane_record.write("shared", moved)
        self.die("alpha")
        self.assertEqual(pane_record.launch_for_session("alpha"), pane_record.read("shared")["new-alpha"])
        self.assertEqual(self.pass_at(0), [])
        self.assertEqual(self.pending, [])
        self.assertEqual(unit_watchdog._read_state()["alpha"]["first_seen"], NOW.isoformat())  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.pass_at(2), [])
        self.assertEqual(len(self.pending), 1)
        self.assertEqual(self.pending[0][self.pending[0].index("--recover") + 1], "claude4")
        _ = self.pass_at(4)
        self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])

    def test_bad_launch_beside_crashed_unit_does_not_stop_recovery(self) -> None:
        for failure in (OSError("launch unreadable"), ValueError("launch invalid")):
            with self.subTest(failure=type(failure).__name__):
                _ = self.add_unit("bad")
                _ = self.add_unit("alpha")
                self.die("bad", "alpha")
                original = pane_record.launch_for_session

                def launch(identity: str) -> pane_record.PaneLaunch | None:
                    if identity == "bad":
                        raise failure
                    return original(identity)

                with patch.object(pane_record, "launch_for_session", side_effect=launch):
                    first = self.pass_at(0)
                    self.assertTrue(any("bad" in line and str(failure) in line for line in first), first)
                    self.assertIn("alpha", unit_watchdog._read_state())  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(self.pending, [])
                    _ = self.pass_at(2)
                    self.assertEqual(len(self.pending), 1)
                    self.assertEqual(self.pending[0][self.pending[0].index("--recover") + 2], str(next(row for row in self.fixture.membership().find(kind="unit") if row.name == "alpha").id))
                    _ = self.pass_at(4)
                self.assertEqual(self.commands, [["resume", "alpha", "--to", "claude4", "--only", "alpha"]])
                self.commands.clear()
                unit_watchdog._state_file().unlink(missing_ok=True)  # pyright: ignore[reportPrivateUsage]

    def test_queued_recovery_uses_the_group_account(self) -> None:
        source = self.queued_unit()
        failure, launches = self.recover_queued(source)
        self.assertEqual(failure, "")
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][launches[0].index("--to") + 1], "claude4")

    def test_watchdog_recovers_a_unit_after_its_only_holder_exits(self) -> None:
        from scripts.production import session_staff

        owner = self.add_unit("alpha")
        self.die("alpha")
        blocked = self.marked()
        blocked.units["fixture"]["alpha"] = replace(blocked.units["fixture"]["alpha"],
            claude=session_staff.PaneHeldByNonAgents(
                "no foreground agent. Blocking processes are sleep (inside the shell tree)"))
        holder_present = True

        def marked() -> unit_lookup.LabeledProductions:
            return blocked if holder_present else self.marked()

        def observe(**_options: object) -> session_staff.SessionLabelObservations:
            return session_staff.SessionLabelObservations(tuple(marked().units["fixture"].values()))

        def release(_seconds: float) -> None:
            nonlocal holder_present
            holder_present = False

        def start(tab: herdr.TabSession, entry: pane_launch.CurrentLaunch, label: str,
                  _message: str) -> sessions.LiveSessionProcess:
            self.assertFalse(holder_present)
            self.assertEqual((tab.pane_id, entry["session_id"], label), ("alpha", "alpha", "claude4"))
            self.revive("alpha", label)
            return sessions.LiveSessionProcess(owner["pid"])

        wait = Mock(side_effect=release)
        with (self.stop_process_leaves(),
              patch.dict(os.environ, {"HERDR_PANE_ID": ""}),
              patch.object(unit_lookup, "every_labeled_session", side_effect=marked),
              patch.object(unit_lookup, "observed_session_labels", side_effect=observe),
              patch.object(stop_resume, "resume", new=self.shared_resume),
              patch.object(stop_resume, "Event", return_value=Mock(wait=wait)),
              patch.object(stop_resume, "_start_session", side_effect=start) as launch,
              patch.object(stop_resume, "_watch_resume"),
              patch.object(herdr.Herdr, "retitle", return_value=False)):
            self.assertEqual(self.pass_at(0), [])
            self.assertEqual(self.pass_at(2), [])
            self.assertEqual(len(self.pending), 1)
            self.assertTrue(holder_present)
            _ = self.pass_at(4)
        wait.assert_called_once_with(herdr.PANE_POLL_SECONDS)
        launch.assert_called_once()
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, {"alpha"})

    def test_unreadable_registry_prevents_queued_recovery(self) -> None:
        source = self.queued_unit()
        directory = sessions.sessions_dir()
        iterdir = Path.iterdir

        def denied(path: Path) -> Generator[Path]:
            if path == directory:
                raise PermissionError(path)
            yield from iterdir(path)

        with (patch.object(Path, "iterdir", new=denied),
              patch.object(stop_resume, "resume", wraps=self.resume) as resume):
            failure, launches = self.recover_queued(source)
        self.assertEqual(failure, f"session registry unreadable: {directory}")
        self.assertEqual(launches, [])
        resume.assert_not_called()

    def test_queued_recovery_keeps_its_queued_account_when_the_units_group_is_unavailable(self) -> None:
        source = self.queued_unit()
        with patch.object(accounts, "account_for_group_launch", side_effect=accounts.AccountsError("units unavailable")):
            failure, launches = self.recover_queued(source)
        self.assertEqual(failure, "")
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0][launches[0].index("--to") + 1], "claude4")

    def test_queued_recovery_delegates_missing_pane_creation_to_shared_resume(self) -> None:
        source = self.queued_unit()
        with patch.object(stop_resume, "resume", wraps=self.resume) as resume:
            failure, launches = self.recover_queued(source)
        self.assertEqual(failure, "")
        self.assertEqual(len(launches), 1)
        resume.assert_called_once_with("alpha", why="unit watchdog recovery", to="claude4")

    def test_live_units_share_one_liveness_read_and_receive_nothing_on_either_pass(self) -> None:
        for name in ("alpha", "beta", "gamma"):
            _ = self.add_unit(name)
        with (patch.object(unit_lookup, "every_labeled_session", wraps=self.marked) as reads,
              patch.object(unit_watchdog, "_fresh_units", side_effect=AssertionError("live units need no recovery scan")),
              patch.object(showrunners, "tell") as tell,
              patch.object(quota_alert, "tell_user") as phone):
            self.assertEqual(self.pass_at(0), [])
            self.assertEqual(reads.call_count, 1)
            self.assertEqual(self.pass_at(2), [])
            self.assertEqual(reads.call_count, 2)
        tell.assert_not_called()
        phone.assert_not_called()
        self.assertEqual(self.pending, [])

    def test_recovery_rechecks_a_reported_outage_and_sees_the_new_unit_pane(self) -> None:
        owner = self.add_unit("unit")
        fresh = herdr.HerdrProcess(owner["pid"], herdr.HerdrPlace("agents", "new-pane"),
            {('' + 'SHOWRUNNER_' + 'UNIT'): "fixture", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "unit"}, "claude", str(self.home))
        def observed() -> unit_lookup.LabeledProductions:
            if herdr.herdr_processes():
                return self.marked()
            return unit_lookup.LabeledProductions({"fixture": {"unit": unit_lookup.LabeledSession(
                "unit", unit_lookup.ClaudeNotRunning(), unit_lookup.Place("shared", "unit"),
                identity=unit_lookup.LiveSession(owner["session_id"]))}}, self.marked().members)
        with (patch.object(herdr, "_scan_herdr_processes", side_effect=[[], [fresh]]) as scans,
              patch.object(unit_lookup, "every_labeled_session", side_effect=observed),
              herdr.process_snapshot()):
            self.assertEqual(herdr.herdr_processes(), [])
            self.assertEqual(self.pass_at(0), [])
        self.assertEqual(scans.call_count, 2)
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.pending, [])

    def test_recovery_completion_reads_new_unit_pane_after_report_snapshot(self) -> None:
        owner = self.add_unit("unit")
        fresh = herdr.HerdrProcess(owner["pid"], herdr.HerdrPlace("agents", "new-pane"),
            {('' + 'SHOWRUNNER_' + 'UNIT'): "fixture", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "unit"}, "claude", str(self.home))
        processes: list[herdr.HerdrProcess] = []

        def observed() -> unit_lookup.LabeledProductions:
            return self.marked() if herdr.herdr_processes() else unit_lookup.LabeledProductions({})

        with (patch.object(herdr, "_scan_herdr_processes", side_effect=lambda: list(processes)),
              patch.object(unit_lookup, "every_labeled_session", side_effect=observed),
              herdr.process_snapshot()):
            self.assertEqual(herdr.herdr_processes(), [])
            processes.append(fresh)
            self.assertEqual(unit_watchdog._live_account("fixture", "unit"), "claude4")  # pyright: ignore[reportPrivateUsage]

    def test_live_unit_report_reuses_the_scan_without_starting_recovery(self) -> None:
        owner = self.add_unit("unit")
        fresh = herdr.HerdrProcess(owner["pid"], herdr.HerdrPlace("agents", "pane"), {}, "claude", str(self.home))
        def observed() -> unit_lookup.LabeledProductions:
            self.assertEqual(herdr.herdr_processes(), [fresh])
            return self.marked()
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[fresh]) as scans,
              patch.object(unit_lookup, "every_labeled_session", side_effect=observed),
              herdr.process_snapshot()):
            _ = herdr.herdr_processes()
            self.assertEqual(self.pass_at(0), [])
        self.assertEqual(scans.call_count, 1)
        self.assertEqual(self.pending, [])

    def test_idle_real_watcher_and_watchdog_share_the_report_scan(self) -> None:
        owner = self.add_unit("unit", label="claude2")
        # The unit already runs on the units group account, so the pass has no move to start.
        _ = self.fixture.groups(units="claude2")
        fresh = herdr.HerdrProcess(owner["pid"], herdr.HerdrPlace("agents", "pane"),
            {('' + 'SHOWRUNNER_' + 'UNIT'): "fixture", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "unit"}, "claude", str(self.home))
        def observed() -> unit_lookup.LabeledProductions:
            _ = herdr.herdr_processes()
            return self.marked()
        def listing(login: str | None = None, *,
                    registrations: inventory.ShowrunnerRegistrations | Literal["read timers"] = "read timers") -> list[inventory.ListedSession]:
            _ = herdr.herdr_processes()
            return self.fixture.listing(login, registrations=registrations)
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[fresh]) as scans,
              patch.object(unit_lookup, "every_labeled_session", side_effect=observed),
              patch.object(inventory, "listing", side_effect=listing),
              patch.object(staff, "snapshot", side_effect=self.current_staff),
              refusal_watch.session_observation(), herdr.process_snapshot()):
            _ = herdr.herdr_processes()  # The earlier session-table report.
            self.assertEqual(refusal_watch.run(NOW), [])
            self.assertEqual(scans.call_count, 1)
        self.assertEqual(self.pending, [])
        self.assertEqual(self.fixture.moves.calls, [])

    def test_live_report_without_fresh_confirmation_keeps_recovery_evidence(self) -> None:
        _ = self.add_unit("unit")
        self.finish_jobs = False
        self.die("unit")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        outage = state["unit"]
        assert "job" in outage
        result = Path(outage["job"]["result"])
        _ = result.write_text('"fixture evidence"')
        self.revive("unit", "claude4")
        live = self.marked()
        self.die("unit")
        absent = self.marked()
        with (patch.object(unit_lookup, "every_labeled_session", side_effect=[live, absent]),
              patch.object(unit_watchdog, "_recovery_result", return_value=unit_watchdog.RecoveryStillRunning()),
              patch.object(outage_alerts, "clear") as cleared):
            lines = self.pass_at(3)
        self.assertTrue(result.exists())
        self.assertIn("job", unit_watchdog._read_state()["unit"])  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(any("restarted on" in line for line in [*lines, *self.notices]))
        cleared.assert_not_called()

    def test_unreadable_fresh_confirmation_preserves_recovery_result_and_job(self) -> None:
        _ = self.add_unit("unit")
        self.finish_jobs = False
        self.die("unit")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        outage = state["unit"]
        assert "job" in outage
        result = Path(outage["job"]["result"])
        _ = result.write_text('"fixture evidence"')
        self.revive("unit", "claude4")
        with (patch.object(unit_watchdog, "_live_account", side_effect=OSError("fixture unreadable")),
              patch.object(outage_alerts, "clear") as cleared):
            lines = self.pass_at(3)
        self.assertEqual(result.read_text(), '"fixture evidence"')
        self.assertEqual(unit_watchdog._read_state(), state)  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(any("fixture unreadable" in line for line in lines))
        self.assertFalse(any("restarted on" in line for line in self.notices))
        cleared.assert_not_called()

    def finished_recovery(self) -> tuple[dict[str, unit_watchdog.DownOutage], Path]:
        _ = self.add_unit("unit")
        self.finish_jobs = False
        self.die("unit")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        outage = state["unit"]
        assert "job" in outage
        job = outage["job"]
        result = Path(job["result"])
        _ = result.write_text('"fixture evidence"')
        self.revive("unit", "claude4")
        return state, result

    def test_unreadable_pane_list_preserves_the_outage_and_result(self) -> None:
        from scripts.production import session_staff

        state, result = self.finished_recovery()
        self.die("unit")
        every = unit_lookup.LabeledProductions({}, self.marked().members, unreadable_pane_lists=(
            session_staff.UnreadablePaneList("agents", "pane list denied"),))
        with patch.object(unit_lookup, "every_labeled_session", return_value=every):
            dry_lines = self.pass_at(3, dry_run=True)
            lines = self.pass_at(3)
        self.assertTrue(any("pane list denied" in line for line in lines), lines)
        self.assertFalse(any("would restart" in line for line in dry_lines), dry_lines)
        self.assertEqual(result.read_text(), '"fixture evidence"')
        self.assertEqual(unit_watchdog._read_state(), state)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(self.pending), 1)

    def test_finished_recovery_keeps_evidence_when_the_second_fresh_read_is_unreadable(self) -> None:
        state, result = self.finished_recovery()
        with (patch.object(unit_watchdog, "_live_account", side_effect=["", OSError("fixture unreadable")]) as live,
              patch.object(outage_alerts, "clear") as cleared):
            lines = self.pass_at(3)
        self.assertEqual(live.call_count, 2)
        self.assertEqual(result.read_text(), '"fixture evidence"')
        self.assertEqual(unit_watchdog._read_state(), state)  # pyright: ignore[reportPrivateUsage]
        self.assertIn("watchdog: fixture/unit: fixture unreadable", lines)
        self.assertFalse(any("restarted on" in line or "retry from" in line for line in [*lines, *self.notices]))
        self.assertEqual(len(self.pending), 1)
        cleared.assert_not_called()

    def test_finished_recovery_consumes_evidence_only_after_live_confirmation(self) -> None:
        state, result = self.finished_recovery()
        checks: list[str] = []

        def confirm(_production: str, _unit: str, _source: unit_watchdog.RecoverySource) -> str:
            checks.append("checked")
            self.assertEqual(result.read_text(), '"fixture evidence"')
            self.assertEqual(unit_watchdog._read_state(), state)  # pyright: ignore[reportPrivateUsage]
            return "" if len(checks) == 1 else "claude4"

        with patch.object(unit_watchdog, "_live_account", side_effect=confirm):
            lines = self.pass_at(3)
        self.assertEqual(len(checks), 2)
        self.assertFalse(result.exists())
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertTrue(any("restarted on claude4" in line for line in lines))
        self.assertEqual(len(self.pending), 1)

    def test_finished_recovery_consumes_evidence_after_absent_confirmation_and_retries(self) -> None:
        state, result = self.finished_recovery()
        checks: list[str] = []

        def confirm(_production: str, _unit: str, _source: unit_watchdog.RecoverySource) -> str:
            checks.append("checked")
            self.assertEqual(result.read_text(), '"fixture evidence"')
            return ""

        with patch.object(unit_watchdog, "_live_account", side_effect=confirm):
            lines = self.pass_at(3)
        self.assertEqual(len(checks), 2)
        self.assertFalse(result.exists())
        after = unit_watchdog._read_state()["unit"]  # pyright: ignore[reportPrivateUsage]
        before = state["unit"]
        assert "job" in after and "job" in before
        self.assertNotEqual(after["job"], before["job"])
        self.assertTrue(any("fixture evidence; retry from claude4's pane launch" in line for line in lines))
        self.assertFalse(any("restarted on" in line for line in [*lines, *self.notices]))
        self.assertEqual(len(self.pending), 2)


    def test_finished_recovery_without_a_source_removes_the_outage_and_result(self) -> None:
        state, result = self.finished_recovery()
        unit_watchdog._write_state(state)  # pyright: ignore[reportPrivateUsage]
        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            _ = pane_record.forget_unit("unit")
        self.die("unit")
        with patch.object(unit_watchdog, "_restart") as resumed:
            lines = self.pass_at(3)
        resumed.assert_not_called()
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertFalse(result.exists())
        self.assertEqual(lines, [])
        self.assertEqual(len(self.pending), 1)

    def test_failed_result_cleanup_retries_when_a_recovery_source_returns(self) -> None:
        state, result = self.finished_recovery()
        self.pending.clear()
        unit_watchdog._write_state(state)  # pyright: ignore[reportPrivateUsage]
        entry = pane_record.read("shared")["unit"]
        _ = pane_record.forget_unit("unit")
        self.die("unit")
        unlink = Path.unlink
        failures: list[Path] = []

        def remove(path: Path, *, missing_ok: bool = False) -> None:
            if path == result and not failures:
                failures.append(path)
                raise PermissionError("fixture result cleanup denied")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", remove):
            lines = self.pass_at(3)
            self.assertIn("watchdog: fixture/unit: fixture result cleanup denied", lines)
            self.assertTrue(result.exists())
            after_failure = unit_watchdog._read_state()["unit"]  # pyright: ignore[reportPrivateUsage]
            self.assertIn("job", after_failure)
            pane_record.write("shared", entry)
            lines = self.pass_at(4)
        self.assertFalse(result.exists())
        self.assertTrue(any("fixture evidence; retry from claude4's pane launch" in line for line in lines))
        self.assertFalse(any("no longer exists" in line for line in lines))
        self.assertEqual(len(self.pending), 1)
        self.finish_jobs = True
        lines = self.pass_at(5)
        self.assertTrue(any("restarted on claude4" in line for line in lines))
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        self.assertIn("unit", {entry["sessionId"] for entry in self.fixture.live})

    def test_auto_move_recovers_every_unit(self) -> None:
        _ = self.fixture.groups(units="claude4")
        for name in ("alpha", "beta", "gamma"):
            _ = self.add_unit(name)
        self.fixture.reading("four@example.invalid", 1)
        self.fixture.next_entries(self.fixture.low_rule("10-26-outage"))
        _ = refusal_watch.run(NOW)
        self.assertEqual(self.commands, [])
        _ = refusal_watch.run(NOW + timedelta(minutes=2))
        self.complete_jobs()
        _ = refusal_watch.run(NOW + timedelta(minutes=4))
        self.assertEqual(accounts.group_accounts().get("units"), "claude2")
        self.assertEqual(next_moves.read_next_moves(), ())
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, set(self.units))
        for owner in self.units.values():
            self.assertEqual(owner.get("config_dir"), str(accounts.account_dir("claude2")))
        self.assertEqual(len(self.fixture.moves.calls), 3)


    def test_move_allows_later_crash_recovery(self) -> None:
        _ = self.fixture.groups(units="claude4")
        _ = self.add_unit("alpha")
        self.fixture.reading("four@example.invalid", 1)
        self.fixture.next_entries(self.fixture.low_rule("held-target"))
        _ = refusal_watch.run(NOW)
        self.assertEqual(len(self.fixture.moves.calls), 1)
        self.assertEqual(accounts.group_accounts().get("units"), "claude2")
        entry = pane_record.resume_launch(pane_record.read("shared")["alpha"])
        entry = pane_record.launch(entry["pane_id"], entry["session_id"], entry["cwd"],
            {"CLAUDE_CONFIG_DIR": str(accounts.account_dir("claude2"))}, ["claude", "-n", entry["name"]])
        pane_record.write("shared", entry)
        self.die("alpha")
        _ = self.pass_at(2)
        self.assertEqual(self.commands, [])
        _ = self.pass_at(4)
        _ = self.pass_at(6)
        self.assertEqual(self.commands[0][3], "claude2")
        self.assertEqual(self.notices, [])

    def test_crash_command_uses_recovery_owner_and_reports_actual_account(self) -> None:
        _ = self.add_unit("alpha")
        self.refused.add("claude2")
        self.die("alpha")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        _ = self.pass_at(4)
        self.assertEqual([argv[3] for argv in self.commands], ["claude4"])
        self.assertEqual(self.notices, [])

    def test_standing_by_unit_recovers_after_grace_while_finished_run_stays_down(self) -> None:
        _ = self.add_unit("standing")
        _ = self.add_unit("finished")
        self.finished.add("finished")
        self.write_doc()
        (self.runs / "standing.jsonl").unlink()
        self.assertIs(unit_lookup.run_state(self.home / "standing"), unit_lookup.UnitState.STANDING_BY)
        self.assertIs(unit_lookup.run_state(self.home / "finished"), unit_lookup.UnitState.RUN_FINISHED)
        self.die("standing", "finished")

        _ = self.pass_at(0)
        state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(set(state), {"standing", "finished"})
        self.assertEqual(state["standing"]["first_seen"], NOW.isoformat())
        self.assertEqual(self.pending, [])
        self.assertEqual(self.commands, [])

        _ = self.pass_at(2)
        self.assertEqual(len(self.pending), 2)
        self.assertEqual(self.commands, [])
        _ = self.pass_at(4)
        self.assertCountEqual(self.commands, [["resume", name, "--to", "claude4", "--only", name]
                                              for name in ("standing", "finished")])
        self.assertEqual({entry["sessionId"] for entry in self.fixture.live}, {"standing", "finished"})
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]


    def test_both_crash_accounts_refuse_one_push_per_outage_and_showrunner_each_pass(self) -> None:
        _ = self.add_unit("alpha")
        self.refused.update(("claude2", "claude4"))
        self.die("alpha")
        with patch.object(quota_alert, "tell_user", return_value=quota_alert.PushSent()) as phone:
            for minute in (0, 2, 4, 6, 8):
                _ = self.pass_at(minute)
            phone.assert_not_called()
            self.assertEqual(self.notices, [])
            self.assertEqual(len(self.commands), 3)
            self.revive("alpha", "claude4")
            _ = self.pass_at(10)
            self.die("alpha")
            _ = self.pass_at(12)
            _ = self.pass_at(14)
            _ = self.pass_at(16)
            self.assertEqual(phone.call_count, 0)

    def test_failed_launch_read_keeps_the_running_job_without_duplicate_recovery(self) -> None:
        _ = self.add_unit("alpha")
        self.finish_jobs = False
        self.die("alpha")
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        self.assertIn("job", state["alpha"])
        self.assertEqual(len(self.pending), 1)
        with patch.object(pane_record, "launch_for_session", side_effect=OSError("launch unreadable")):
            lines = self.pass_at(3)
        self.assertEqual(lines, ["watchdog: fixture/alpha session alpha: launch unreadable"])
        with self.subTest(pass_kind="failed read"):
            self.assertEqual(unit_watchdog._read_state(), state)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(self.pass_at(4), [])
        self.assertEqual(self.pass_at(5), [])
        self.assertEqual(unit_watchdog._read_state(), state)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(self.pending), 1)
        self.assertEqual(self.commands, [])

    def test_pending_detached_restarts_do_not_wait_or_start_duplicate_commands(self) -> None:
        self.finish_jobs = False
        for index in range(30):
            _ = self.add_unit("down-" + str(index))
        self.die(*self.units)
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        self.assertEqual(len(self.pending), 30)
        self.assertEqual(self.commands, [])
        state = cast(object, json.loads((self.home / ".local/state/accounts/unit_watchdog.json").read_text()))
        assert isinstance(state, dict)
        self.assertEqual(len(cast(dict[str, object], state)), 30)
        _ = self.pass_at(4)
        self.assertEqual(len(self.pending), 30)
        self.assertEqual(self.commands, [])

    def test_detached_restart_failure_sends_one_push_with_the_original_key(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        self.refused.add("claude4")
        notice = unit_watchdog.RestartFailureNotice(account="claude3", generation="original",
                                                    session="alpha", reference="alpha")
        exited = unit_watchdog.ExitRecovery("alpha", notice)
        with patch.object(stop_resume, "_send_move_push", return_value=True) as push:
            self.assertEqual(self.pass_at(0), [])
            self.assertEqual(self.pass_at(1, exited=exited), [])
            self.assertTrue(exited.managed)
            self.assertEqual(len(self.pending), 1)
            self.finish_jobs = False
            self.assertEqual(self.pass_at(2), [])
            push.assert_not_called()
            self.finish_jobs = True
            lines = self.pass_at(3)
            self.assertTrue(any("fixture refused; retry from" in line for line in lines))
            push.assert_called_once()
            text, key = cast(tuple[RenderedPush, str], push.call_args.args)
            outage = unit_watchdog._read_state()["alpha"]  # pyright: ignore[reportPrivateUsage]
            assert "restart_notices" in outage
            saved, = outage["restart_notices"].values()
            self.assertEqual(key, f"resume-ended:{saved.get('failure_id')}")
            self.assertEqual(text.title, "alpha did not start on claude3")
            self.assertEqual(text.message, "Action: In the natedev session, run: /agents resume alpha --to claude3")
            _ = self.pass_at(4, exited=unit_watchdog.ExitRecovery("alpha", {**notice, "generation": "later"}))
            push.assert_called_once()
            first = shutdown_failures.active("alpha")
            self.assertIsInstance(first, shutdown_failures.ActiveRestartFailure)
            assert isinstance(first, shutdown_failures.ActiveRestartFailure)
            shutdown_failures.close("alpha", first.id)
            _ = self.pass_at(5, exited=unit_watchdog.ExitRecovery("alpha", {**notice, "generation": "new-failure"}))
            self.assertEqual(push.call_count, 2)
            _text, new_key = cast(tuple[RenderedPush, str], push.call_args.args)
            self.assertNotEqual(key, new_key)

    def test_watchdog_sends_a_new_notice_after_a_stay_on_another_account(self) -> None:
        identity = "alpha"
        owner = self.add_unit(identity)
        self.die(identity)
        self.refused.add("claude4")
        first = shutdown_failures.prepare(identity, unit_watchdog.RestartFailureNotice(
            account="claude3", generation="first", session=identity, reference=identity))
        with (patch.object(stop_resume, "_send_move_push", return_value=True) as push,
              patch.object(unit_watchdog, "_code_revision", return_value="fixture")):
            _ = self.pass_at(0, exited=unit_watchdog.ExitRecovery(identity, first))
            _ = self.pass_at(1)
            push.assert_called_once()
            shutdown_failures.close(identity, first.get("failure_id", ""))
            second = shutdown_failures.prepare(identity, unit_watchdog.RestartFailureNotice(
                account="claude4", generation="second", session=identity, reference=identity))
            first_id, second_id = first.get("failure_id", ""), second.get("failure_id", "")
            _ = self.pass_at(2, exited=unit_watchdog.ExitRecovery(identity, second))
            self.assertEqual(push.call_count, 2)
            state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
            saved = state[identity]
            assert "job" in saved and "restart_notices" in saved
            self.assertTrue(saved["restart_notices"][first_id].get("delivered"))
            self.assertTrue(saved["restart_notices"][second_id].get("delivered"))
            hold = unit_watchdog.InstantExitHold(account="claude4", revision="fixture")
            saved["instant_exit_hold"] = hold
            unit_watchdog._write_state(state)  # pyright: ignore[reportPrivateUsage]
            self.finish_jobs = False
            _ = self.pass_at(3, exited=unit_watchdog.ExitRecovery(identity, first))

            self.revive(identity, "claude4")
            pid, generation = owner["pid"], owner["proc_start"]
            up = stop_resume.ClaudeUp(identity, identity, "claude4", pid=pid)
            with (patch.object(stop_resume, "running_on_account",
                               return_value=stop_resume.LiveMoveSource(up, pid, generation)),
                  patch.object(sessions, "process_liveness", return_value=sessions.LiveSessionProcess(pid, generation)),
                  patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc) - timedelta(days=1)),
                  patch.object(stop_resume, "_detach") as detach):
                stop_resume.observe_restart_stay(identity, identity, "claude")
            detach.assert_not_called()
            self.assertEqual(shutdown_failures.active(identity), shutdown_failures.NoActiveRestartFailure())
            self.die(identity)
            _ = self.pass_at(3, exited=unit_watchdog.ExitRecovery(identity, second))

            latest = shutdown_failures.prepare(identity, unit_watchdog.RestartFailureNotice(
                account="claude4", generation="new-exit", session=identity, reference=identity))
            exited = unit_watchdog.ExitRecovery(identity, latest)
            _ = self.pass_at(3, exited=exited)
            self.assertTrue(exited.managed)
            _ = self.pass_at(3, exited=unit_watchdog.ExitRecovery(identity, first))
            queued = unit_watchdog._read_state()[identity]  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(queued.get("job"), saved["job"])
            self.assertEqual(queued.get("instant_exit_hold"), hold)
            self.assertEqual(push.call_count, 2)

            self.finish_jobs = True
            _ = self.pass_at(4)
            self.assertEqual(push.call_count, 3)
            text, key = cast(tuple[RenderedPush, str], push.call_args.args)
            self.assertEqual(text.title, "alpha did not start on claude4")
            self.assertEqual(key, f"resume-ended:{latest.get('failure_id')}")
            keys = [cast(tuple[RenderedPush, str], attempt.args)[1] for attempt in push.call_args_list]
            self.assertEqual(keys, [f"resume-ended:{first_id}", f"resume-ended:{second_id}", key])
            self.assertEqual(len(set(keys)), 3)
            assert "restart_notices" in queued
            self.assertEqual({failure_id: notice.get("delivered") for failure_id, notice in queued["restart_notices"].items()},
                             {first_id: True, second_id: True, latest.get("failure_id", ""): False})
            _ = self.pass_at(5, exited=unit_watchdog.ExitRecovery(identity, latest,
                origin=unit_watchdog.WatchdogResumeExit(identity, "claude4")))
            self.assertTrue(stop_resume.send_restart_failure(identity, latest))
            self.assertEqual(push.call_count, 3)

    def test_watchdog_ignores_a_closed_failure_id_it_has_never_stored(self) -> None:
        identity = "alpha"
        label = "claude4"
        _ = self.add_unit(identity)
        self.die(identity)
        self.refused.add(label)
        self.finish_jobs = False
        _ = self.pass_at(0)
        notice = shutdown_failures.prepare(identity, unit_watchdog.RestartFailureNotice(
            account=label, generation="closed", session=identity, reference=identity))
        assert "failure_id" in notice
        shutdown_failures.close(identity, notice["failure_id"])
        exited = unit_watchdog.ExitRecovery(identity, notice)

        with patch.object(stop_resume, "_send_move_push", return_value=True) as push:
            _ = self.pass_at(1, exited=exited)
            self.assertTrue(exited.managed)
            outage = unit_watchdog._read_state()[identity]  # pyright: ignore[reportPrivateUsage]
            self.assertFalse(outage.get("restart_notices"))
            self.finish_jobs = True
            lines = self.pass_at(2)
        self.assertTrue(any("fixture refused; retry from" in line for line in lines))
        push.assert_not_called()

    def test_failed_recovery_keeps_one_pending_notice_until_its_delivery(self) -> None:
        identity = "alpha"
        _ = self.add_unit(identity)
        self.die(identity)
        self.refused.add("claude4")
        self.finish_jobs = False
        _ = self.pass_at(0, exited=unit_watchdog.ExitRecovery(identity, None))
        _ = self.pass_at(1)
        first = shutdown_failures.prepare(identity, unit_watchdog.RestartFailureNotice(
            account="claude3", generation="first", session=identity, reference=identity, delivered=False))
        second = shutdown_failures.prepare(identity, unit_watchdog.RestartFailureNotice(
            account="claude4", generation="second", session=identity, reference=identity))
        failure_id = first.get("failure_id", "")
        self.assertEqual(second.get("failure_id"), failure_id)
        saved = unit_watchdog._read_state()[identity]  # pyright: ignore[reportPrivateUsage]
        path = self.home / ".local/state/accounts/unit_watchdog.json"
        write_text_atomic(path, json.dumps({identity: {**saved, "restart_notice": first}}))
        with patch.object(stop_resume, "_send_move_push", side_effect=[False, True]) as push:
            _ = self.pass_at(2, exited=unit_watchdog.ExitRecovery(identity, second))
            push.assert_not_called()
            self.finish_jobs = True
            _ = self.pass_at(3)
            push.assert_called_once()
            outage = unit_watchdog._read_state()[identity]  # pyright: ignore[reportPrivateUsage]
            assert "restart_notices" in outage
            self.assertFalse(outage["restart_notices"][failure_id].get("delivered"))
            for minute in (4, 5):
                _ = self.pass_at(minute)
                self.assertEqual(push.call_count, 2)
            keys = [cast(tuple[RenderedPush, str], attempt.args)[1] for attempt in push.call_args_list]
            self.assertEqual(keys, [f"resume-ended:{failure_id}"] * 2)

    def test_new_exit_sends_despite_a_delivered_legacy_notice_and_keeps_its_recovery_job(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        _ = self.pass_at(0)
        self.finish_jobs = False
        _ = self.pass_at(1)
        saved = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
        outage = saved["alpha"]
        assert "job" in outage
        legacy = unit_watchdog.RestartFailureNotice(account="claude4", generation="previous",
                                                     session="alpha", reference="alpha", delivered=True)
        path = self.home / ".local/state/accounts/unit_watchdog.json"
        write_text_atomic(path, json.dumps({"alpha": {**outage, "restart_notice": legacy}}))
        self.revive("alpha", "claude4")
        # The process stays and exits before the watchdog reads the session again.
        self.die("alpha")
        self.refused.add("claude4")
        exited = unit_watchdog.ExitRecovery("alpha", unit_watchdog.RestartFailureNotice(
            account="claude4", generation="new-exit", session="alpha", reference="alpha"))
        with patch.object(stop_resume, "_send_move_push", return_value=True) as push:
            _ = self.pass_at(2, exited=exited)
            self.assertTrue(exited.managed)
            current = unit_watchdog._read_state()["alpha"]  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(current.get("job"), outage["job"])
            self.assertEqual(current["first_seen"], outage["first_seen"])
            push.assert_not_called()
            self.finish_jobs = True
            _ = self.pass_at(3)
        push.assert_called_once()
        current = unit_watchdog._read_state()["alpha"]  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(current.get("legacy_restart_notice"), legacy)
        assert "restart_notices" in current
        notice, = current["restart_notices"].values()
        self.assertEqual(notice["generation"], "new-exit")
        self.assertTrue(notice.get("delivered"))
        _, key = cast(tuple[RenderedPush, str], push.call_args.args)
        self.assertEqual(key, f"resume-ended:{notice.get('failure_id')}")

    def test_a_saved_restart_notice_keeps_its_cause_and_its_move(self) -> None:
        read = unit_watchdog._read_restart_notice  # pyright: ignore[reportPrivateUsage]
        old = {"account": "claude3", "generation": "first", "session": "alpha", "reference": "alpha"}
        self.assertFalse({"cause", "move_batch"} & read(old).keys())
        notice = read({**old, "cause": "fixture cause", "move_batch": "a" * 32})
        self.assertEqual((notice.get("cause"), notice.get("move_batch")), ("fixture cause", "a" * 32))

    def test_detached_restart_success_clears_the_pending_push(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        notice = unit_watchdog.RestartFailureNotice(account="claude3", generation="original",
                                                    session="alpha", reference="alpha")
        exited = unit_watchdog.ExitRecovery("alpha", notice)
        with patch.object(stop_resume, "_send_move_push") as push:
            self.assertEqual(self.pass_at(0, exited=exited), [])
            self.assertTrue(exited.managed)
            # A reported exit starts its recovery at once.
            self.assertEqual(len(self.pending), 1)
            self.finish_jobs = False
            self.assertEqual(self.pass_at(1), [])
            self.assertEqual(len(self.pending), 1)
            self.finish_jobs = True
            self.assertEqual(self.pass_at(2), ["watchdog: alpha: restarted on claude4"])
        self.assertEqual(unit_watchdog._read_state(), {})  # pyright: ignore[reportPrivateUsage]
        push.assert_not_called()

    def test_detached_restart_timeout_sends_the_pending_push(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        self.finish_jobs = False
        notice = unit_watchdog.RestartFailureNotice(account="claude3", generation="original",
                                                    session="alpha", reference="alpha")
        exited = unit_watchdog.ExitRecovery("alpha", notice)
        with (patch.object(stop_resume, "_send_move_push", return_value=True) as push,
              patch.object(limit_stops, "record") as stop):
            self.assertEqual(self.pass_at(0), [])
            self.assertEqual(self.pass_at(2, exited=exited), [])
            self.assertTrue(exited.managed)
            self.assertEqual(self.pass_at(3), [])
            push.assert_not_called()
            stop.assert_not_called()
            lines = self.pass_at(8)
            self.assertTrue(any("detached restart did not finish within its time limit" in line for line in lines))
            push.assert_called_once()
        stop.assert_called_once_with(limit_stops.ConfigLimit("agent_notes", "watchdog.recovery_seconds"),
                                     settings().recovery_seconds, "unit watchdog restart of alpha")

    def test_gone_folder_ends_recovery_and_alerts_once(self) -> None:
        owner = self.add_unit("alpha")
        Path(cast(str, owner["cwd"])).rmdir()
        self.die("alpha")
        with patch.object(quota_alert, "tell_user", return_value=quota_alert.PushSent()) as phone:
            lines: list[str] = []
            for minute in (0, 2, 4):
                lines.extend(self.pass_at(minute))
            Path(cast(str, owner["cwd"])).mkdir()
            lines.extend(self.pass_at(6))
            phone.assert_not_called()
        self.assertEqual(self.pending, [])
        self.assertEqual(len(self.commands), 2)
        self.assertTrue(any("no longer exists" in line for line in lines))
        self.assertTrue(any("restarted on claude4" in line for line in lines))

    def test_folder_lost_after_dispatch_keeps_outage_context_and_retries_its_alert(self) -> None:
        owner = self.add_unit("alpha")
        self.die("alpha")
        self.finish_jobs = False
        _ = self.pass_at(0)
        _ = self.pass_at(2)
        self.assertEqual(len(self.pending), 1)
        Path(cast(str, owner["cwd"])).rmdir()
        command = self.pending[0]
        offset = command.index("--recover")

        with patch.object(staff, "snapshot", side_effect=self.current_staff):
            unit_watchdog._finish_recovery(command[offset + 1], command[offset + 2],  # pyright: ignore[reportPrivateUsage]
                Path(command[offset + 3]), command[offset + 4])
        result = Path(command[offset + 3])
        finished = result.read_text()
        self.assertIn("folder no longer exists", finished)
        result.unlink()
        # The outage owns its alert even before the job result arrives.
        with patch.object(quota_alert, "tell_user", side_effect=[
                quota_alert.PushFailed("fixture delivery failed"), quota_alert.PushSent()]) as phone:
            _ = self.pass_at(3)
            phone.assert_not_called()
            state = unit_watchdog._read_state()  # pyright: ignore[reportPrivateUsage]
            self.assertNotIn("alerted", state["alpha"])
            self.assertIn("job", state["alpha"])
            _ = result.write_text(finished)
            lines = self.pass_at(4)
            self.assertEqual(phone.call_count, 0)
            lines.extend(self.pass_at(6))
            self.assertEqual(phone.call_count, 0)
            lines.extend(self.pass_at(8))
            self.assertEqual(phone.call_count, 0)
        self.assertEqual(sum("retry from claude4" in line for line in lines), 1)
        self.assertFalse(result.exists())
        self.assertIn("job", unit_watchdog._read_state()["alpha"])  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(len(self.pending), 2)


    def test_clear_removes_only_claims_before_the_live_observation(self) -> None:
        for delivered in (False, True):
            with self.subTest(delivered=delivered):
                identity = "delivered" if delivered else "claimed"
                with patch.object(time, "time", return_value=1000.0):
                    claimed = outage_alerts.claim(identity)
                assert isinstance(claimed, outage_alerts.AlertClaim)
                if delivered:
                    outage_alerts.delivered(claimed)
                self.assertFalse(outage_alerts.clear(identity, 999.0))
                self.assertFalse(outage_alerts.clear(identity, 1000.0))
                with patch.object(time, "time", return_value=1001.0):
                    self.assertIsInstance(outage_alerts.claim(identity),
                                          outage_alerts.AlertDelivered if delivered else outage_alerts.AlertInFlight)
                self.assertTrue(outage_alerts.clear(identity, time.time() + 1))
                self.assertIsInstance(outage_alerts.claim(identity), outage_alerts.AlertClaim)


    def test_dead_alert_owner_is_replaced_and_its_old_token_cannot_finish(self) -> None:
        first = outage_alerts.claim("dead-owner")
        assert isinstance(first, outage_alerts.AlertClaim)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            second = outage_alerts.claim("dead-owner")
        self.assertIsInstance(second, outage_alerts.AlertClaim)
        assert isinstance(second, outage_alerts.AlertClaim)
        self.assertNotEqual(first.token, second.token)
        outage_alerts.delivered(first)
        outage_alerts.release(first)
        self.assertIsInstance(outage_alerts.claim("dead-owner"), outage_alerts.AlertInFlight)
        outage_alerts.delivered(second)
        self.assertIsInstance(outage_alerts.claim("dead-owner"), outage_alerts.AlertDelivered)

    def test_live_alert_owner_keeps_its_claim_inside_the_lease(self) -> None:
        first = outage_alerts.claim("live-owner")
        self.assertIsInstance(first, outage_alerts.AlertClaim)
        assert isinstance(first, outage_alerts.AlertClaim)
        with redirect_stdout(io.StringIO()) as output:
            self.assertIsInstance(outage_alerts.claim("live-owner"), outage_alerts.AlertInFlight)
        self.assertEqual(output.getvalue(), f"already claimed by {first.token}\n")

    def test_alert_claim_past_the_lease_is_replaced(self) -> None:
        with patch.object(time, "time", return_value=1000):
            first = outage_alerts.claim("expired-owner")
        with patch.object(time, "time", return_value=2801):
            second = outage_alerts.claim("expired-owner")
        self.assertIsInstance(second, outage_alerts.AlertClaim)
        assert isinstance(first, outage_alerts.AlertClaim) and isinstance(second, outage_alerts.AlertClaim)
        self.assertNotEqual(first.token, second.token)


    def test_watchdog_notice_uses_the_users_zone(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        with patch.object(unit_watchdog, "user_zone", return_value=ZoneInfo("Asia/Tokyo")):
            _ = self.pass_at(0)
            _ = self.pass_at(2)
            _ = self.pass_at(4)
        self.assertEqual(self.notices, [])

    def test_grace_keeps_the_launch_then_recovery_resumes_its_conversation(self) -> None:
        self.grace_launch_recovery(probe_unreadable=False)

    def test_unreadable_grace_probe_keeps_recovery_until_a_later_readable_probe(self) -> None:
        self.grace_launch_recovery(probe_unreadable=True)

    def test_newer_pane_launch_replaces_the_configuration_after_unreadable_grace(self) -> None:
        self.grace_launch_recovery(probe_unreadable=True, newer_launch=True)

    def grace_launch_recovery(self, *, probe_unreadable: bool, newer_launch: bool = False) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        self.finish_jobs = False
        if probe_unreadable:
            marked = self.marked()
            marked.units["fixture"]["alpha"] = unit_lookup.LabeledSession("alpha",
                unit_lookup.ClaudeUnknown("pane unavailable"), unit_lookup.Place("shared", "alpha"),
                identity=unit_lookup.LiveSession(self.units["alpha"]["session_id"]))
            with patch.object(unit_lookup, "every_labeled_session", return_value=marked):
                _ = self.pass_at(0)
                _ = self.pass_at(2)
            self.assertEqual(self.pending, [])
            _ = self.pass_at(3)
        else:
            self.assertEqual(self.pass_at(0), [])
        if newer_launch:
            entry = pane_record.read("shared")["alpha"]
            entry["model"] = "sonnet"
            pane_record.write("shared", entry)
        _ = self.pass_at(4 if probe_unreadable else 2)
        self.assertEqual(len(self.pending), 1)
        command = self.pending[0]
        offset = command.index("--recover")
        if newer_launch:
            self.assertEqual(pane_record.read("shared")["alpha"]["model"], "sonnet")
            self.assertEqual(command[offset + 4], str(next(row for row in self.fixture.membership().find(kind="unit") if row.name == "alpha").id))
        self.finish_jobs = True
        _ = self.pass_at(6)
        self.assertEqual({item["sessionId"] for item in self.fixture.live}, {"alpha"})
        self.assertEqual(len(self.commands), 1)

    def test_all_detach_calls_share_one_deadline_and_leave_the_rest_due(self) -> None:
        self.finish_jobs = False
        for index in range(20):
            _ = self.add_unit("down-" + str(index))
        self.die(*self.units)
        _ = self.pass_at(0)
        elapsed = [0.0]
        def slow(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if argv[0] != "git":
                elapsed[0] += cast(float, options["timeout"])
            return self.command(argv, **options)
        with (patch.object(time, "monotonic", side_effect=lambda: elapsed[0]),
              patch.object(subprocess, "run", side_effect=slow)):
            _ = self.pass_at(2)
            self.assertLessEqual(elapsed[0], 30)
            self.assertEqual(len(self.pending), 6)
            _ = self.pass_at(4)
            self.assertEqual(len(self.pending), 12)
        self.assertEqual(self.commands, [])


    def test_dry_run_and_mac_write_nothing_and_launch_nothing(self) -> None:
        _ = self.add_unit("alpha")
        self.die("alpha")
        _ = self.pass_at(0)
        before = self.fixture.snapshot()
        lines = self.pass_at(2, dry_run=True)
        self.assertIn("would restart alpha from claude4's pane launch", "\n".join(lines))
        self.assertEqual(self.fixture.snapshot(), before)
        with (patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(staff, "initial_snapshot", side_effect=AssertionError("off-host watchdog read staff"))):
            self.assertEqual(self.pass_at(2), [])
        self.assertEqual(self.commands, [])

    def current_staff(self) -> staff.StaffSnapshot:
        record = self.fixture.membership()
        return replace(record, rows=tuple(
            replace(row, current_session=staff.StaffId(self.units[row.name]["session_id"]))
            if row.kind == "unit" and row.name in self.units else row for row in record.rows))


if __name__ == "__main__":
    _ = unittest.main()
