from __future__ import annotations

from scripts.agents.test_support import write_machine_config
from scripts.lint.memory_test_support import copy_config_file_fixture, config_environment, write_config_fixture

from scripts.agents import remote
from scripts.herdr import herdr_types

import io
import fcntl
import json
import math
import os
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Buffer, Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import Context
from contextlib import ExitStack, closing, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, replace
from enum import Enum
from functools import cache, partial
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event, Lock, Thread, local
from typing import ClassVar, Literal, NamedTuple, Never, TextIO, cast, final, override
from unittest.mock import ANY, Mock, call, patch
from urllib.parse import parse_qs
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from scripts.accounts import accounts, moves, role_map, worker_names
from scripts.backup import state_backup, state_backup_peer, test_state_backup
from scripts.accounts.move_test_support import write_claude_move_credentials
from scripts.whoami import account, agent_accounts, note_file, quota_state, usage_store
from scripts.whoami.account_test_support import write_codex_auth
from scripts.agents import (code_mode, member_account, member_launch, producer_creation, restart, set_model,
                            restart_support, shutdown_failures, shutdown_record, stop_resume, stop_results)
from scripts.lib import (agent_program, agent_scope, atomic_file, autocompact, build_folders, conf, file_lock, limit_stops, lock_holder,
                         models_registry, operation_deadline, process_start, process_stop, session_folder, unit_runs)
from scripts.lib.agent_scope_test_support import fake_current_scope, run_scope_preamble, split_scope_preamble
from scripts.lib.conf_fixture import TEST_CONFIG_DEFAULTS, write_session_retries_fixture
from scripts.lib.groups_file_test_support import checked_groups_file, fixture_groups_file
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lib.fixture_test_support import FixtureConfiguration, set_up_fixture
from scripts.herdr import worker_panes
from scripts.agents.stop_results import ClaudeStartState, StopResult, shutdown_state_root

from scripts.agents.stop_results import SourceReleased, SourceReleaseUnknown
from scripts.agents.launch_names import LaunchNames
from scripts.production import showrunners, staff, staff_sources, stall_watch, unrouted_alert, worker_admission
from scripts.lib.resume_message import ClaudeChildResume
from scripts.production.staff_test_support import (
    LIVE_DIRECTOR_KINDS, duty_holder_fixture, fixture_list_producer,
    StaffTestCase, create_staff_launch_claude_account, fixture_member, fixture_worker, fixture_runtime_id, fixture_session,
    isolated_staff_file, write_staff_launch_accounts,
)
from scripts.message.codex_test_support import write_codex_account
from scripts.usage import agents_log
from scripts.herdr import pane_reader, foreground_test_support, herdr, pane_launch
from scripts.worktree import worktree_links
from scripts.herdr.test_herdr import codex_foreground_cases
from scripts.agents import pane_record, shutdown, unit_retirement
from scripts.message import codex_daemon, failed_lookup, review_hold, roster, send, session_records, sessions
from scripts.message import sessions as runtime_sessions
from scripts.notify import pushover
from scripts.notify.phone_footer import MESSAGE_MAX, phone_message_limit
from scripts.notify.push_texts import RenderedPush, render
from scripts.production import unit_lookup, test_worker
from scripts.direct import pass_record, progress_history, step_record
from scripts.lib.test_models_registry import claude_catalog_environment, write_registry
from scripts.agents.test_pane_record_recovery import FakeClient, fixture_launch_transcript
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

HERDR_CLIENT = herdr.Herdr
RESUME_PROFILE_WORK = restart.resume_profile_work
RUN_IN_PANE = herdr.Herdr.run_in_pane
ROLE_ACCOUNT = accounts.role_account
CHECK_MOVE_TARGET = accounts.check_move_target
READ_CODEX_CONVERSATIONS = herdr.codex_conversations
SAVE_PANE_RECORD = pane_record.save
WRITE_PANE_RECORD = pane_record.write
SEED_PANE_RECORDS = pane_record.seed
SEND_MOVE_PUSH = stop_resume._send_move_push  # pyright: ignore[reportPrivateUsage]
WRITE_CONFIG_FIXTURE = write_config_fixture
WRITE_MACHINE_CONFIG = write_machine_config

PROFILE_SWITCH_TESTS = frozenset({
    "test_a_definite_destination_failure_recovers_the_original_profile_owner_once",
    "test_profile_switch_recovers_the_tab_opened_before_its_pane_was_saved",
    "test_switch_to_claude_retries_the_title_and_closes_an_unrecorded_source",
    "test_profile_switch_without_a_native_id_ends_and_closes_the_old_tab",
    "test_a_failed_profile_switch_closes_only_the_empty_panes",
    "test_profile_switch_rolls_back_when_an_unbound_pane_is_missing",
    "test_profile_switch_settles_an_old_reservation_without_a_destination",
    "test_a_switch_to_claude_publishes_its_session_id_in_the_real_staff_record",
    "test_peer_restore_refusal_keeps_the_proved_switch_fenced_until_retry",
    "test_profile_destination_requires_director_permissions_and_the_visible_profile",
    "test_profile_switch_rollback_checks_terminal_and_foreground_before_each_signal",
    "test_profile_switch_rollback_leaves_a_replacement_in_the_saved_pane",
    "test_profile_switch_rollback_requires_the_legacy_successor_receipt",
    "test_profile_switch_checks_the_destination_before_fencing_its_successor",
    "test_profile_switch_source_stop_has_no_fallback_when_staff_lookup_misses",
    "test_retry_exports_a_proved_switch_without_a_revision",
    "test_retry_exports_a_reserved_switch_without_a_revision",
    "test_retry_preserves_the_successor_of_a_main_profile_switch",
    "test_set_model_switch_refuses_preflight_before_fencing_the_unit",
    "test_set_model_switch_restores_a_real_peer_revision_for_a_unit",
    "test_switch_source_release_keeps_its_fence_through_an_unproved_stop",
    "test_live_members_change_program_in_both_directions",
    "test_a_live_switch_continues_after_a_stop_at_each_end_step",
    "test_a_live_way_back_ends_without_a_confirmed_first_prompt",
    "test_a_test_way_back_ends_without_a_confirmed_first_prompt",
    "test_a_live_way_back_stays_open_until_the_old_session_starts",
    "test_a_new_conversation_after_a_live_switch_keeps_the_member",
    "test_a_new_conversation_before_the_end_of_a_live_switch_ends_it",
    "test_a_live_switch_keeps_the_unread_messages",
    "test_a_live_switch_restores_code_mode_in_the_second_move",
    "test_a_live_way_back_returns_in_code_mode",
    "test_a_live_codex_account_is_a_profile_pin",
    "test_an_open_move_names_a_command_that_its_parser_accepts",
    "test_a_resume_finishes_the_set_model_move_of_a_paused_live_member",
    "test_an_account_move_reads_a_producer_after_its_program_change",
    "test_a_producer_resume_uses_the_switch_after_a_changed_row",
    "test_a_live_switch_finishes_after_a_pause_or_a_new_run",
    "test_a_resume_finishes_an_open_switch_of_a_member_that_pauses",
    "test_a_refused_admission_keeps_the_old_form_of_a_live_row",
    "test_a_producer_row_that_returns_ends_its_open_switch",
    "test_a_producer_way_back_waits_for_the_proof_of_a_stop",
    "test_a_producer_way_back_never_starts_without_a_model",
    "test_a_producer_resume_continues_after_a_refused_stop",
})

PROFILE_CATCH_UP = """\
# whole: 1..100000
blocks=150
# whole: 1..1000000
message_chars=4000
# whole: 1..100000
tool_chars=200
# whole: 1..1073741824
window_bytes=8388608
# whole: 0..
near_minutes=10
"""


def save_main_switch_journal(path: Path, journal: stop_resume.ProfileSwitchJournal) -> None:
    journal.save(path)
    fields = cast(dict[str, object], json.loads(path.read_text()))
    _ = fields.pop("exported", None)
    _ = fields.pop("version", None)
    atomic_file.write_text_atomic(path, json.dumps(fields))


@final
class ProfileSwitchPeer:
    """Supply a private verified revision and its destination process."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.revisions: dict[str, state_backup_peer.VerifiedRecovery] = {}
        self.homes: dict[tuple[str, staff.StaffId, staff.NativeOwnerStart], staff.SessionHome] = {}
        self.imports: list[tuple[str, staff.StaffId]] = []
        self.refusal = ""

    def prove(self, member: staff.StaffId, destination: restart.ProvedSwitchDestination, home: staff.SessionHome) -> None:
        claim = moves.read_member_move_claims(member).admitted
        assert isinstance(claim, moves.MemberMoveClaim), claim
        self.homes[destination.pane, destination.identity, destination.proof] = home
        operation = claim.request.operation
        if operation in self.revisions:
            return
        fenced = staff.authority_snapshot().by_id(member)
        assert fenced is not None and isinstance(fenced.ownership, staff.RecordedOwnership) and fenced.ownership.fenced
        scope = {"operation": operation, "members": [member], "claim_generations": {member: claim.generation}}
        data = json.dumps({"owner": fenced.to_json(), "claim_generation": claim.generation}).encode()
        revision = state_backup_peer.VerifiedRevision(1, sha256(data).hexdigest(), destination.proof.started_at, "",
                                                      {f"members/{member}.json": data})
        self.revisions[operation] = state_backup_peer.VerifiedRecovery(revision, scope, self.root / "peer-run", ())

    def observe(self, journal: stop_resume.ProfileSwitchJournal, _row: staff.StaffRow, destination: staff.StaffId,
                proof: staff.NativeOwnerStart) -> staff.SessionHome:
        return self.homes[journal.pane, destination, proof]

    def recovery(self, operation: str, *, same_host: bool) -> state_backup_peer.VerifiedRecovery:
        assert same_host
        return self.revisions[operation]

    def import_revision(self, recovery: state_backup_peer.VerifiedRecovery,
                        members: state_backup_peer.VerifiedOperationMembers,
                        run: Path, paths: Mapping[Path, Path], *,
                        allow_in_place: bool = False) -> tuple[progress_history.RestoredAssignment, ...]:
        assert run == self.root / "restored-run" and not paths and not allow_in_place
        assert not members.rolled_back
        member, = members.rows
        operation = str(recovery.scope["operation"])
        self.imports.append((operation, member.id))
        if self.refusal:
            raise state_backup.BackupRefused(self.refusal)
        receipt = run / f"{operation}.txt"
        receipt.parent.mkdir(exist_ok=True)
        _ = receipt.write_text(recovery.revision.digest)
        return ()

    @contextmanager
    def connected(self) -> Generator[None]:
        machines = Path(os.environ["CONF_DIR"]) / "machines.conf"
        if not machines.exists():
            _ = machines.write_text(TEST_CONFIG_DEFAULTS["machines.conf"])
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(state_backup_peer, "preflight_for_switch", return_value=None),
              patch.object(state_backup_peer, "export_for_switch", return_value=None),
              patch.object(state_backup_peer, "_switch_recovery_revision", side_effect=self.recovery),
              patch.object(state_backup_peer, "_switch_recovery_run", return_value=self.root / "restored-run"),
              patch.object(state_backup_peer, "_import_verified_recovery", side_effect=self.import_revision),
              patch.object(state_backup_peer, "_observe_switch_home", side_effect=self.observe)):
            yield


@final
class ProfileSwitchRevision:
    """Run switch export and restore against private storage."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.case = case
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "config"
            config.mkdir()
            _ = (config / "machines.conf").write_text(TEST_CONFIG_DEFAULTS["machines.conf"])
            _ = (config / "state_backup.conf").write_text(
                "source.folder=~/.local/state/build-targets/aws\ninclude.patterns=cost-ledger.json\n" +
                "exclude.patterns=*.lock\nmac.folder = ~/backups/natedev/aws-state\n")
            repository = test_state_backup.ROOT
            with patch.object(test_state_backup, "ROOT", root):
                self.backup = set_up_fixture(case.addCleanup, test_state_backup.StateBackupTests())
            self.backup.env["PYTHONPATH"] = str(repository)
        self.stopped: list[str] = []
        self.preflight_attempts: list[frozenset[staff.StaffId]] = []
        self.refuse_preflight: set[staff.StaffId] = set()
        self.exported: list[str] = []
        self.export_attempts: list[tuple[str, frozenset[staff.StaffId]]] = []
        self.refuse_export: set[staff.StaffId] = set()
        self.refuse_stop: set[staff.StaffId] = set()
        self.started: list[staff.StaffId] = []
        self.resumed: list[staff.StaffId] = []
        self.foreground: dict[str, tuple[staff.StaffId, staff.NativeFamily, Path]] = {}

    def staged_revisions(self) -> list[Path]:
        return state_backup_peer.queued_revisions(Path(os.environ["XDG_STATE_HOME"]) / "state-backup" / "test-role-peer")

    @contextmanager
    def connected(self, *groups: tuple[staff.StaffRow, ...]) -> Generator[None]:
        config = Path(os.environ["CONF_DIR"])
        for name in ("state_backup.conf", "build_targets.conf", "fixture-mac.conf"):
            _ = shutil.copyfile(Path(self.backup.env["CONF_DIR"]) / name, config / name)
        for name, settings in (("machines.conf", TEST_CONFIG_DEFAULTS["machines.conf"]),
                               ("user_zone.conf", TEST_CONFIG_DEFAULTS["user_zone.conf"]),
                               ("catch_up.conf", PROFILE_CATCH_UP)):
            if not (config / name).exists():
                _ = (config / name).write_text(settings)
        environment = {key: value for key, value in self.backup.env.items() if key.startswith("FIXTURE_")}
        environment["PATH"] = os.pathsep.join((str(self.backup.root / "bin"), os.environ["PATH"]))
        members = tuple(row for group in groups for row in group)
        export_groups = [tuple(row for row in group if row.id not in self.refuse_stop) for group in groups]
        export_groups += [(row,) for row in members if row.id in self.refuse_stop]
        expected = {frozenset(row.id for row in group): {row.current_session for row in group} for group in export_groups}
        export_operations: dict[staff.StaffId, str] = {}
        by_native = {row.current_session: row.id for row in members}
        real_preflight = state_backup_peer.preflight_for_switch
        real_export = state_backup_peer.export_for_switch

        def preflight(*, members: tuple[staff.StaffId, ...]) -> None:
            selected = frozenset(members)
            self.case.assertEqual(len(selected), len(members))
            self.case.assertTrue(selected.isdisjoint(by_native[staff.StaffId(native)] for native in self.stopped))
            self.preflight_attempts.append(selected)
            if selected & self.refuse_preflight:
                raise state_backup.BackupRefused("Fixture preflight refused.")
            real_preflight(members=members)

        def stop(identity: str, family: str) -> stop_resume.Stopped | stop_resume.StopFailed:
            self.case.assertEqual(family, "claude")
            self.case.assertIn(identity, by_native)
            self.case.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), by_native[staff.StaffId(identity)]),
                                       staff.OwnerFenced)
            self.case.assertNotIn(identity, self.stopped)
            self.case.assertNotIn(by_native[staff.StaffId(identity)], export_operations)
            if by_native[staff.StaffId(identity)] in self.refuse_stop:
                return stop_resume.StopFailed(identity, "Fixture source stop is unproved.")
            self.stopped.append(identity)
            return stop_resume.Stopped(identity, 123)

        def export(*, operation: str, members: tuple[staff.StaffId, ...]) -> None:
            selected = frozenset(members)
            self.case.assertIn(selected, expected)
            self.case.assertEqual(len(selected), len(members))
            self.case.assertTrue(expected[selected].issubset(self.stopped))
            self.case.assertTrue(selected.isdisjoint(self.started))
            self.case.assertNotIn(operation, self.exported)
            self.export_attempts.append((operation, selected))
            if selected & self.refuse_export:
                raise state_backup.BackupRefused("Fixture export refused.")
            real_export(operation=operation, members=members)
            self.exported.append(operation)
            export_operations.update(dict.fromkeys(selected, operation))
            self.case.assertEqual(len(self.staged_revisions()), len(self.exported))
            self.case.assertFalse(self.backup.ssh_log.exists())

        def start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            member = launch.member.id
            self.case.assertIn(member, export_operations)
            destination = staff.native_id(fixture_runtime_id(launch.member.name + "-peer-destination"))
            self.foreground[pane] = (destination, launch.settings.kind, launch.home.path)
            self.started.append(member)
            return restart.ProvedSwitchDestination(destination, pane,
                staff.NativeOwnerStart(launch.settings.kind, remote.local_machine(), started_at))

        def account_home(pane: restart.ProfileSwitchPane, destination: staff.StaffId, family: staff.NativeFamily) -> str:
            observed, observed_family, home = self.foreground[pane.pane]
            self.case.assertEqual((destination, family), (observed, observed_family))
            return str(home)

        def reserve(launch: restart.ProfileSwitchLaunch, client: herdr.Herdr, _source: str) -> restart.ProfileSwitchPane:
            return restart.ProfileSwitchPane(client.session, f"pane-{launch.member.id}", "fixture-terminal")

        def resume(launch: restart.ProfileSwitchLaunch, published: staff.StaffRow, pane: str, _source: staff.StaffRow,
                   _family: staff.NativeFamily, operation: str, since: datetime, _client: herdr.Herdr) -> herdr.PromptSubmitted:
            self.case.assertEqual(export_operations[published.id], operation)
            self.case.assertEqual((published.current_session, published.home), (self.foreground[pane][0], launch.home))
            self.resumed.append(published.id)
            return herdr.PromptSubmitted(since)

        with (patch.dict(os.environ, environment),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(stop_resume, "stop", side_effect=stop),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(restart, "open_profile_switch_pane", side_effect=reserve),
              patch.object(herdr.Herdr(herdr.shared_session()), "command_terminal", return_value="fixture-terminal"),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch.object(restart, "resume_profile_work", side_effect=resume),
              patch.object(state_backup_peer, "preflight_for_switch", side_effect=preflight),
              patch.object(state_backup_peer, "export_for_switch", side_effect=export),
              patch.object(state_backup_peer, "_foreground_account", side_effect=account_home)):
            yield

    def assert_revision(self, operation: str, members: tuple[staff.StaffRow, ...]) -> state_backup_peer.VerifiedRevision:
        selected = {row.id for row in members}
        self.case.assertCountEqual([member for member in self.started if member in selected], selected)
        self.case.assertCountEqual([member for member in self.resumed if member in selected], selected)
        revision = state_backup_peer.read_revision(self.staged_revisions()[self.exported.index(operation)])
        scope = state_backup_peer.read_object(revision.files[state_backup_peer.RECOVERY_SCOPE], "recovery scope")
        self.case.assertEqual(scope["operation"], operation)
        self.case.assertCountEqual(cast(list[str], scope["members"]), [row.id for row in members])
        record = staff.authority_snapshot()
        for row in members:
            owner = staff.resolve_owner(record, row.id)
            assert isinstance(owner, staff.StaffOwner), owner
            destination = self.foreground[f"pane-{row.id}"][0]
            self.case.assertEqual((owner.native_session, owner.family, owner.generation), (destination, "codex", 2))
            self.case.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
        return revision


@final
class LiveSwitchWorld:
    """Run the program changes of one member against fake sessions."""

    def __init__(self, case: StopResumeTests, kind: staff.Kind, family: staff.NativeFamily, *, name: str,
                 environment: Mapping[str, str] | None = None) -> None:
        self.case = case
        parent = fixture_member("showrunner", name=name + "-lead").id if kind == "unit" else None
        machine, folder = remote.local_machine(), case.root / name
        folder.mkdir()
        if kind == "showrunner":
            _ = subprocess.run(["git", "init", "-q", str(folder)], check=True, capture_output=True)
            document = folder / "production.md"
            _ = document.write_text(f"# {name}\n")
            member = fixture_member(kind, name=name, runtime_id=str(uuid4()), doc=staff.LiveDoc(machine, document))
        else:
            member = fixture_member(kind, name=name, parent=parent, runtime_id=str(uuid4()),
                                    worktree=staff.PresentWorktree(machine, folder))
        self.member = staff.set_home(member.id, staff.SessionHome(self.account(family).home))
        self.running: dict[str, staff.NativeFamily] = {self.member.current_session: family}
        self.environments: dict[str, dict[str, str]] = {self.member.current_session: dict(environment or {})}
        self.launches: list[restart.ProfileSwitchLaunch] = []
        self.panes: dict[str, staff.StaffId] = {}
        self.prompts: list[staff.StaffId] = []
        self.stopped: list[str] = []
        self.restored: list[str] = []
        self.refuse_start: set[staff.NativeFamily] = set()
        self.unconfirmed: set[staff.NativeFamily] = set()

    def account(self, family: staff.NativeFamily) -> SwitchAccount:
        return SwitchAccount("claude3", self.case.root / ".claude3") if family == "claude" else SwitchAccount(
            "codex1", self.case.root / ".codex1")

    @property
    def row(self) -> staff.StaffRow:
        row = staff.authority_snapshot().by_id(self.member.id)
        assert row is not None
        return row

    @property
    def claim(self) -> moves.MemberMoveClaim | moves.NoAdmittedMemberMove:
        return moves.read_member_move_claims(self.member.id).admitted

    def end_session(self) -> None:
        self.running.clear()

    def _selected(self, family: staff.NativeFamily, label: str) -> accounts.AccountSelection:
        selected = self.account(family)
        self.case.assertEqual(label, selected.label)
        return (accounts.NamedAccount(label, selected.home) if family == "claude"
                else accounts.CodexWorkersAccount(label, selected.home))

    def _stop(self, native: str, kind: str, **_options: object) -> stop_resume.Stopped | stop_resume.NotRunning:
        self.stopped.append(native)
        if native not in self.running:
            return stop_resume.NotRunning(native)
        self.case.assertEqual(self.running.pop(native), kind)
        return stop_resume.Stopped(native, 123)

    def _read(self, native: str, _kind: str = "", **_options: object) -> herdr.LiveConversation | herdr.StoppedConversation:
        return (herdr.LiveConversation(self.running[native], (123,)) if native in self.running
                else herdr.StoppedConversation())

    def _process(self, _pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
        native = next(iter(self.running))
        return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(native), "generation", self.environments[native])

    def _start(self, launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
               started_at: datetime) -> restart.ProvedSwitchDestination:
        family = launch.settings.kind
        if pane in self.panes and self.panes[pane] in self.running:
            # The command finds the session that it started before the interruption.
            return restart.ProvedSwitchDestination(self.panes[pane], pane,
                                                   staff.NativeOwnerStart(family, remote.local_machine(), started_at))
        self.case.assertEqual(self.running, {}, "Two sessions of one member ran.")
        if family in self.refuse_start:
            raise restart.ProfileDestinationNotStarted("Fixture session remained at its shell.")
        arguments = launch.arguments
        if self.row.current_session in arguments:
            identity = self.row.current_session
        elif family == "claude" and "--session-id" in arguments:
            identity = staff.native_id(arguments[arguments.index("--session-id") + 1])
        else:
            source = next((word for word in arguments if word in self.environments), "")
            identity = staff.native_id(source or str(uuid4()))
        self.launches.append(launch)
        self.panes[pane] = identity
        self.running[identity] = family
        self.environments[identity] = dict(launch.environment)
        return restart.ProvedSwitchDestination(identity, pane, staff.NativeOwnerStart(family, remote.local_machine(), started_at))

    def _resume(self, launch: restart.ProfileSwitchLaunch, published: staff.StaffRow, _pane: str, _source: staff.StaffRow,
                _family: staff.NativeFamily, _operation: str, since: datetime, _client: herdr.Herdr
                ) -> herdr.PromptSubmitted | herdr.PromptNotSubmitted:
        self.prompts.append(published.current_session)
        if launch.settings.kind in self.unconfirmed:
            return herdr.PromptNotSubmitted("Fixture session shows no user turn.")
        return herdr.PromptSubmitted(since)

    @contextmanager
    def connected(self) -> Generator[None]:
        from scripts.message import switch_queue

        backup = AssertionError("A live member used the test backup.")
        with (patch.object(switch_queue, "read_source_queue", return_value=()),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "check_profile_switch_account", side_effect=self._selected),
              patch.object(stop_resume, "stop", side_effect=self._stop),
              patch.object(herdr, "read_conversation", side_effect=self._read),
              patch.object(pane_reader, "native_process", side_effect=self._process),
              patch.object(restart, "profile_switch_pane", side_effect=(f"w1:p{pane}" for pane in range(20, 90))),
              patch.object(herdr.Herdr(herdr.shared_session()), "command_terminal", return_value="fixture-terminal"),
              patch.object(restart, "start_profile_destination", side_effect=self._start),
              patch.object(restart, "resume_profile_work", side_effect=self._resume),
              ExitStack() as scope):
            if self.member.kind in staff.LIVE_SWITCH_KINDS:
                for name in ("preflight_for_switch", "export_for_switch"):
                    _ = scope.enter_context(patch.object(state_backup_peer, name, side_effect=backup))
                _ = scope.enter_context(patch.object(moves, "test_member_account", side_effect=backup))
            else:
                for name in ("preflight_for_switch", "export_for_switch", "restore_for_switch"):
                    _ = scope.enter_context(patch.object(state_backup_peer, name))
            yield

    def switch(self, family: staff.NativeFamily, operation: str, *, pin_account: bool = False) -> stop_resume.ProfileSwitchResult:
        settings = {"claude": models_registry.LaunchSettings("claude", "opus", "high", ""),
                    "codex": models_registry.LaunchSettings("codex", "gpt-test", "high", "")}
        before = "codex" if family == "claude" else "claude"
        return stop_resume.switch_profile(self.row, staff.authority_snapshot(), settings[family], self.account(family).label,
            sha256(operation.encode()).hexdigest()[:32], "fixture revision", settings[before],
            publish_profile=lambda: None, verify_profile=lambda: None,
            restore_profile=lambda: self.restored.append(operation), pin_account=pin_account)

    def assert_settled(self, session: str, family: staff.NativeFamily) -> None:
        row = self.row
        self.case.assertEqual((row.current_session, row.home), (session, staff.SessionHome(self.account(family).home)))
        self.case.assertEqual(self.running, {session: family})
        self.case.assertIs(self.claim, moves.NoAdmittedMemberMove.NONE)
        if row.kind in staff.LIVE_SWITCH_KINDS:
            self.case.assertIsInstance(row.ownership, staff.LegacyOwnership)
            self.case.assertEqual(row.owner_receipts, ())


class SwitchAccount(NamedTuple):
    label: str
    home: Path


class ProducerAdmissionWorld:
    """A private producer pane with native process evidence."""

    def __init__(self, case: StopResumeTests, kind: Literal["claude", "codex"]) -> None:
        self.case: StopResumeTests = case
        self.kind: Literal["claude", "codex"] = kind
        self.identity: str = fixture_runtime_id("first-producer-" + kind)
        self.folder: Path = case.root / "producer-documents/dwight"
        self.home: Path = case.root / (".claude3" if kind == "claude" else ".codex1")
        self.arguments: list[list[str]] = []
        self.started_panes: list[str] = []
        self.openings: list[herdr.OpeningPrompt | herdr.NoOpeningPrompt] = []
        self.environment: dict[str, str] = {}
        self.active: bool = False
        self.pane: str = "w1:p3"
        self.folder.mkdir(parents=True)
        _ = (self.folder / "README.md").write_text("# dwight — strategist\n")

    def open_tab(self, name: str, space: str, title: str, cwd: str, environment: dict[str, str]) -> str:
        self.pane = f"w1:p{3 + len(self.case.client.opened)}"
        self.case.client.opened.append((name, space, title, cwd, environment))
        self.environment = {**environment, "HERDR_SESSION": "agents", "HERDR_PANE_ID": self.pane}
        self.case.client.rows.append({"pane_id": self.pane, "terminal_id": "dwight-terminal-" + self.pane, "tab_id": "dwight-tab-" + self.pane,
                                      "label": title, "workspace_id": "w1"})
        return self.pane

    def start_agent(self, name: str, pane: str, kind: str, agent_arguments: list[str],
                    opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *,
                    publication: herdr.LaunchPublicationTiming = herdr.LaunchPublicationTiming.ON_START,
                    claude_pane: herdr.ClaudePaneLaunch | herdr.ClaudePaneData = herdr.ClaudePaneData.LOOK_UP_MEMBER,
                    restart_pane: herdr.ScopedRestartPane | herdr.RegularPaneStart = herdr.RegularPaneStart.CURRENT,
                    ) -> herdr.PromptSubmissionNotRequired:
        del name, timeout_ms, publication, claude_pane, restart_pane
        self.openings.append(opening)
        if kind != self.kind or pane != self.pane:
            raise AssertionError("unexpected producer launch")
        if staff.initial_snapshot().rows:
            raise AssertionError("producer entered staff before its first launch")
        self.record_start(pane, agent_arguments)
        return herdr.PromptSubmissionNotRequired()

    def record_start(self, pane: str, agent_arguments: list[str]) -> None:
        self.arguments.append(list(agent_arguments))
        self.started_panes.append(pane)
        self.active = True
        self.case.launched.add(self.identity)
        self.case.client.native_ids[pane] = self.identity

    def process_info(self) -> dict[str, object]:
        return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 456,
            "foreground_processes": [{"pid": 456, "name": self.kind, "cwd": str(self.folder),
                                       "argv": [self.kind, *(self.arguments[-1] if self.arguments else [])]}]}}


def set_producer_profile(profile: str) -> None:
    """Write the one producer profile of the test configuration."""
    _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {'roles': {'producer': profile}}, update=True)


def resume_dwight() -> stop_resume.ResumeResult:
    """Resume dwight by name. Before staff admission, run the first start of `agents add-producer`."""
    if any(row.name == "dwight" for row in staff.initial_snapshot().rows):
        return stop_resume.resume("dwight")
    first_start = cast(Callable[..., stop_resume.ResumeResult], getattr(stop_resume, "_locked_first_producer_resume"))
    return first_start(stop_resume.ProducerFirstStart("dwight", stop_resume.producer_folder("dwight")), to="")


@contextmanager
def producer_first_fixture(kind: Literal["claude", "codex"], *,
                           configuration: FixtureConfiguration | None = None) -> Generator[ProducerAdmissionWorld]:
    """Exercise first admission through fixture staff and a fake herdr."""
    case = StopResumeTests("runTest", configuration=configuration)
    try:
        case.setUp()
        world = ProducerAdmissionWorld(case, kind)
        if kind == "codex":
            write_codex_account(world.home, case.root / "notes", "codex1")
        staff_configuration = case.root / "configuration/staff.conf"
        _ = write_config_fixture(staff_configuration, f"producer_folder_root={world.folder.parent}\n")
        registry = case.root / "configuration/models.conf"
        _ = write_registry(registry, {
            'roles': {'producer': kind + (':opus:high' if kind == 'claude' else ':gpt-test:high')},
        }, update=True)
        result = case.client.result
        command = case.client.run
        program = pane_reader.run_program

        def pane_result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments == ("pane", "process-info", "--pane", world.pane) and world.active:
                return process_fixture()
            return result(*arguments, deadline=deadline)

        def process_fixture() -> dict[str, object]:
            reply = world.process_info()
            foreground_test_support.write_reply_argv(Path(os.environ["HERDR_PROC"]), reply)
            return reply

        def run(argv: list[str], timeout: float = pane_reader.PROGRAM_TIMEOUT_SECONDS, *,
                environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            if argv == case.client.argv("pane", "process-info", "--pane", world.pane) and world.active:
                return subprocess.CompletedProcess(argv, 0, json.dumps({"result": process_fixture()}), "")
            return program(argv, timeout, environment=environment)

        def pane_command(*arguments: str) -> str:
            if arguments == ("pane", "read", world.pane, "--source", "visible", "--format", "ansi"):
                return "────────\n❯ \n────────"
            return command(*arguments)

        def native(pid: int, family: str, reported: str | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> pane_reader.NativeAgentProcess:
            del reported
            if pid != 456 or family != world.kind or not world.active:
                raise ValueError("unexpected native producer process")
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(world.identity), "generation-1", world.environment)

        def open_tab(space: str, title: str, cwd: str, environment: dict[str, str]) -> str:
            return world.open_tab(case.client.session, space, title, cwd, environment)

        def run_in_pane(pane: str, command: list[str], *, terminal: str = "") -> None:
            del pane, terminal
            if len(shlex.join(command).encode()) > 4096:
                raise herdr_types.HerdrFailure("fixture shell command exceeds the terminal input limit")
            _, export, assignments = command[-1].rpartition("; export ")
            if export:
                for assignment in shlex.split(assignments):
                    key, _, value = assignment.partition("=")
                    world.environment[key] = value

        def activity(pane: str) -> herdr.PaneRunning | herdr.PaneAtShell:
            return (herdr.PaneRunning((world.kind,)) if pane == "w1:p2" or (pane == world.pane and world.active)
                    else herdr.PaneAtShell())

        def role_account(role: str) -> accounts.AccountSelection:
            return (accounts.NamedAccount("claude3", world.home) if role == "producer" else
                    accounts.CodexWorkersAccount(world.home.name.removeprefix("."), world.home))

        def conversation(identity: str, family: str = "", *, codex: herdr.CodexConversations | None = None
                         ) -> herdr.LiveConversation | herdr.StoppedConversation:
            del family, codex
            return (herdr.LiveConversation(world.kind, (456,)) if world.active and identity == world.identity
                    else herdr.StoppedConversation())

        def claude_home(pid: int) -> account.ConfiguredClaudeFolder:
            del pid
            return account.ConfiguredClaudeFolder(Path(world.environment["CLAUDE_CONFIG_DIR"]))

        def codex_home(pid: int) -> account.ProcessCodexHome:
            del pid
            return account.ProcessCodexHome(world.home)

        def claude_liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
            if identity == world.identity and world.kind == "codex":
                return sessions.SessionNotLive()
            return case.observe(identity)

        with ExitStack() as scope:
            for boundary in (patch.object(case.client, "open_tab", side_effect=open_tab),
                    patch.dict(os.environ, {"MODELS_CONFIG_TIER_ONLY": "1"}),
                    patch.object(case.client, "run_in_pane", side_effect=run_in_pane),
                    patch.object(case.client, "start_agent", side_effect=world.start_agent),
                    patch.object(case.client, "pane_activity", side_effect=activity),
                    patch.object(case.client, "result", side_effect=pane_result),
                    patch.object(case.client, "run", side_effect=pane_command),
                    patch.object(pane_reader, "run_program", side_effect=run),
                    patch.object(pane_reader, "native_process", side_effect=native),
                    patch.object(accounts, "role_account", side_effect=role_account),
                    patch.object(herdr, "read_conversation", side_effect=conversation),
                    patch.object(sessions, "session_liveness", side_effect=claude_liveness),
                    patch.object(account, "process_config_dir", side_effect=claude_home),
                    patch.object(account, "process_codex_home", side_effect=codex_home)):
                _ = cast(object, scope.enter_context(boundary))
            yield world
    finally:
        case.doCleanups()


_REAL_CONFIRM_MOVE_START = stop_resume._confirm_move_start  # pyright: ignore[reportPrivateUsage]
_REAL_CHECK_STAY = stop_resume._check_stay  # pyright: ignore[reportPrivateUsage]
_REAL_TELL = showrunners.tell


def confirmed_fixture_move(result: stop_resume.ClaudeUp, _requester: str, _why: str) -> stop_resume.ClaudeUp:
    return result


class ResumeClock(local):
    elapsed: float = 0.0


def write_profile_switch_configuration(configuration: Path) -> None:
    configuration.mkdir()
    for name, settings in TEST_CONFIG_DEFAULTS.items():
        _ = (configuration / name).write_text(settings)
    copies = TEST_CONFIG_DEFAULTS["copies.conf"].replace("git_timeout_seconds=30", "# range: 5e-324..\ngit_timeout_seconds=30")
    _ = (configuration / "copies.conf").write_text(copies)
    _ = (configuration / "codex_daemon.conf").write_text("""\
# range: 0.001..
timeout_seconds=5.0
# range: 0.001..
queue_timeout_seconds=30
agents_slice=app-agents.slice
""")
    _ = (configuration / "script_prompts.conf").write_text("# whole: 1..\nmax_records=4096\n")
    with (configuration / "accounts.conf").open("a") as settings:
        _ = settings.write("# range: 0..300\nmove.stuck_seconds=75\n# whole: 1..10080\nmove.alert_repeat_minutes=1440\n")
        _ = settings.write("# range: 1..\nmove.admitted_claim_lease_seconds=30\n")
    _ = (configuration / "shutdown.conf").write_text("""\
# whole: 1..300
stop_grace_seconds=2
# whole: 1..300
kill_grace_seconds=5
# range: 0..300
start_seconds=20
# range: 0..300
opening_prompt_seconds=30
# range: 0..300
stay_seconds=10
# range: 0..300
holder_exit_seconds=5
# range: 0..300
own_pane_shell_seconds=30
# range: 0..300
upkeep_row_wait_seconds=5
# range: 0..300
restart_record_lock_seconds=5
# range: 0..10
reboot_spinner_seconds=0.1
reboot_log_folder=reboot
# range: 0..3600
resume_check_seconds=30
# range: 0..300
resume_check_interval_seconds=5
# whole: 1..64
worker.stop_attempts=2
# whole: 1..64
worker.stop_parallel=4
""")
    _ = write_registry(configuration / "models.conf", {
        'codex.agents': {'gpt-test': 'low,medium,high,xhigh,max,ultra'},
        'roles': {'producer': 'claude:opus:max'},
    },
                       base_text=TEST_CONFIG_DEFAULTS["models.conf"])


@cache
def profile_switch_configuration() -> FixtureConfiguration:
    """Prepare the switch fixture once for the private test folders."""
    with tempfile.TemporaryDirectory() as folder:
        configuration = Path(folder) / "configuration"
        write_profile_switch_configuration(configuration)
        return FixtureConfiguration.capture(configuration)


STOP_GRACE_SECONDS = 2
KILL_GRACE_SECONDS = 5
STOP_BUDGET_SECONDS = STOP_GRACE_SECONDS + KILL_GRACE_SECONDS


def write_stop_resume_configuration(configuration: Path) -> None:
    for source in (Path(__file__).resolve().parents[2] / "config").glob("*.conf"):
        _ = write_config_fixture(configuration / source.name)
    # Limit the idle time of the worker that delivers queued messages.
    _ = write_config_fixture(configuration / "send.conf", "release_worker_max_seconds=1\n")
    write_machine_config(configuration)
    _ = write_config_fixture(configuration / "staff.conf", "producer_workspace=producers\n")
    _ = write_config_fixture(configuration / "shutdown.conf", f"""start_seconds=20
stop_grace_seconds={STOP_GRACE_SECONDS}
kill_grace_seconds={KILL_GRACE_SECONDS}
""")
    _ = write_registry(configuration / "models.conf", {'roles': {'producer': 'claude:opus:max'}})


@cache
def stop_resume_configuration() -> FixtureConfiguration:
    """Prepare the common configuration once for the private test folders."""
    with tempfile.TemporaryDirectory() as folder:
        configuration = Path(folder)
        write_stop_resume_configuration(configuration)
        return FixtureConfiguration.capture(configuration)


class WorkerResumeTests(unittest.TestCase):
    def test_resume_without_a_worker_record_returns_the_restored_pane(self) -> None:
        from scripts.herdr.test_worker_panes import live_detached_run

        case = test_worker.WorkerCommandTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        _ = write_registry(case.fixture.root / "conf/models.conf", {
            'roles': {'worker.implement': 'claude:opus:high, codex:gpt-test:high', 'worker.test': 'claude:opus:high, codex:gpt-test:high', 'worker.fix': 'claude:opus:high, codex:gpt-test:high', 'worker.review': 'claude:opus:xhigh, codex:gpt-test:high'},
        })
        _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config/shutdown.conf",
                                     case.fixture.root / "conf/shutdown.conf")
        opened = case.opened()
        _ = progress_history.begin_dispatch(case.run_dir, slot=opened.row.name, phase="8", role="impl",
            worker_name=opened.row.name, worker_id=opened.row.id, launcher_command=["assign.sh"],
            prompt=case.prompt, kind="impl", lens="")
        world = case.fixture.world
        world.locations["w1:p0"]["agent_session"] = {"value": case.fixture.parent.current_session}
        _ = world.stop(opened.row, world)
        pane_record.save(world.session, {})

        def running(identity: str, pane: str, *, kind: str = "claude"
                    ) -> stop_resume.ClaudeUp | sessions.SessionNotLive:
            self.assertEqual((identity, kind), (opened.row.current_session, "claude"))
            return (stop_resume.ClaudeUp(identity, pane, "claude") if pane in world.foreground else
                    sessions.SessionNotLive())

        with (patch.object(stop_resume, "running_on_account", side_effect=running) as proof,
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              live_detached_run(case.run_dir, opened.row),
              redirect_stdout(io.StringIO())):
            result = stop_resume.resume(str(opened.row.id))
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual(result.session_id, opened.row.current_session)
        self.assertEqual(result.pane_id, opened.pane)
        self.assertEqual(world.locations[result.pane_id]["terminal_id"], opened.terminal)
        self.assertEqual(world.closed, [])
        self.assertEqual(result.start_state, ClaudeStartState.STARTED)
        self.assertEqual(proof.call_args.args, (opened.row.current_session, result.pane_id))
        prompt = next(command[-1] for command in reversed(world.commands) if command[:2] == ("agent", "prompt"))
        self.assertIn(f"Detached run {opened.row.name} remains live.", prompt)
        self.assertIn(f"{case.run_dir}/detached_runs/{opened.row.name}.json", prompt)
        self.assertNotIn("ended with no result", prompt)


NO_PROMPT_SUBMISSION = herdr.PromptSubmissionNotRequired()


def saved_move_progress() -> moves.MoveProgress:
    path, = (moves.store_file().parent / "move-progress").glob("*.json")
    return moves.read_tracked_move(path.stem).progress


CLAUDE_LOGINS = {label: f"{label}@example.invalid" for label in ("claude2", "claude3", "claude4")}


@cache
def launch_account_files() -> tuple[tuple[Path, bytes], ...]:
    """Keep the account notes and identities that contain no fixture paths."""
    unittest.addModuleCleanup(launch_account_files.cache_clear)
    with tempfile.TemporaryDirectory() as folder:
        home = Path(folder)
        notes = home / "notes"
        with (patch.dict(os.environ, {"HOME": folder, "AGENT_NOTES_DIR": str(notes)}),
              patch.object(accounts, "accounts_home", return_value=home)):
            for label, login in CLAUDE_LOGINS.items():
                create_staff_launch_claude_account(label, login)
            write_codex_account(home / ".codex1", notes, "codex1")
        return tuple((path.relative_to(home), path.read_bytes())
                     for path in (home / ".claude.json", home / ".codex1/auth.json", *notes.iterdir()))


def install_launch_accounts(root: Path) -> None:
    for relative, content in launch_account_files():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_bytes(content)
    for label, login in CLAUDE_LOGINS.items():
        home = root / f".{label}"
        home.mkdir(mode=0o700)
        atomic_file.write_text_atomic(home / ".claude.json", json.dumps({
            "oauthAccount": {"emailAddress": login},
            "projects": {str(root): {"hasTrustDialogAccepted": True}},
        }), new_file_mode=0o600)


@final
class StopResumeTests(unittest.TestCase):
    def test_producer_opening_matches_the_confirmation_for_each_family(self) -> None:
        from scripts.lib.script_envelope import script_prompt

        request = stop_resume.ProducerFirstStart("dwight", self.root)
        since = datetime.now(timezone.utc)
        opening = stop_resume.PendingProducerOpening(self.root / "pending", self.root, since, {})
        identity = fixture_runtime_id("dwight")
        for family in ("claude", "codex"):
            command = "$producer-produce" if family == "codex" else "/producer:produce"
            expected = f"Read ~/rust/hanadocs/dwight/README.md, then run {command}."
            pending = stop_resume.PendingProducerAdmission("w1:p1", "terminal", family, self.root)
            with (self.subTest(family=family), patch.object(producer_creation, "write_record"),
                  patch.object(stop_resume, "_write_producer_reservation"),
                  patch.object(herdr.TranscriptCursor, "submitted_prompt",
                               return_value=herdr.PromptNotSubmitted("new pane")) as check,
                  patch.object(self.client, "submit_opening_prompt", return_value=herdr.PromptSubmitted(since)) as send):
                stop_resume._confirm_producer_opening(  # pyright: ignore[reportPrivateUsage]
                    request, opening, pending, identity, self.client, resend=False)
                check.assert_called_once_with(script_prompt(expected))
                self.assertEqual(cast(herdr.OpeningPrompt, send.call_args.args[1]).text, expected)

    def test_named_producer_stop_holds_until_a_confirmed_resume(self) -> None:
        row = fixture_member("producer", name="alpha", worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        identity = str(row.current_session)
        held = stop_resume.StoppedOnPurpose(row.name)
        with (patch.dict(os.environ, {"USER_ZONE": "UTC"}),
              patch.object(stop_resume, "_stop", return_value=stop_resume.StopFailed(identity, "fixture refused")) as stop,
              patch.object(stop_resume, "_resume_once", return_value=stop_resume.ResumeFailed(identity, "fixture refused")) as start):
            self.assertEqual(shutdown.main(["stop", row.name]), 1)
            self.assertEqual(shutdown_record.read(), [])
            self.assertIsInstance(staff.snapshot().rows_by_id[row.id].exited, staff.Active)
            stop.return_value = stop_resume.NotRunning(identity)
            self.assertEqual(shutdown.main(["stop", row.name]), 0)
            self.assertEqual(shutdown_record.read(), [row.id])
            self.assertEqual(stop_resume.resume_for_upkeep(row.id), held)
            start.assert_not_called()

            self.assertEqual(shutdown.main(["resume", row.name]), 1)
            self.assertEqual(stop_resume.resume_for_upkeep(row.id), held)
            start.return_value = stop_resume.ClaudeUp(identity, "fixture-pane", "claude3")
            self.assertEqual(shutdown.main(["resume", row.name]), 0)
            self.assertIsInstance(staff.snapshot().rows_by_id[row.id].exited, staff.Active)
            self.assertEqual(shutdown_record.read(), [])
            self.assertIsInstance(stop_resume.resume_for_upkeep(row.id), stop_resume.ClaudeUp)

            self.assertEqual(shutdown.main(["exit", row.name, "--why", "keep stopped"]), 0)
            self.assertEqual(shutdown_record.read(), [row.id])
            exited = staff.snapshot().rows_by_id[row.id].exited
            self.assertIsInstance(exited, staff.Exited)
            assert isinstance(exited, staff.Exited)
            self.assertEqual(exited.why, "keep stopped")
            self.assertEqual(stop_resume.resume_for_upkeep(row.id), held)

    def test_upkeep_waits_with_one_message_while_the_producer_account_has_no_quota(self) -> None:
        row = fixture_member("producer", name="alpha", worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        identity = str(row.current_session)
        up = stop_resume.ClaudeUp(identity, "fixture-pane", "claude3")
        empty = accounts.ExhaustedAccount("claude3", datetime.now(timezone.utc) + timedelta(days=2))
        with (patch.object(accounts, "exhausted_start_account", return_value=empty) as start_account,
              patch.object(accounts, "exhausted_account", return_value=empty),
              patch.object(stop_resume, "_producer_current_kind", return_value="claude"),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()) as conversation,
              patch.object(stop_resume, "_send_move_push", return_value=True) as push,
              patch.object(stop_resume, "_resume_once", return_value=up) as start):
            for _ in range(3):
                self.assertEqual(stop_resume.resume_for_upkeep(row.id), stop_resume.WaitingForQuota("alpha", empty.reason))
            start.assert_not_called()
            push.assert_called_once()
            text = cast(RenderedPush, push.call_args.args[0]).body
            self.assertIn("claude3, has 0% of its usage left until " + empty.until, text)

            # A live session does not wait, and an account with quota starts the producer.
            conversation.return_value = herdr.LiveConversation("claude", (456,))
            self.assertEqual(stop_resume.resume_for_upkeep(row.id), up)
            conversation.return_value = herdr.StoppedConversation()
            start_account.return_value = accounts.AccountHasQuota()
            self.assertEqual(stop_resume.resume_for_upkeep(row.id), up)
            self.assertEqual(start.call_count, 2)
            push.assert_called_once()

            # A resume command has no quota check.
            start_account.return_value = empty
            self.assertEqual(shutdown.main(["resume", row.name]), 0)
            self.assertEqual(start.call_count, 3)

    def test_stop_selects_a_worker_by_its_unit_path(self) -> None:
        hana = fixture_member("showrunner", name="hana")
        assembly = fixture_member("unit", name="assembly", parent=hana.id)
        worker = fixture_member("worker", name="fix2", parent=assembly.id)
        _ = fixture_member("worker", name="fix2", parent=fixture_member("unit", name="cables", parent=hana.id).id)
        with (patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(worker.current_session)) as stop,
              patch.object(stop_resume, "stop_unit_workers", return_value=[]) as stop_workers):
            for path in ("assembly/fix2", "hana/assembly/fix2"):
                with self.subTest(path=path), redirect_stdout(io.StringIO()):
                    self.assertEqual(shutdown.main(["stop", path]), 0)
                    self.assertEqual(stop.call_args.args, (str(worker.id),))
            stop_workers.assert_not_called()
            with self.subTest(path="hana/assembly"), redirect_stdout(io.StringIO()):
                self.assertEqual(shutdown.main(["stop", "hana/assembly"]), 0)
                self.assertEqual(stop_workers.call_args.args[0], assembly.id)
                self.assertEqual(stop.call_args.args, (str(assembly.id),))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(shutdown.main(["stop", "--dry-run", "assembly/fix2"]), 0)
            self.assertEqual(output.getvalue(), "fix2: would stop\n")
            stop.reset_mock()
            other = fixture_member("unit", name="assembly", parent=fixture_member("showrunner", name="cad").id)
            _ = fixture_member("worker", name="fix2", parent=other.id)
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(shutdown.main(["stop", "assembly/fix2"]), 2)
            self.assertEqual(errors.getvalue(), "shutdown: StaffRefused: assembly/fix2: several staff rows match: "
                             + "cad/assembly/fix2, hana/assembly/fix2; use the full path or the staff id\n")
            stop.assert_not_called()

    def test_stop_gives_a_path_with_no_staff_row_to_the_session_stop(self) -> None:
        """A native session name can contain a slash, such as review/x."""
        with (patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning("review/x")) as stop,
              redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["stop", "review/x"]), 0)
        self.assertEqual(stop.call_args.args, ("review/x",))

    def test_remote_producer_exit_stops_on_mac_and_saves_the_hold(self) -> None:
        from scripts.production.staff_test_support import private_publication_peer

        _ = self.enterContext(private_publication_peer(self.root))
        row = fixture_member("producer", name="alpha", worktree=staff.PresentWorktree("mac", self.root))
        mac_state = self.root / "mac-shutdown"

        def remote_stop(arguments: list[str], stdin: str, limit: remote.RemoteCallLimit) -> tuple[int, str]:
            self.assertEqual(arguments, ["_unit-local"])
            self.assertEqual(limit["kind"], "while link alive")
            reply = io.StringIO()
            with (patch.object(shutdown, "local_machine", return_value="mac"),
                  patch.object(unit_retirement, "local_machine", return_value="mac"),
                  patch.object(shutdown, "other_machine", return_value="natedev"),
                  patch.object(unit_retirement, "other_machine", return_value="natedev"),
                  patch.object(remote, "local_machine", return_value="mac"),
                  patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(mac_state)}),
                  patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(reply)):
                code = shutdown.unit_local_command()
            return code, reply.getvalue()

        def stop_on_mac(reference: str, _kind: str = "") -> stop_resume.Stopped:
            self.assertEqual(reference, row.id)
            self.assertEqual(remote.local_machine(), "mac")
            current = staff.snapshot().rows_by_id[row.id]
            self.assertIsInstance(current.paused, staff.Paused)
            self.assertIsInstance(current.exited, staff.Active)
            return stop_resume.Stopped(str(row.current_session), 123)

        with (patch.dict(os.environ, {"USER_ZONE": "UTC"}),
              patch.object(shutdown, "local_machine", return_value="natedev"),
              patch.object(unit_retirement, "local_machine", return_value="natedev"),
              patch.object(shutdown, "other_machine", return_value="mac"),
              patch.object(unit_retirement, "other_machine", return_value="mac"),
              patch.object(shutdown, "run_remote", side_effect=remote_stop) as run,
              patch.object(stop_resume, "_stop", side_effect=stop_on_mac) as stop,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["exit", row.name, "--why", "maintenance"]), 0)
        run.assert_called_once()
        stop.assert_called_once()
        self.assertIn("alpha: exited", output.getvalue())
        current = staff.snapshot().rows_by_id[row.id]
        self.assertIsInstance(current.exited, staff.Exited)
        assert isinstance(current.exited, staff.Exited)
        self.assertEqual(current.exited.why, "maintenance")
        self.assertEqual(shutdown_record.read(), [])
        with patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(mac_state)}):
            self.assertEqual(shutdown_record.read(), [row.id])

    def test_producer_resume_keeps_a_running_session_of_the_same_program(self) -> None:
        with producer_first_fixture("claude") as world:
            first = resume_dwight()
            assert isinstance(first, stop_resume.ClaudeUp), first
            rows = staff.initial_snapshot().rows
            repeated = resume_dwight()
            assert isinstance(repeated, stop_resume.ClaudeUp), repeated
            self.assertEqual(repeated.start_state, ClaudeStartState.ALREADY_RUNNING)
            self.assertEqual((repeated.session_id, repeated.pane_id), (first.session_id, first.pane_id))
            self.assertEqual(staff.initial_snapshot().rows, rows)
            self.assertEqual((world.started_panes, world.case.client.closed), ([first.pane_id], []))
            world.case.kill.assert_not_called()

    def test_producer_adoption_requires_the_proved_pane_owner(self) -> None:
        with producer_first_fixture("codex") as world, codex_foreground_cases(world.folder) as cases:
            client = world.case.client
            world.active = True
            world.environment = {"HERDR_SESSION": client.session, "HERDR_PANE_ID": world.pane,
                                 "CODEX_HOME": str(world.home)}
            client.rows.append({"pane_id": world.pane, "terminal_id": "native-terminal",
                                "workspace_id": "w1", "label": "producer", "session_id": world.identity})
            for case in cases:
                with (self.subTest(case=case.name),
                      patch.object(world, "process_info", return_value={"process_info": case.info})):
                    if case.owner_proved:
                        entry = stop_resume.producer_adoption_launch(world.identity, world.pane, client)
                        self.assertEqual((entry.get("kind"), entry["session_id"], entry.get("pid")),
                                         ("codex", world.identity, 456))
                    else:
                        with self.assertRaisesRegex(ValueError, "no unique native foreground process"):
                            _ = stop_resume.producer_adoption_launch(world.identity, world.pane, client)

    def test_producer_admission_refuses_a_held_checkout_before_launch(self) -> None:
        with producer_first_fixture("claude") as world:
            before = staff.initial_snapshot().rows
            with patch.object(build_folders, "hold_checkout_publication",
                              side_effect=BlockingIOError("publication name is held")) as hold:
                result = resume_dwight()
            self.assertIsInstance(result, stop_resume.ResumeFailed)
            assert isinstance(result, stop_resume.ResumeFailed)
            self.assertIn("publication name is held", result.reason)
            hold.assert_called_once_with(world.folder)
            self.assertEqual(world.case.client.opened, [])
            self.assertEqual(staff.initial_snapshot().rows, before)

    def test_producer_admission_refuses_an_incomplete_registry_before_reserving_a_pane(self) -> None:
        for missing in ("session registry", "creation record"):
            with self.subTest(missing=missing), producer_first_fixture("claude") as world:
                if missing == "session registry":
                    path = runtime_sessions.sessions_dir() / "unfinished.json"
                    _ = path.write_text("{")
                    reason = f"session registry unreadable: {path}"
                else:
                    machine = remote.this_machine()
                    registry = world.case.root / "configuration/models.conf"
                    _ = write_registry(registry, {"producer_creations": {"dwight": f"{machine}:{'1' * 32}"}}, update=True)
                    reason = f"the creation record is on {machine}"
                result = stop_resume.resume("dwight") if missing == "creation record" else resume_dwight()
                self.assertIsInstance(result, stop_resume.ResumeFailed)
                assert isinstance(result, stop_resume.ResumeFailed)
                self.assertIn(reason, result.reason)
                self.assertEqual(world.case.client.opened, [])
                self.assertEqual(world.arguments, [])

    def test_native_restart_and_producer_admission_refuse_the_same_weekly_zero(self) -> None:
        with producer_first_fixture("claude") as world:
            login = "fixture-credit@example.invalid"
            now = datetime.now(timezone.utc)
            reset = now + timedelta(days=2)
            _ = write_config_fixture(world.case.root / "configuration/accounts.conf",
                "claude_credit_accounts=none\nusage_stale_minutes=10\n")
            usage_store.write({login: {"weekly": {"left": 0, "at": now.isoformat(), "resets": reset.isoformat()}}})
            world.home.mkdir(exist_ok=True)
            _ = (world.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": login}}))
            identity = staff.StaffId(world.identity)
            row = staff.StaffRow(identity, "session", "fixture-restart", staff.StaffRoot(), current_session=identity,
                launch_folder=staff.SessionLaunchFolder(remote.local_machine(), world.folder),
                home=staff.SessionHome(world.home))
            reason = ("accounts: claude3 has credit use off and no weekly usage left. "
                      + f"Weekly usage resets at {reset:%Y-%m-%d %H:%M %z}.")
            with (patch.object(account, "label_for", return_value="claude3"),
                  patch.object(accounts, "user_zone", return_value=timezone.utc),
                  patch.object(restart, "session_launch", return_value=("claude", {}, ["--resume", world.identity])),
                  patch.object(herdr, "prepare_session_environment",
                               return_value=herdr.PreparedAgentEnvironment(world.folder, {})),
                  patch.object(herdr, "launch_prepared_agent") as launch):
                with self.assertRaises(accounts.AccountsError) as refused:
                    _ = restart.start_row(row, staff.StaffSnapshot((row,)), world.case.client)
                self.assertEqual(str(refused.exception), reason)
                launch.assert_not_called()
                self.assertEqual(resume_dwight(), stop_resume.ResumeFailed("dwight", reason))
            self.assertEqual(world.arguments, [])
            self.assertEqual(staff.initial_snapshot().rows, ())

    def test_restart_gives_a_live_producer_the_launch_request(self) -> None:
        with producer_first_fixture("claude") as world:
            _ = fixture_list_producer()
            name = "i1716-fixture-restart-5-producer"
            machine = remote.local_machine()
            row = fixture_member("producer", name="fixture-restart-5-producer", runtime_id=world.identity,
                                 doc=staff.LiveDoc(machine, world.folder),
                                 worktree=staff.PresentWorktree(machine, world.folder))
            row = staff.rename(row.id, name)
            self.assertEqual(row.kind, "producer")
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {"roles": {f"producer.{name}": "claude:sonnet:high"}}, update=True)
            with patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                    world.pane, herdr.PromptSubmissionNotRequired())) as launch:
                pane = restart.start_row(row, staff.initial_snapshot(), world.case.client,
                                         worker_scope=restart.WorkerRestartScope.SELECTED_ROWS)
            self.assertEqual(pane, world.pane)
            launch.assert_called_once()
            arguments = cast(list[str], launch.call_args.args[4])
            self.assertEqual(arguments[arguments.index("--model") + 1], "sonnet")
            child = cast(herdr.PreparedAgentEnvironment, launch.call_args.args[2])
            request = cast(dict[str, str], json.loads(child.env[pane_launch.producer_launch_request_key(row.id)]))
            self.assertEqual(request, {
                "member": row.id, "session": row.current_session, "kind": "claude",
                "folder": str(world.folder), "home": str(world.home),
            })

    def test_producer_first_publication_uses_the_selected_launch_configuration(self) -> None:
        with producer_first_fixture("claude") as world:
            registry = world.case.root / "configuration/models.conf"
            _ = write_registry(registry, {"compact_windows": {"producer": "300000"}}, update=True)

            def launch(name: str, pane: str, kind: str, agent_arguments: list[str],
                       opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout_ms: int, *,
                       claude_pane: herdr.ClaudePaneLaunch | herdr.ClaudePaneData = herdr.ClaudePaneData.LOOK_UP_MEMBER,
                       restart_pane: herdr.ScopedRestartPane | herdr.RegularPaneStart = herdr.RegularPaneStart.CURRENT,
                       ) -> herdr.PromptSubmissionNotRequired:
                outcome = world.start_agent(name, pane, kind, agent_arguments, opening, timeout_ms,
                                            claude_pane=claude_pane, restart_pane=restart_pane)
                _ = write_registry(registry, {"roles": {"producer": "codex:gpt-test:high"},
                                             "compact_windows": {"producer": "100000"}}, update=True)
                return outcome

            with (patch.object(world.case.client, "start_agent", side_effect=launch),
                  patch.object(models_registry, "launch_snapshot", wraps=models_registry.launch_snapshot) as snapshot,
                  patch.object(producer_creation, "require_record", wraps=producer_creation.require_record) as marker):
                result = resume_dwight()
            snapshot.assert_called_once()
            marker.assert_called_once()
            self.assertIsInstance(result, stop_resume.ClaudeUp, result)
            arguments, = world.arguments
            self.assertEqual(arguments[arguments.index("--autocompact") + 1], "300000")
            publication = pane_record.read("agents")[world.pane]
            self.assertTrue(publication.get("producer_binding", False))
            self.assertEqual(staff.initial_snapshot().rows[0].current_session, world.identity)

    def test_configured_producer_first_start_and_live_resume_keep_one_native_conversation(self) -> None:
        for shown in (None, "old-producer-title"):
            with self.subTest(native_title=shown), producer_first_fixture("claude") as world:
                member = fixture_member("producer", name="dwight", runtime_id=world.identity)
                world.active = True
                world.environment = {"CLAUDE_CONFIG_DIR": str(world.home)}
                world.case.client.rows.append({"pane_id": world.pane, "terminal_id": "native-terminal",
                    "workspace_id": "w1", "tab_id": "native-tab", "label": shown})
                world.case.client.native_ids[world.pane] = world.identity
                self.assertEqual(stop_resume.producer_conflicts(member.name, world.case.client),
                                 [(world.identity, world.pane)])

        cases: tuple[tuple[Literal["claude", "codex"], bool, str, bool], ...] = (
            ("claude", False, "opus", False), ("codex", False, "gpt-test", False), ("claude", True, "opus", False),
            ("claude", False, "claude-opus-producer-fixture", False),
            ("claude", False, "opus", True))
        for kind, existing, expected_model, check_binding in cases:
            with self.subTest(kind=kind, existing=existing, model=expected_model), producer_first_fixture(kind) as world:
                if expected_model == "claude-opus-producer-fixture":
                    environment = claude_catalog_environment(world.case.root / "caller-claude",
                        {"opus": "claude-opus-caller-fixture"})
                    _ = claude_catalog_environment(world.home, {"opus": expected_model})
                    _ = cast(object, world.case.enterContext(patch.dict(os.environ, environment)))
                if existing:
                    world.case.client.rows[0]["label"] = "dwight"
                    world.case.tab_titles["w1:t9"] = "dwight"
                result = resume_dwight()
                self.assertIsInstance(result, stop_resume.ClaudeUp, result)
                record = staff.initial_snapshot()
                self.assertEqual(len(record.rows), 1)
                row = record.rows[0]
                self.assertEqual((row.kind, row.name, row.id, row.current_session, row.parent),
                    ("producer", "dwight", world.identity, world.identity, staff.STAFF_ROOT))
                self.assertEqual(row.home, staff.SessionHome(world.home))
                self.assertEqual(row.worktree, staff.PresentWorktree(remote.local_machine(), world.folder))
                self.assertEqual(row.doc, staff.LiveDoc(remote.local_machine(), world.folder))
                self.assertEqual(world.case.client.opened[0][1:4], ("producers", "dwight", str(world.folder)))
                self.assertEqual(world.arguments[0].count("--no-daemon"), int(kind == "codex"))
                self.assertNotIn("--resume", world.arguments[0])
                self.assertNotIn("resume", world.arguments[0])
                self.assertEqual(world.arguments[0][world.arguments[0].index("--model") + 1],
                                 expected_model)
                self.assertIn("high" if kind == "claude" else 'model_reasoning_effort="high"', world.arguments[0])
                publication = pane_record.read("agents")["w1:p3"]
                self.assertEqual(publication.get("staff_id"), row.id)
                self.assertTrue(publication.get("producer_binding", False))
                if check_binding:
                    self.assertEqual([tab["staff_id"]
                        for space in herdr.saved_layout("agents")["workspaces"] for tab in space["tabs"]],
                        [row.id])
                for reference in ("dwight", str(row.id)):
                    self.assertIsInstance(stop_resume.resume(reference), stop_resume.ClaudeUp)
                self.assertEqual(len(world.arguments), 1)
                self.assertEqual(world.case.client.closed, [])

        for location in ("registry", "codex-index", "codex-account-index", "codex-dual-source", "pane-label", "tab-label", "two-live"):
            kind: Literal["claude", "codex"] = "codex" if location.startswith("codex") else "claude"
            with self.subTest(location=location), producer_first_fixture(kind) as world:
                case = world.case
                world.active = True
                world.environment = {"HERDR_SESSION": "agents", "HERDR_PANE_ID": world.pane,
                                     "CLAUDE_CONFIG_DIR" if kind == "claude" else "CODEX_HOME": str(world.home)}
                case.client.rows.append({"pane_id": world.pane, "terminal_id": "manual-terminal",
                    "tab_id": "manual-tab", "workspace_id": "w1", "label": "manual",
                    "agent_session": {"kind": "id", "value": world.identity}})
                case.client.native_ids[world.pane] = world.identity
                if location in ("registry", "two-live"):
                    directory = case.root / "sessions"
                    directory.mkdir(exist_ok=True)
                    _ = (directory / "456.json").write_text(json.dumps({
                        "pid": 456, "sessionId": world.identity, "name": "dwight", "cwd": str(world.folder),
                        "messagingSocketPath": "", "updatedAt": 1, "procStart": "generation-1"}))
                    if location == "two-live":
                        second = fixture_runtime_id("second-live-dwight")
                        foreground_test_support.write_argv(case.root / "proc", 457, ["claude"])
                        _ = (directory / "457.json").write_text(json.dumps({
                            "pid": 457, "sessionId": second, "name": "dwight", "cwd": str(world.folder),
                            "messagingSocketPath": "", "updatedAt": 1, "procStart": "generation-1"}))
                        case.client.rows.append({"pane_id": "w1:p4", "terminal_id": "second-terminal",
                            "tab_id": "second-tab", "workspace_id": "w1", "label": "dwight",
                            "agent_session": {"kind": "id", "value": second}})
                        original_result = case.client.result

                        def second_process(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                            if arguments == ("pane", "process-info", "--pane", "w1:p4"):
                                return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 457,
                                    "foreground_processes": [{"pid": 457, "argv": ["claude"]}]}}
                            return original_result(*arguments, deadline=deadline)

                        _ = case.enterContext(patch.object(case.client, "result", side_effect=second_process))
                elif location in ("codex-index", "codex-account-index", "codex-dual-source"):
                    home = case.root / (".codex" if location == "codex-index" else ".codex7")
                    home.mkdir()
                    _ = (home / "session_index.jsonl").write_text(json.dumps({
                        "id": world.identity, "thread_name": "dwight"}) + "\n")
                    cast(Mock, herdr.codex_conversations).return_value = herdr.CodexConversations({world.identity: (456,)}, ())
                    if location == "codex-dual-source":
                        case.client.rows[-1]["label"] = "dwight"
                        _ = case.client.rows[-1].pop("agent_session")
                elif location == "pane-label":
                    case.client.rows[-1]["label"] = "dwight"
                else:
                    case.tab_titles["manual-tab"] = "dwight"
                if location in ("registry", "codex-index", "codex-account-index"):
                    self.assertEqual(stop_resume.producer_conflicts("dwight", case.client), [])
                if location in ("registry", "codex-index", "codex-account-index", "two-live"):
                    # The native launch record identifies the producer before staff admission.
                    case.client.rows[-2 if location == "two-live" else -1]["label"] = "dwight"
                entry = pane_launch.launch(world.pane, world.identity, str(world.folder), world.environment,
                    [kind, "-n", "dwight"], kind=kind)
                pane_record.write("agents", entry)
                if location == "two-live":
                    second = fixture_runtime_id("second-live-dwight")
                    entry = pane_launch.launch("w1:p4", second, str(world.folder), world.environment,
                        ["claude", "-n", "dwight"], kind="claude")
                    pane_record.write("agents", entry)
                    native_process = pane_reader.native_process
                    def second_native(pid: int, family: str, reported: str | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> pane_reader.NativeAgentProcess:
                        if pid == 457:
                            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(second), "generation-1", world.environment)
                        return native_process(pid, family, reported)
                    _ = case.enterContext(patch.object(pane_reader, "native_process", side_effect=second_native))
                result = resume_dwight()
                if location == "two-live":
                    self.assertIsInstance(result, stop_resume.ResumeFailed, result)
                    assert isinstance(result, stop_resume.ResumeFailed)
                    for identity, pane in ((world.identity, world.pane), (fixture_runtime_id("second-live-dwight"), "w1:p4")):
                        self.assertIn(identity, result.reason)
                        self.assertIn(pane, result.reason)
                    self.assertEqual(len(result.reason.splitlines()), 1)
                    self.assertEqual(staff.initial_snapshot().rows, ())
                else:
                    self.assertIsInstance(result, stop_resume.ClaudeUp, result)
                    assert isinstance(result, stop_resume.ClaudeUp)
                    self.assertEqual((result.session_id, result.pane_id, result.start_state),
                                     (world.identity, world.pane, ClaudeStartState.ALREADY_RUNNING))
                    self.assertEqual([(row.name, row.current_session, row.home) for row in staff.initial_snapshot().rows],
                                     [("dwight", world.identity, staff.SessionHome(world.home))])
                self.assertEqual(world.arguments, [])
                self.assertEqual(case.client.opened, [])
                self.assertEqual(list((case.root / "panes").glob(".producer-admission-*")), [])

        for reference, owned in (("dwight", True), ("old producer title", True), ("dwight", False)):
            with self.subTest(daemon_name=reference, owned=owned), producer_first_fixture("codex") as world:
                if owned:
                    member = fixture_member("producer", name="dwight", runtime_id=fixture_runtime_id("fixed-producer"))
                    member = staff.update_current_session(member.current_session, staff.native_id(world.identity))
                    self.assertNotEqual(member.id, member.current_session)
                read = codex_daemon.DaemonRead(
                    codex_daemon.CodexDaemon(world.home, world.home / "daemon.sock"),
                    [codex_daemon.DaemonSession(world.identity, str(world.folder), "idle")])
                with patch.object(codex_daemon, "read_daemons", return_value=[read]):
                    self.assertEqual(stop_resume.producer_conflicts(reference, world.case.client),
                                     [(world.identity, "outside herdr")] if owned and reference == "dwight" else [])

        for kind in ("claude", "codex"):
            with self.subTest(renamed_producer=kind), producer_first_fixture(kind) as world:
                member = staff.StaffRow(staff.StaffId("fixed-producer"), "producer", "renamed-producer", staff.StaffRoot(),
                                        current_session=staff.native_id(world.identity))
                directory = world.case.root / "sessions"
                directory.mkdir(exist_ok=True)
                _ = (directory / "456.json").write_text(json.dumps({
                    "pid": 456, "sessionId": world.identity, "name": "old-producer", "cwd": str(world.folder),
                    "messagingSocketPath": "", "updatedAt": 1, "procStart": "generation-1"}))
                world.home.mkdir(exist_ok=True)
                _ = (world.home / "session_index.jsonl").write_text(json.dumps({
                    "id": world.identity, "thread_name": "old-producer"}) + "\n")
                with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((member,))), \
                     patch.object(pane_reader, "process_environment", return_value={}), \
                     patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations(
                         {world.identity: (456,)} if kind == "codex" else {}, ())):
                    self.assertEqual(stop_resume.producer_conflicts(member.name, world.case.client),
                                     [(world.identity, "outside herdr")])
                    self.assertEqual(stop_resume.producer_conflicts("old-producer", world.case.client), [])

    def test_reserved_producer_shell_retries_with_the_current_claude_group_account(self) -> None:
        with producer_first_fixture("claude") as world:
            with patch.object(world.case.client, "start_agent", side_effect=OSError("fixture launch failure")):
                self.assertIsInstance(resume_dwight(), stop_resume.ResumeFailed)
            self.assertEqual(staff.initial_snapshot().rows, ())
            self.assertEqual(world.environment["CLAUDE_CONFIG_DIR"], str(world.home))
            target = world.case.root / ".claude4"
            world.case.select_launch_account("producers", "claude4")
            result = resume_dwight()
            self.assertIsInstance(result, stop_resume.ClaudeUp, result)
            assert isinstance(result, stop_resume.ClaudeUp)
            self.assertEqual((result.session_id, result.pane_id, result.account), (world.identity, "w1:p3", "claude4"))
            self.assertEqual(world.environment["CLAUDE_CONFIG_DIR"], str(target))
            self.assertEqual(staff.initial_snapshot().rows[0].home, staff.SessionHome(target))
            self.assertEqual(len(world.case.client.opened), 1)

    def test_interrupted_producer_admission_reuses_its_live_native_conversation(self) -> None:
        lost_stages = {"lost", "replaced", "unpublished", "foreign-recovery", "native-recovery"}
        first_ownership_stages = {"foreign-first", "native-first"}
        recovery_ownership_stages = {"foreign-recovery", "native-recovery"}
        ownership_stages = first_ownership_stages | recovery_ownership_stages
        resumed_stages = {"lost", "replaced"} | recovery_ownership_stages
        for stage in ("admission", "publication", "lost", "replaced", "unpublished", "named-before-retry", "unrecorded",
                      "foreign-first", "foreign-recovery", "native-first", "native-recovery", "broken-registry", "live-replacement"):
            with self.subTest(stage=stage), producer_first_fixture("claude") as world:
                if stage == "publication":
                    boundary = patch.object(pane_launch, "staff_admitted", side_effect=OSError("fixture publication failure"))
                elif stage in ("unpublished", "named-before-retry"):
                    boundary = patch.object(world.case.client, "start_agent", side_effect=OSError("fixture launch failure"))
                elif stage == "unrecorded" or stage in first_ownership_stages:
                    boundary = patch.object(stop_resume, "write_text_atomic", side_effect=OSError("fixture reservation failure"))
                else:
                    boundary = patch.object(staff, "ensure", side_effect=staff.StaffUnreadable("fixture admission failure"))
                with boundary:
                    self.assertIsInstance(resume_dwight(), stop_resume.ResumeFailed)
                self.assertEqual(len(staff.initial_snapshot().rows), 1 if stage == "publication" else 0)
                if stage == "named-before-retry":
                    registry = world.case.root / "sessions"
                    registry.mkdir(exist_ok=True)
                    _ = (registry / "123.json").write_text(json.dumps({
                        "pid": 123, "sessionId": fixture_runtime_id("manual-dwight"), "name": "dwight",
                        "messagingSocketPath": "", "updatedAt": 1, "procStart": "generation-1"}))
                if stage == "live-replacement":
                    _ = world.case.client.native_ids.pop(world.pane)
                    world.identity = fixture_runtime_id("replacement-dwight")
                    world.pane = "w1:p4"
                    world.environment["HERDR_PANE_ID"] = world.pane
                    world.case.client.native_ids[world.pane] = world.identity
                    world.case.client.rows.append({"pane_id": world.pane, "terminal_id": "replacement-terminal",
                        "tab_id": "replacement-tab", "workspace_id": "w1", "label": "dwight",
                        "agent_session": {"kind": "id", "value": world.identity}})
                    replacement = pane_launch.launch(world.pane, world.identity, str(world.folder), world.environment,
                        ["claude", "-n", "dwight"], kind="claude")
                    pane_record.write("agents", replacement)
                if stage in lost_stages:
                    world.active = False
                    _ = world.case.client.native_ids.pop(world.pane, None)
                    if stage == "replaced":
                        world.case.client.rows[-1]["terminal_id"] = "another-terminal"
                    else:
                        _ = world.case.client.rows.pop()
                foreign_pane = "w1:p9" if stage in recovery_ownership_stages else world.pane
                foreign = world.case.entry.copy()
                foreign["pane_id"] = foreign_pane
                if stage in ownership_stages:
                    if stage in recovery_ownership_stages:
                        world.case.client.rows.append({"pane_id": foreign_pane, "terminal_id": "foreign-terminal",
                            "tab_id": "foreign-tab", "label": "dwight", "workspace_id": "w1"})
                    if stage.startswith("foreign-"):
                        pane_record.write("agents", foreign)
                        foreign = pane_record.read_strict("agents")[foreign_pane]
                    else:
                        world.case.client.rows[-1]["agent_session"] = {"kind": "id", "value": cast(pane_launch.NativePaneLaunch, foreign)["session_id"]}
                if stage == "broken-registry":
                    receipts = {path.name: path.read_text() for path in (world.case.root / "panes").glob(".producer-admission-*")}
                    with patch.dict(os.environ):
                        _ = os.environ.pop("MODELS_LAUNCH_CONFIGURATION", None)
                        registry = Path(os.environ["CONF_DIR"]) / "models.conf"
                        saved = registry.read_bytes()
                        registry.unlink()
                        try:
                            failed = resume_dwight()
                        finally:
                            _ = registry.write_bytes(saved)
                    self.assertIsInstance(failed, stop_resume.ResumeFailed, failed)
                    self.assertEqual(staff.initial_snapshot().rows, ())
                    self.assertEqual({path.name: path.read_text() for path in (world.case.root / "panes").glob(".producer-admission-*")}, receipts)
                result = resume_dwight()
                if stage == "named-before-retry":
                    self.assertIsInstance(result, stop_resume.ClaudeUp, result)
                    assert isinstance(result, stop_resume.ClaudeUp)
                    self.assertEqual(result.start_state, ClaudeStartState.STARTED)
                    self.assertEqual(len(world.case.client.opened), 1)
                    self.assertEqual(world.case.client.closed, [])
                if stage in ownership_stages:
                    self.assertNotIn(foreign_pane, world.started_panes)
                    if stage.startswith("foreign-"):
                        self.assertEqual(pane_record.read_strict("agents")[foreign_pane], foreign)
                    else:
                        self.assertEqual(world.case.client.rows[-2]["agent_session"], {"kind": "id", "value": cast(pane_launch.NativePaneLaunch, foreign)["session_id"]})
                self.assertIsInstance(result, stop_resume.ClaudeUp, result)
                if stage == "live-replacement":
                    assert isinstance(result, stop_resume.ClaudeUp)
                    self.assertEqual((result.session_id, result.pane_id, result.start_state),
                                     (world.identity, world.pane, ClaudeStartState.ALREADY_RUNNING))
                self.assertEqual(staff.initial_snapshot().rows[0].current_session, world.identity)
                self.assertEqual(len(staff.initial_snapshot().rows), 1)
                self.assertEqual(len(world.arguments), 2 if stage in resumed_stages else 1)
                self.assertEqual(len(world.case.client.opened), 2 if stage in lost_stages | first_ownership_stages | {"unrecorded"} else 1)
                if stage == "unrecorded":
                    self.assertEqual([pane["pane_id"] for pane in world.case.client.rows
                                      if pane["pane_id"] in world.started_panes or pane["label"] == "dwight"], [world.pane])
                self.assertTrue(pane_record.read("agents")[world.pane].get("producer_binding", False))
                self.assertEqual(list((world.case.root / "panes").glob(".producer-admission-*")), [])
                if stage in resumed_stages:
                    self.assertIn("--resume", world.arguments[-1])
                    self.assertEqual(world.arguments[-1][world.arguments[-1].index("--resume") + 1], world.identity)
                    self.assertNotIn("w1:p3", pane_record.read("agents"))
                elif stage == "unpublished":
                    self.assertNotIn("--resume", world.arguments[-1])

    def test_stop_unit_workers_rerun_after_pane_stop(self) -> None:
        parent = staff.StaffId("holder")
        rows = [staff.StaffRow(staff.StaffId(f"row-{i}"), "worker", f"worker-{i}", staff.ReportsTo(parent),
                              current_session=staff.StaffId(f"native-{i}")) for i in range(5)]
        states: list[worker_panes.WorkerPane] = [
            worker_panes.OpenWorker(rows[0], "p0", "t0", herdr.AgentStatus.WORKING),
            worker_panes.StoppedWorker(rows[1], "p1", "t1"), worker_panes.ClosedWorker(rows[2]),
            worker_panes.ProcessUnknownWorker(rows[3], "p3", "t3", "unreadable process"),
            worker_panes.UncertainWorker(rows[4], "duplicate terminal")]
        record = staff.StaffSnapshot(tuple(rows))
        def finish(row: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
            del client
            self.assertEqual(row, rows[0])
            self.assertEqual(deadline, math.inf)
            states[0] = worker_panes.StoppedWorker(rows[0], "p0", "t0")
            return True
        def observed(_parent: staff.StaffId, _record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
            return list(states)
        with (patch.object(worker_panes, "observe", side_effect=observed),
              patch.object(restart, "stop_row", side_effect=finish) as stop):
            expected = ["worker-3: unreadable process", "worker-4: duplicate terminal"]
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(stop_resume.stop_unit_workers(parent, record), expected)
            self.assertEqual(errors.getvalue(), "")
            self.assertEqual(stop_resume.stop_unit_workers(parent, record), expected)
        self.assertEqual(stop.call_count, 1)
        self.assertEqual(record.rows, tuple(rows))

    def test_unresolved_worker_has_one_report_line_and_keeps_stop_diagnostics(self) -> None:
        parent = staff.StaffId("holder")
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(parent),
                             current_session=staff.StaffId("native-worker"))
        def stop(_row: staff.StaffRow, _client: herdr.Herdr, *, deadline: float) -> bool:
            del deadline
            print("warning: recovered shutdown configuration", file=sys.stderr)
            print("impl: restart anomaly: no shell proof", file=sys.stderr)
            return False
        with (patch.object(worker_panes, "observe", return_value=[worker_panes.OpenWorker(row, "pane", "terminal", herdr.AgentStatus.WORKING)]),
              patch.object(restart, "stop_row", side_effect=stop), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.stop_unit_workers(parent, staff.StaffSnapshot((row,))), ["impl: not proved stopped"])
        self.assertEqual(errors.getvalue().splitlines(), ["warning: recovered shutdown configuration",
            "impl: restart anomaly: no shell proof"])
        record = staff.StaffSnapshot((row,))
        with patch.object(worker_panes, "observe", side_effect=PermissionError("pane session is unreadable")):
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(stop_resume.stop_unit_workers(parent, record),
                                 ["holder: pane session is unreadable"])
            self.assertEqual(errors.getvalue().splitlines(), ["anomaly: holder: pane session is unreadable"])
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(stop_resume.stop_unit_workers(parent, record, report_read_failure=False),
                                 ["holder: pane session is unreadable"])
            self.assertEqual(errors.getvalue(), "")

    def test_worker_stop_proves_the_retained_pane_without_a_director_tab(self) -> None:
        parent = staff.StaffId("holder")
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(parent),
                             current_session=staff.StaffId("native-worker"))
        before = worker_panes.OpenWorker(row, "pane", "terminal", herdr.AgentStatus.WORKING)
        for pane, terminal, activity, conversation, success in (
                ("", "", herdr.PaneAtShell(), herdr.StoppedConversation(), True),
                ("", "", herdr.PaneAtShell(), herdr.LiveConversation("claude", (123,)), False),
                ("pane", "terminal", herdr.PaneAtShell(), herdr.StoppedConversation(), True),
                ("other-pane", "terminal", herdr.PaneAtShell(), herdr.StoppedConversation(), False),
                ("pane", "other-terminal", herdr.PaneAtShell(), herdr.StoppedConversation(), False),
                ("pane", "terminal", herdr.PaneRunning(("busy",)), herdr.StoppedConversation(), False),
                ("pane", "terminal", herdr.PaneRunning(("codex", "python")), herdr.StoppedConversation(), False),
                ("pane", "terminal", herdr.PaneAtShell(), herdr.LiveConversation("claude", (123,)), False)):
            with (self.subTest(pane=pane, terminal=terminal, activity=activity),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(worker_panes, "observe", side_effect=[[before], [worker_panes.ClosedWorker(row)]]),
                  patch.object(self.client, "panes", return_value=[{"pane_id": pane, "terminal_id": terminal}] if pane else []),
                  patch.object(self.client, "tab_sessions", return_value=[]),
                  patch.object(self.client, "pane_activity", return_value=activity),
                  patch.object(herdr, "read_conversation", return_value=conversation),
                  patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped("native-worker", 123))):
                result = stop_resume.stop(row.id)
                self.assertEqual(isinstance(result, stop_resume.Stopped), success)
                if isinstance(activity, herdr.PaneRunning):
                    self.assertIsInstance(result, stop_resume.StopFailed)
                    assert isinstance(result, stop_resume.StopFailed)
                    self.assertIn("pane pane", result.reason)
                    self.assertIn(f"foreground processes: {', '.join(activity.commands)}", result.reason)

    def test_worker_stop_with_a_closed_pane_requires_a_complete_registry(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId("native-worker"))
        before = worker_panes.OpenWorker(row, "pane", "terminal", herdr.AgentStatus.WORKING)
        for cause in ("missing folder", "unreadable record"):
            registry = self.root / cause
            unreadable = registry
            if cause == "unreadable record":
                registry.mkdir()
                unreadable = registry / "unfinished.json"
                _ = unreadable.write_text("{")
            with (self.subTest(cause=cause),
                  patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(registry)}),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(worker_panes, "observe", return_value=[before]),
                  patch.object(self.client, "panes", return_value=[]),
                  patch.object(runtime_sessions, "session_liveness", side_effect=session_records.session_liveness),
                  patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped(row.current_session, 123)),
                  patch.object(stop_resume, "_retire_prompt") as retired):
                result = stop_resume.stop(row.id, "claude")
            self.assertIsInstance(result, stop_resume.StopUnproved)
            assert isinstance(result, stop_resume.StopUnproved)
            self.assertIn(f"session registry unreadable: {unreadable}", result.reason)
            retired.assert_not_called()
        self.kill.assert_not_called()

    def test_worker_stop_rejects_an_unreadable_retained_pane(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId("native-worker"))
        before = worker_panes.OpenWorker(row, "pane", "terminal", herdr.AgentStatus.WORKING)
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(worker_panes, "observe", return_value=[before]),
              patch.object(self.client, "panes", side_effect=herdr_types.HerdrFailure("unreadable")),
              patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped("native-worker", 123))):
            result = stop_resume.stop(row.id)
        self.assertIsInstance(result, stop_resume.StopFailed)

    def test_recorded_codex_worker_checks_both_stop_steps_without_the_claude_registry(self) -> None:
        identity = self.entry["session_id"]
        home = self.root / ".codex"
        (home / "sessions").mkdir(parents=True, exist_ok=True)
        (home / "sessions" / f"rollout-{identity}.jsonl").touch()
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId(identity), home=staff.SessionHome(home))
        snapshot = staff.StaffSnapshot((row,), running_sessions=frozenset())
        self.assertEqual(snapshot.backends.get(row.id), staff.CodexBackend(home))
        atomic_file.write_text_atomic(pane_record.record_path("agents"), "{}\n")
        with (patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(self.root / "missing-sessions")}),
              patch.object(staff, "initial_snapshot", return_value=snapshot),
              patch.object(worker_panes, "observe", return_value=[
                  worker_panes.OpenWorker(row, "pane", "terminal", herdr.AgentStatus.WORKING)]),
              patch.object(self.client, "panes", return_value=[]),
              patch.object(runtime_sessions, "session_liveness", wraps=session_records.session_liveness) as claude,
              patch.object(herdr, "read_conversation", wraps=herdr.read_conversation) as native):
            self.assertIsNone(pane_record.publication_for_session(identity))
            for reference in (row.id, row.name):
                with self.subTest(reference=reference):
                    native.reset_mock()
                    self.assertEqual(stop_resume.stop(reference), stop_resume.NotRunning(identity))
                    self.assertEqual([seen.args for seen in native.call_args_list],
                                     [(identity, "codex"), (identity, "codex")])
        claude.assert_not_called()
        self.kill.assert_not_called()

    def test_stopped_codex_worker_with_unknown_thread_cannot_prove_absence(self) -> None:
        identity = self.entry["session_id"]
        home = self.root / ".codex"
        (home / "sessions").mkdir(parents=True, exist_ok=True)
        (home / "sessions" / f"rollout-{identity}.jsonl").touch()
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId(identity), home=staff.SessionHome(home))
        snapshot = staff.StaffSnapshot((row,), running_sessions=frozenset())
        self.assertEqual(snapshot.backends.get(row.id), staff.CodexBackend(home))
        atomic_file.write_text_atomic(pane_record.record_path("agents"), "{}\n")
        with (patch.object(staff, "initial_snapshot", return_value=snapshot),
              patch.object(worker_panes, "observe", return_value=[
                  worker_panes.StoppedWorker(row, "pane", "terminal")]),
              patch.object(self.client, "panes", return_value=[]),
              patch.object(stop_resume, "_retire_prompt") as retired):
            result = stop_resume.stop(row.id, codex=herdr.CodexConversations({}, ("sdlc (Codex thread unknown)",)))
        self.assertIsInstance(result, stop_resume.StopUnproved)
        assert isinstance(result, stop_resume.StopUnproved)
        self.assertIn("Codex thread unknown", result.reason)
        retired.assert_not_called()
        self.kill.assert_not_called()

    def test_stopped_codex_worker_needs_no_launch_or_signal_on_a_repeated_stop(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId(identity))
        self.client.rows[0]["agent_session"] = None
        atomic_file.write_text_atomic(pane_record.record_path("agents"), "{}\n")
        observed = worker_panes.StoppedWorker(row, "w1:p2", "w1:p2-terminal")
        results: list[StopResult] = []
        stop = stop_resume.stop
        def finish(session: str, *, deadline: float) -> StopResult:
            result = stop(session, deadline=deadline)
            results.append(result)
            return result
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(worker_panes, "observe", return_value=[observed]),
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, ())),
              patch.object(stop_resume, "stop", side_effect=finish),
              patch.object(stop_resume, "_stop", wraps=stop_resume._stop) as native_stop,  # pyright: ignore[reportPrivateUsage]
              patch.object(stop_resume, "_worker_stopped", wraps=stop_resume._worker_stopped) as proof,  # pyright: ignore[reportPrivateUsage]
              redirect_stderr(io.StringIO()) as errors):
            self.assertIsNone(pane_record.publication_for_session(identity))
            self.assertTrue(restart.stop_row(row, self.client))
        self.assertEqual(results, [stop_resume.NotRunning(identity)])
        native_stop.assert_not_called()
        self.assertEqual(proof.call_count, 1)
        self.kill.assert_not_called()
        self.assertEqual(errors.getvalue(), "")

    def codex_until_signal(self, *, wanted: str = "") -> herdr.CodexConversations:
        del wanted
        return herdr.CodexConversations({} if self.kill.called else {self.entry["session_id"]: (123,)}, ())

    def test_closed_worker_still_signals_its_live_native_conversation(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId(identity))
        self.client.rows.clear()
        self.entry["kind"] = "codex"
        pane_record.write("agents", self.entry)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(worker_panes, "observe", return_value=[worker_panes.ClosedWorker(row)]),
              patch.object(herdr, "codex_conversations", side_effect=self.codex_until_signal),
              patch.object(stop_resume, "_stop", wraps=stop_resume._stop) as native_stop):  # pyright: ignore[reportPrivateUsage]
            self.assertTrue(restart.stop_row(row, self.client))
        native_stop.assert_called_once_with(identity, "")
        self.kill.assert_called_once_with(123, signal.SIGTERM)

    def test_closed_worker_needs_no_retained_shell_proof(self) -> None:
        row = staff.StaffRow(staff.StaffId("closed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId("native-worker"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(worker_panes, "observe", return_value=[worker_panes.ClosedWorker(row)]),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning("native-worker"))):
            self.assertEqual(stop_resume.stop(row.id), stop_resume.NotRunning("native-worker"))

    def test_shutdown_uses_committed_values_and_keeps_the_recovery_warning(self) -> None:
        config = self.root / "committed-config"
        write_session_retries_fixture(config)
        path = config / "shutdown.conf"
        atomic_file.write_text_atomic(path, "# range: 5e-324..\nstop_grace_seconds=.2\n# range: 5e-324..\nkill_grace_seconds=.3\n")
        for args in (("init", "-q"), ("add", "shutdown.conf"),
                     ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "settings")):
            _ = subprocess.run(["git", "-C", str(config), *args], capture_output=True, check=True)
        atomic_file.write_text_atomic(path, "# range: 5e-324..\nstop_grace_seconds=bad\n# range: 5e-324..\nkill_grace_seconds=.3\n")
        self.process.side_effect = self.alive_until_kill
        self.live.return_value = sessions.LiveSessionProcess(123)
        with patch.dict(os.environ, {"CONF_DIR": str(config)}), redirect_stderr(io.StringIO()) as warnings:
            result = stop_resume.stop(self.entry["session_id"])
        self.assertIsInstance(result, stop_resume.Stopped)
        self.assertIn("stop_grace_seconds='bad'", warnings.getvalue())
        self.assertAlmostEqual(self.clock.elapsed, .2)

    def test_worker_stops_share_the_outer_deadline_concurrently(self) -> None:
        parent = staff.StaffId("holder")
        rows = tuple(staff.StaffRow(staff.StaffId(f"row-{i}"), "worker", f"worker-{i}", staff.ReportsTo(parent),
                                   current_session=staff.StaffId(f"native-{i}")) for i in range(3))
        states = [worker_panes.OpenWorker(row, row.name, row.name, herdr.AgentStatus.WORKING) for row in rows]
        config = self.root / "config"
        atomic_file.write_text_atomic(config / "shutdown.conf", "# range: 5e-324..\nstop_grace_seconds=.25\n# range: 5e-324..\nkill_grace_seconds=.5\n")
        joined = Barrier(3)
        def stop(row: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
            del row, client
            self.assertEqual(deadline, outer_deadline)
            _ = joined.wait(timeout=5)
            return True
        outer_deadline = time.monotonic() + 100
        with (operation_deadline.within(outer_deadline),
              patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(worker_panes, "observe", return_value=states),
              patch.object(restart, "stop_row", side_effect=stop)):
            self.assertEqual(stop_resume.stop_unit_workers(parent, staff.StaffSnapshot(rows)), [])

    def test_slow_reads_preserve_each_concurrent_signal_grace(self) -> None:
        parent = staff.StaffId("holder")
        rows = tuple(staff.StaffRow(staff.StaffId(f"row-{i}"), "worker", f"worker-{i}", staff.ReportsTo(parent),
                                   current_session=staff.StaffId(f"native-{i}")) for i in range(3))
        states = [worker_panes.OpenWorker(row, row.name, row.name, herdr.AgentStatus.WORKING) for row in rows]
        for stop_grace, kill_grace in ((.25, .5), (.5, 1)):
            joined, lock = Barrier(3), Lock()
            elapsed: list[float] = []
            self.kill.reset_mock()
            self.clock.elapsed = 0
            config = self.root / "config"
            atomic_file.write_text_atomic(config / "shutdown.conf",
                f"# range: 5e-324..\nstop_grace_seconds={stop_grace}\n# range: 5e-324..\nkill_grace_seconds={kill_grace}\n")
            def read(identity: str, _kind: str = "") -> herdr.LiveConversation:
                self.advance(10)
                _ = joined.wait(timeout=5)
                return herdr.LiveConversation("claude",  (100 + int(identity.rsplit("-", 1)[1]),))
            def native(pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
                return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(str(rows[pid - 100].current_session)), "started", {})
            def send(pid: int, number: int) -> None:
                operation_deadline.check()
                self.kill(pid, number)
            def stopped(session: str, kind: str = "") -> StopResult:
                result = stop_resume._stop(session, kind)  # pyright: ignore[reportPrivateUsage]
                with lock:
                    elapsed.append(self.clock.elapsed)
                return result
            with (self.subTest(stop_grace=stop_grace, kill_grace=kill_grace),
                  patch.dict(os.environ, {"CONF_DIR": str(config)}),
                  patch.object(time, "monotonic", lambda: self.clock.elapsed),
                  patch.object(staff, "row_operation", return_value=nullcontext()),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)),
                  patch.object(worker_panes, "observe", return_value=states),
                  patch.object(self.client, "panes", return_value=[]),
                  patch.object(stop_resume, "_stop_recorded", side_effect=stopped),
                  patch.object(stop_resume, "_same_process", return_value=True),
                  patch.object(stop_resume, "_signal_process", side_effect=send),
                  patch.object(herdr, "read_conversation", side_effect=read),
                  patch.object(pane_reader, "native_process", side_effect=native),
                  patch.object(herdr, "check_native_target", return_value=True)):
                self.assertEqual(len(stop_resume.stop_unit_workers(parent, staff.StaffSnapshot(rows))), 3)
            self.assertEqual(self.kill.call_count, 6)
            self.assertEqual(len(elapsed), 3)
            for duration in elapsed:
                self.assertAlmostEqual(duration, 10 + stop_grace + kill_grace)

    def test_unknown_stop_reason_prints_once_through_each_caller(self) -> None:
        parent = staff.StaffId("holder")
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(parent),
                             current_session=staff.StaffId("native-worker"))
        for batch in (False, True):
            with (self.subTest(batch=batch),
                  patch.object(staff, "row_operation", return_value=nullcontext()),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(self.client, "panes", return_value=[]),
                  patch.object(stop_resume, "_record_launches"),
                  patch.object(worker_panes, "observe", return_value=[worker_panes.OpenWorker(row, "pane", "terminal", herdr.AgentStatus.WORKING)]),
                  patch.object(herdr, "read_conversation", return_value=herdr.UnknownConversation("native evidence unavailable")),
                  redirect_stderr(io.StringIO()) as errors):
                if batch:
                    self.assertEqual(stop_resume.stop_unit_workers(parent, staff.StaffSnapshot((row,))), ["impl: not proved stopped"])
                else:
                    self.assertFalse(restart.stop_row(row, self.client))
            self.assertEqual(errors.getvalue().splitlines(), ["impl: restart anomaly: native evidence unavailable"])

    def test_stop_uses_the_runtime_from_an_ended_launch_with_a_fixed_staff_id(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-agent"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(identity),
                             home=staff.SessionHome(self.root / ".claude3"))
        for kind in ("claude", "codex"):
            entry = self.entry.copy()
            entry.update(session_id=str(row.id), kind=kind, ended=True)
            pane_record.write("agents", entry)
            unknown = ("accounts (Codex thread unknown)",) if kind == "claude" else ()
            with (self.subTest(kind=kind),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(runtime_sessions, "session_liveness", return_value=runtime_sessions.SessionNotLive()),
                  patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, unknown)),
                  patch.object(herdr, "read_conversation", wraps=herdr.read_conversation) as read):
                self.assertEqual(stop_resume.stop(row.id), stop_resume.NotRunning(identity))
                read.assert_called_once_with(identity, kind)
        self.kill.assert_not_called()

    def daemon_client(self, identity: str) -> None:
        process = pane_reader.NativeAgentProcess(codex_daemon.DaemonThread(identity), "generation-1", {})
        _ = self.enterContext(patch.object(pane_reader, "native_process", return_value=process))

    def test_no_daemon_stop_does_not_wait_for_a_listed_thread(self) -> None:
        identity = self.entry["session_id"]
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({identity: ()}, ())):
            result = stop_resume.stop(identity, "codex", exact_native=True,
                                      codex=herdr.CodexConversations({identity: (123,)}, ()))
        self.assertIsInstance(result, stop_resume.StopUnproved)
        self.wait.assert_not_called()

    def test_daemon_stop_finishes_on_the_first_read_without_its_thread(self) -> None:
        identity = self.entry["session_id"]
        self.daemon_client(identity)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        other = fixture_runtime_id("other-thread")
        with patch.object(herdr, "codex_conversations", side_effect=[
                herdr.CodexConversations({identity: (), other: (456,)}, ()),
                herdr.CodexConversations({other: (456,)}, ())]) as scan:
            result = stop_resume.stop(identity, "codex", exact_native=True,
                                      codex=herdr.CodexConversations({identity: (123,)}, ()))
        self.assertEqual(result, stop_resume.Stopped(identity, 123))
        self.assertEqual(scan.call_count, 2)
        self.assertAlmostEqual(self.clock.elapsed, 0.1)

    def test_codex_stop_confirms_the_thread_without_a_delay(self) -> None:
        identity = self.entry["session_id"]
        self.daemon_client(identity)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with redirect_stdout(io.StringIO()) as output, patch.object(herdr, "codex_conversations", side_effect=[
                herdr.CodexConversations({identity: (123,)}, ()), herdr.CodexConversations({}, ())]) as scan:
            self.assertEqual(stop_resume.stop(identity, "codex", exact_native=True), stop_resume.Stopped(identity, 123))
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(output.getvalue(), "")
        self.wait.assert_not_called()

    def test_codex_stop_accepts_proof_at_the_budget_boundaries(self) -> None:
        identity = self.entry["session_id"]
        self.daemon_client(identity)
        grace = STOP_GRACE_SECONDS
        budget = STOP_BUDGET_SECONDS + 60
        for exit_time, drop_time, read_time in ((grace, grace + 60, 0), (0, 0, budget + 1), (budget + 1, 0, 0)):
            self.clock.elapsed = 0.0

            def process(*_args: object) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                if self.kill.called:
                    self.clock.elapsed = exit_time
                    return sessions.SessionNotLive()
                return sessions.LiveSessionProcess(123)

            def scan(*, wanted: str) -> herdr.CodexConversations:
                self.clock.elapsed += read_time
                return herdr.CodexConversations({wanted: ()} if self.clock.elapsed < drop_time else {}, ())

            self.kill.reset_mock()
            self.process.side_effect = process
            with (self.subTest(exit_time=exit_time), patch.object(herdr, "codex_conversations", side_effect=scan)):
                result = stop_resume.stop(identity, "codex", exact_native=True,
                                          codex=herdr.CodexConversations({identity: (123,)}, ()))
                self.assertEqual(result, stop_resume.Stopped(identity, 123))
                self.assertGreaterEqual(self.clock.elapsed, drop_time)

    def test_codex_stop_uses_the_earlier_deadline_when_the_thread_remains(self) -> None:
        identity = self.entry["session_id"]
        self.daemon_client(identity)
        row = staff.StaffRow(staff.StaffId("stable-row"), "producer", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        grace = STOP_GRACE_SECONDS
        budget = STOP_BUDGET_SECONDS + 60
        for rows, name, limit in (((row,), "alpha", grace / 2), ((), identity, budget * 2)):
            self.clock.elapsed = 0.0
            self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
            with (self.subTest(name=name), patch.object(time, "monotonic", lambda: self.clock.elapsed),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)),
                  patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({identity: ()}, ()))):
                result = stop_resume.stop(identity, "codex", exact_native=True, deadline=limit,
                                          codex=herdr.CodexConversations({identity: (123,)}, ()))
                assert isinstance(result, stop_resume.StopUnproved), result
                self.assertEqual(result.reason, "Codex still holds the conversation: another Codex session has it open, "
                    + "or a message started a turn. Close the other session if there is one, then run the command again.")
                self.assertAlmostEqual(self.clock.elapsed, min(limit, budget))
        self.start.assert_not_called()

    def test_stop_without_a_publication_still_finds_a_live_codex_session(self) -> None:
        identity = self.entry["session_id"]
        self.process.side_effect = self.alive_until_kill
        with (patch.object(pane_record, "publication_for_session", return_value=None),
              patch.object(runtime_sessions, "session_liveness", return_value=runtime_sessions.SessionNotLive()),
              patch.object(herdr, "codex_conversations", side_effect=[
                  herdr.CodexConversations({identity: (123,)}, ("unrelated unknown",)), herdr.CodexConversations({}, ())]),
              patch.object(herdr, "read_conversation", wraps=herdr.read_conversation) as read):
            self.assertEqual(stop_resume.stop(identity), stop_resume.Stopped(identity, 123))
        self.assertEqual(read.call_args_list, [call(identity, ""), call(identity, "codex")])

    def test_launch_read_error_reports_once_and_reads_both_runtimes(self) -> None:
        identity = self.entry["session_id"]
        with (patch.object(pane_record, "publication_for_session", side_effect=OSError("record unreadable")),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()) as read,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.stop(identity), stop_resume.NotRunning(identity))
        read.assert_called_once_with(identity, "")
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn("record unreadable", errors.getvalue())

    def test_unusable_shutdown_values_send_no_signal_or_start(self) -> None:
        config = self.root / "config"
        for key in ("stop_grace_seconds", "kill_grace_seconds", "start_seconds", "stay_seconds"):
            values = {name: "1" for name in ("stop_grace_seconds", "kill_grace_seconds", "start_seconds", "stay_seconds")}
            values[key] = "0"
            atomic_file.write_text_atomic(config / "shutdown.conf", "\n".join(f"# range: 5e-324..\n{name}={value}" for name, value in values.items()))
            with (self.subTest(key=key), patch.dict(os.environ, {"CONF_DIR": str(config)}),
                  patch.object(stop_resume, "_signal_process") as send,
                  patch.object(stop_resume, "_start_session") as start):
                if key.endswith("_grace_seconds"):
                    result = stop_resume.stop(self.entry["session_id"])
                else:
                    result = stop_resume.resume(self.entry["session_id"])
            self.assertIsInstance(result, (stop_resume.StopFailed, stop_resume.ResumeFailed))
            self.assertIn(key, str(result))
            self.assertIn(str(config / "shutdown.conf"), str(result))
            send.assert_not_called()
            start.assert_not_called()

    def test_tab_lookup_keeps_the_conversation_tab_when_staff_is_unreadable(self) -> None:
        identity = self.entry["session_id"]
        for error in (OSError("staff unreadable"), ValueError("staff invalid")):
            with (self.subTest(error=error),
                  patch.object(staff, "initial_snapshot", side_effect=error),
                  redirect_stderr(io.StringIO()) as output):
                tab = stop_resume._tab_of(identity)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(tab, herdr.TabSession("w1:p2", "alpha", "w1", identity))
            self.assertEqual(output.getvalue().splitlines(), [f"launch names: staff is unavailable: {error}; saved names retained"])

        with self.subTest(staff="unrelated removed member"):
            record = staff.StaffSnapshot(())
            observed = self.entry.copy()
            observed.update(pane_id="w1:p9", staff_id="retired-member")
            unrelated = pane_launch.retained_launch(observed, record)
            pane_launch.save(pane_record.record_path("agents"), {"w1:p2": self.entry, "w1:p9": unrelated}, record=record)
            self.client.rows.append({"pane_id": "w1:p9", "terminal_id": "retired-terminal", "label": "unrelated",
                                    "workspace_id": "w1", "agent_session": {"kind": "none"}})
            with patch.object(staff, "initial_snapshot", return_value=record):
                tab = stop_resume._tab_of(identity)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(tab, herdr.TabSession("w1:p2", "alpha", "w1", identity))

        with self.subTest(binding="newer retained shell"):
            row = staff.StaffRow(staff.StaffId(identity), "unit", "alpha", staff.STAFF_ROOT,
                current_session=staff.StaffId(identity),
                worktree=staff.PresentWorktree(remote.local_machine(), self.root),
                unit_type=staff.UnitDetails("direct"),
                home=staff.SessionHome(self.root / ".claude3"))
            record = staff.StaffSnapshot((row,))
            old = self.entry.copy()
            old["written_at"] = "2026-01-01T00:00:00+00:00"
            newer = old.copy()
            newer.update(pane_id="w1:p4", written_at="2026-02-01T00:00:00+00:00")
            self.client.rows.append({**self.client.rows[0], "pane_id": "w1:p4", "tab_id": "w1:t10",
                                     "terminal_id": "newer-terminal"})
            pane_record.save("agents", {"w1:p2": old, "w1:p4": newer}, record=record)
            with (patch.object(staff, "initial_snapshot", return_value=record),
                  patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start,
                  patch.object(stop_resume, "_watch_resume")):
                result = stop_resume.resume(row.name)
            self.assertIsInstance(result, stop_resume.ClaudeUp)
            assert isinstance(result, stop_resume.ClaudeUp)
            self.assertEqual(result.pane_id, "w1:p4")
            self.assertEqual(start.call_count, 1)
            self.assertEqual(cast(herdr.TabSession, start.call_args.args[0]).pane_id, "w1:p4")
            self.assertEqual(set(pane_record.read("agents")), {"w1:p2", "w1:p4"})

    def test_up_lines_name_the_agent_from_the_account(self) -> None:
        for label, agent in (("codex1", "Codex"), ("claude1", "Claude")):
            with self.subTest(account=label):
                started = stop_results.ClaudeUp("worker", "w1:p2", label, elapsed_seconds=2.5)
                running = stop_results.ClaudeUp("worker", "w1:p2", label,
                                              start_state=ClaudeStartState.ALREADY_RUNNING)
                self.assertEqual(stop_results.claude_up_line(started),
                                 f"worker: {agent} is up on {label} in w1:p2 (2.5 s)")
                self.assertEqual(stop_results.claude_up_line(running),
                                 f"worker: unchanged; {agent} runs on {label} in w1:p2")

        for state, text in ((ClaudeStartState.ALREADY_RUNNING, "unchanged; Claude runs on claude3"),
                            (ClaudeStartState.STARTED, "Claude is up on claude3 (2.5 s)")):
            with self.subTest(pane="", state=state):
                result = stop_results.ClaudeUp("worker", "", "claude3", elapsed_seconds=2.5, start_state=state)
                self.assertEqual(stop_results.claude_up_line(result), f"worker: {text}")


    def test_unnumbered_accounts_name_no_agent_in_either_result_state(self) -> None:
        for label in ("default", "unknown account", "~/.codex"):
            for state, text in ((ClaudeStartState.STARTED, f"up on {label} in w1:p2 (2.5 s)"),
                                (ClaudeStartState.ALREADY_RUNNING, f"unchanged; runs on {label} in w1:p2")):
                with self.subTest(account=label, state=state):
                    result = stop_results.ClaudeUp("worker", "w1:p2", label, elapsed_seconds=2.5, start_state=state)
                    self.assertEqual(stop_results.claude_up_line(result), f"worker: {text}")

    def test_resume_uses_the_group_account_unless_the_target_is_explicit(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        for group in role_map.CLAUDE_GROUPS:
            self.select_launch_account(group, "claude4")
        for kind in ("unit", "showrunner", "producer", "missing"):
            for target in (None, "claude3"):
                with self.subTest(kind=kind, target=target):
                    pane_record.save("agents", {self.entry["pane_id"]: self.entry})
                    row = staff.StaffRow(identity, "producer" if kind == "missing" else kind, "alpha",
                                         staff.STAFF_ROOT, current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit())
                    expected = target or "claude4"
                    rows = () if kind == "missing" else (row,)
                    with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)),
                          patch.object(accounts, "role_account", return_value=accounts.NamedAccount(
                              "claude4", self.root / ".claude4")) as selection,
                          patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start):
                        result = stop_resume.resume(str(identity), to=target)
                    self.assertIsInstance(result, stop_resume.ClaudeUp)
                    assert isinstance(result, stop_resume.ClaudeUp)
                    self.assertEqual(result.account, expected)
                    self.assertEqual(start.call_args.args[2], expected)
                    entry = cast(pane_record.PaneLaunch, start.call_args.args[1])
                    self.assertEqual(entry["environment"]["CLAUDE_CONFIG_DIR"], str(self.root / f".{expected}"))
                    if kind == "missing":
                        self.assertEqual(str(cast(staff.SessionHome, pane_launch.config_home(entry)).path), str(self.root / f".{expected}"))
                    else:
                        self.assertNotIn("config_dir", entry)
                    if target is None and kind == "missing":
                        selection.assert_called_once_with("unit")
                    else:
                        selection.assert_not_called()

    def test_resume_without_a_staff_row_on_the_same_account_reports_no_move(self) -> None:
        result = stop_resume.resume(self.entry["session_id"], why="maintenance")
        self.assertEqual(result, stop_resume.ClaudeUp(self.entry["session_id"], "w1:p2", "claude3"))
        self.assertEqual(len(self.client.prompts), 1)
        text = self.client.prompts[0][1].text
        self.assertIn("You were stopped and resumed because maintenance.", text)
        self.assertNotIn("You were moved", text)
        self.start.assert_called_once()

    def saved_codex_name(self, name: str = "saved-worker") -> str:
        identity = "019b3a40-4250-7000-8000-000000000103"
        home = self.root / ".codex2"
        atomic_file.write_text_atomic(home / "session_index.jsonl", json.dumps({
            "id": identity, "thread_name": name, "updated_at": "2026-11-06T00:00:00Z"}) + "\n")
        atomic_file.write_text_atomic(home / "sessions" / f"rollout-{identity}.jsonl", json.dumps({
            "type": "session_meta", "payload": {"id": identity, "cwd": str(self.root / "project")}}) + "\n")
        for label in ("codex1", "codex2"):
            with closing(sqlite3.connect(":memory:")) as database:
                _ = database.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
                if label == "codex2":
                    _ = database.execute("INSERT INTO threads VALUES (?)", (identity,))
                database.commit()
                atomic_file.write_bytes_atomic(self.root / f".{label}" / "state_5.sqlite", database.serialize())
        pane_record.save("agents", {})
        self.client.rows.clear()
        return identity

    def test_resume_rejects_codex_names_with_duplicate_or_distinct_index_entries(self) -> None:
        identity = self.saved_codex_name()
        path = self.root / ".codex2/session_index.jsonl"
        first = path.read_text()

        def resume_selected(target: str, **_: object) -> stop_resume.ResumeResult:
            return (stop_resume.ClaudeUp(identity, "pane", "codex1") if target == identity
                    else stop_resume.SessionNotFound(target))

        for content in (first, first + first,
                first + json.dumps({"id": "another-id", "thread_name": "saved-worker"}) + "\n",
                first + json.dumps({"id": fixture_runtime_id("another-thread"), "thread_name": "saved-worker"}) + "\n"):
            with self.subTest(content=content):
                atomic_file.write_text_atomic(path, content)
                with (patch.dict(os.environ, {"CODEX_HOME": str(path.parent)}),
                      patch.object(stop_resume, "_resume_once", side_effect=resume_selected) as once,
                      patch.object(herdr, "launch_prepared_agent") as launch):
                    result = stop_resume.resume("saved-worker")
                    self.assertEqual(result,
                                     stop_resume.ResumeFailed("saved-worker", "unknown name"))
                    self.assertIsInstance(result, stop_resume.ResumeFailed)
                    assert isinstance(result, stop_resume.ResumeFailed)
                    self.assertEqual(result.reason, "unknown name")
                    self.assertNotIn(identity, result.reason)
                    self.assertNotIn("another-id", result.reason)
                    once.assert_called_once()
                    self.assertEqual(once.call_args.args[0], "saved-worker")
                    self.assertEqual(stop_resume.resume("SAVED-WORKER"), stop_resume.ResumeFailed("SAVED-WORKER", "unknown name"))
                launch.assert_not_called()
                self.start.assert_not_called()
                self.assertNotIn(identity, self.launched)

    def test_raw_codex_id_wins_over_another_threads_name(self) -> None:
        identity = self.saved_codex_name()
        path = self.root / ".codex2/session_index.jsonl"
        write = json.dumps({"id": "another-id", "thread_name": identity}) + "\n"
        atomic_file.write_text_atomic(path, path.read_text() + write)
        with (patch.dict(os.environ, {"CODEX_HOME": str(path.parent)}),
              patch.object(stop_resume, "_resume_once", return_value=stop_resume.SessionNotFound(identity)) as once):
            _ = stop_resume.resume(identity)
        self.assertEqual(once.call_args.args[0], identity)

    def test_claude_uuid_is_not_replaced_by_a_codex_thread_name(self) -> None:
        identity = self.entry["session_id"]
        other = self.saved_codex_name(identity)
        self.assertNotEqual(identity, other)
        with (patch.dict(os.environ, {"CODEX_HOME": str(self.root / ".codex2")}),
              patch.object(stop_resume, "_resume_once", return_value=stop_resume.SessionNotFound(identity)) as once):
            _ = stop_resume.resume(identity)
        self.assertEqual(once.call_args.args[0], identity)
        with patch.object(agent_accounts, "codex_home", side_effect=AssertionError("an id needs no index")):
            self.assertEqual(stop_resume._codex_name_ids(identity), [identity])  # pyright: ignore[reportPrivateUsage]

    def test_uuid_does_not_match_another_conversations_pane_label(self) -> None:
        identity = self.entry["session_id"]
        pane_record.save("agents", {})
        self.client.rows[0].update(label=identity, agent_session={"kind": "id", "value": "another-conversation"})
        tab = stop_resume._tab_of(identity, names=LaunchNames(staff.StaffSnapshot(())))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(tab, stop_resume.SessionNotFound(identity))

    def resume_codex_staff(self, observed: herdr.LiveConversation | herdr.UnknownConversation,
                           outcome: herdr.PromptSubmissionNotRequired | herdr.PromptNotSubmitted = NO_PROMPT_SUBMISSION,
                           ) -> tuple[stop_resume.ResumeResult, Mock, Mock, Mock, str]:
        identity = self.entry["session_id"]
        _ = write_registry(self.root / "configuration/models.conf", {
            'roles': {'producer': 'codex:gpt-test:high'},
        }, update=True)
        row = staff.StaffRow(staff.StaffId("codex-holder"), "producer", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity), home=staff.SessionHome(self.root / ".codex2"))
        self.entry["kind"] = "codex"
        self.entry["config_dir"] = str(self.root / ".codex2")
        self.entry["environment"] = {"CODEX_HOME": str(cast(staff.SessionHome, pane_launch.config_home(self.entry)).path)}
        pane_record.save("agents", {"w1:p2": self.entry})
        def record_home(identity: staff.StaffId, home: staff.SessionHome) -> staff.StaffRow:
            nonlocal row
            self.assertEqual(identity, row.id)
            row = replace(row, home=home)
            return row
        with (patch.object(staff, "initial_snapshot", side_effect=lambda: staff.StaffSnapshot((row,))),
              patch.object(staff, "snapshot", side_effect=lambda: staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", side_effect=lambda: staff.StaffSnapshot((row,))),
              patch.object(staff, "set_home", side_effect=record_home),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount(
                  "codex1", self.root / ".codex1")),
              patch.object(agent_accounts, "codex_home_role_label", return_value="codex7") as source_label,
              patch.object(herdr, "read_conversation", side_effect=[herdr.StoppedConversation(), observed]),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(self.root / ".codex1")),
              patch.object(accounts, "codex_home_label", return_value="codex1"),
              patch.object(herdr, "prepare_session_environment", return_value=herdr.PreparedAgentEnvironment(
                  self.root, {"CODEX_HOME": str(self.root / ".codex1")})),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched("w1:p2", outcome)) as launch,
              patch.object(self.client, "prompt") as prompt,
              redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.resume("alpha", to="codex1")
        return result, launch, prompt, source_label, errors.getvalue()

    def test_an_unconfirmed_codex_resume_passes_the_start_limit_to_the_stop_record(self) -> None:
        with patch.object(limit_stops, "record_spent") as spent:
            result, _launch, prompt, _label, _errors = self.resume_codex_staff(
                herdr.LiveConversation("codex", (456,)), herdr.PromptNotSubmitted("start not confirmed"))
        self.assertNotIsInstance(result, stop_resume.ClaudeUp)
        prompt.assert_not_called()
        (limit, value, allowed, elapsed, work), = [cast(tuple[object, ...], stop.args) for stop in spent.call_args_list]
        self.assertEqual((limit, value, allowed, work), (limit_stops.ConfigLimit("shutdown", "start_seconds"), 20.0, 20.0,
                         f"resume of Codex session {self.entry['session_id']}: start not confirmed"))
        self.assertGreaterEqual(cast(float, elapsed), 0)

    def test_codex_staff_resume_uses_native_prompt_delivery(self) -> None:
        result, launch, prompt, _label, _errors = self.resume_codex_staff(herdr.LiveConversation("codex", (456,)))
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIsInstance(cast(object, launch.call_args.args[5]), herdr.NoOpeningPrompt)
        prompt.assert_called_once()
        self.assertEqual(prompt.call_args.kwargs["target"], self.entry["session_id"])

    def test_codex_resume_message_uses_the_source_login_label(self) -> None:
        _result, _launch, prompt, label, _errors = self.resume_codex_staff(herdr.LiveConversation("codex", (456,)))
        label.assert_called_once_with(self.root / ".codex2")
        self.assertIn("codex7", cast(str, prompt.call_args.args[1]))

    def test_codex_resume_observes_the_started_process_generation(self) -> None:
        _result, _launch, _prompt, _label, errors = self.resume_codex_staff(herdr.LiveConversation("codex", (456,)))
        self.detach.assert_called_once()
        arguments = cast(list[str], self.detach.call_args.args[0])
        self.assertEqual(arguments[arguments.index("--pid") + 1], "456")
        self.assertEqual(arguments[arguments.index("--generation") + 1], "generation-1")
        self.assertEqual(errors, "")

    def test_codex_resume_reports_one_anomaly_when_the_started_pid_is_unreadable(self) -> None:
        result, _launch, _prompt, _label, errors = self.resume_codex_staff(herdr.UnknownConversation("pid unreadable"))
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.detach.assert_not_called()
        self.assertEqual(len(errors.splitlines()), 2)
        self.assertIn("anomaly: pid unreadable; not blocking", errors)
        self.assertIn("observer anomaly:", errors)

    def test_resume_codex_id_uses_the_workers_account_and_the_rollout_folder(self) -> None:
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                identity = self.saved_codex_name()
                source = self.root / ".codex2"
                if compressed:
                    _ = compressed_copy(source / "sessions" / f"rollout-{identity}.jsonl")
                for target in (None, "codex3"):
                    expected = target or "codex1"
                    with (self.subTest(target=target), patch.dict(os.environ, {"CODEX_HOME": str(source)}),
                          patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount(
                              "codex1", self.root / ".codex1")) as role,
                          patch.object(self.client, "open_tab", return_value="w1:p2"),
                          patch.object(self.client, "prompt") as prompt,
                          patch.object(self.client, "tab_sessions", return_value=[herdr.TabSession("w1:p2", "saved-worker", "w1", "")]),
                          patch.object(herdr, "prepare_session_environment", return_value=herdr.PreparedAgentEnvironment(
                              self.root / "project", {"CODEX_HOME": str(self.root / f".{expected}")})) as prepare,
                          patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                              "w1:p2", herdr.PromptSubmissionNotRequired())) as launch):
                        result = stop_resume.resume(identity, to=target)
                        self.assertIsInstance(result, stop_resume.ClaudeUp)
                        assert isinstance(result, stop_resume.ClaudeUp)
                        self.assertEqual((result.session_id, result.account), (identity, expected))
                        self.assertEqual(prepare.call_args.args[1], str(self.root / "project"))
                        self.assertEqual(prepare.call_args.args[2]["CODEX_HOME"], str(self.root / f".{expected}"))
                        self.assertEqual(launch.call_args.args[3], "codex")
                        self.assertIsInstance(cast(object, launch.call_args.args[5]), herdr.NoOpeningPrompt)
                        prompt.assert_not_called()
                        self.assertEqual(launch.call_args.args[4][-2:], ["resume", identity])
                        if target is None:
                            role.assert_called_once_with("workers")
                        else:
                            role.assert_not_called()

    def test_unknown_codex_process_does_not_block_a_stopped_thread_without_a_pane(self) -> None:
        identity = self.saved_codex_name()
        unknown = herdr.CodexConversations({}, ("other-session (Codex thread unknown)",))
        with (patch.dict(os.environ, {"CODEX_HOME": str(self.root / ".codex2")}),
              patch.object(herdr, "codex_conversations", side_effect=[unknown, herdr.CodexConversations({identity: (456,)}, ())]),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", self.root / ".codex1")),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(self.root / ".codex1")),
              patch.object(accounts, "codex_home_label", return_value="codex1"),
              patch.object(self.client, "open_tab", return_value="w1:p2") as opened,
              patch.object(self.client, "tab_sessions", return_value=[herdr.TabSession("w1:p2", "saved-worker", "w1", "")]),
              patch.object(herdr, "prepare_session_environment", return_value=herdr.PreparedAgentEnvironment(
                  self.root / "project", {"CODEX_HOME": str(self.root / ".codex1")})),
              patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                  "w1:p2", herdr.PromptSubmissionNotRequired())) as launch,
              redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.resume(identity)
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual(result.start_state, ClaudeStartState.STARTED)
        opened.assert_called_once()
        launch.assert_called_once()
        self.assertEqual(sum(line.startswith("anomaly:") for line in errors.getvalue().splitlines()), 1)
        self.assertIn("other-session (Codex thread unknown)", errors.getvalue())
        self.assertIn("not blocking", errors.getvalue())

    def test_unknown_codex_thread_in_a_running_pane_does_not_start_again(self) -> None:
        identity = self.saved_codex_name()
        labels: tuple[dict[str, str | None], ...] = ({"label": "saved-worker"}, {}, {"label": None})
        for label in labels:
            with self.subTest(label=label):
                self.client.rows[:] = [{"pane_id": "w1:p2", "workspace_id": "w1",
                                        "terminal_id": "worker-terminal", "session_id": identity, **label}]
                with (patch.dict(os.environ, {"CODEX_HOME": str(self.root / ".codex2")}),
                      patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations(
                          {}, ("other-session (Codex thread unknown)",))),
                      patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("codex",))) as activity,
                      patch.object(self.client, "open_tab") as opened,
                      patch.object(herdr, "launch_prepared_agent") as launch,
                      redirect_stderr(io.StringIO()) as errors):
                    result = stop_resume.resume(identity, to="codex1")
                assert isinstance(result, stop_resume.ResumeFailed)
                self.assertEqual((result.session_id, result.reason), (identity,
                    "pane w1:p2: cannot prove the reported Codex owner"))
                activity.assert_not_called()
                opened.assert_not_called()
                launch.assert_not_called()
                self.detach.assert_not_called()
                self.assertEqual(sum(line.startswith("anomaly:") for line in errors.getvalue().splitlines()), 1)
                self.assertIn("other-session (Codex thread unknown)", errors.getvalue())

    def test_unknown_codex_resume_requires_the_proved_pane_conversation(self) -> None:
        identity = self.saved_codex_name()
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p2", "workspace_id": "w1", "session_id": identity}
        unknown = herdr.UnknownConversation("fixture conversation is unknown")
        with (codex_foreground_cases(self.root) as cases,
              patch.object(herdr, "read_conversation", return_value=unknown),
              patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              patch.object(self.client, "panes", return_value=[pane]),
              patch.object(self.client, "result") as report,
              patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.PaneSessionReport(identity), "1", {})),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(self.root / ".codex2")),
              patch.object(accounts, "codex_home_label", return_value="codex2"),
              redirect_stderr(io.StringIO())):
            for case in cases:
                with self.subTest(case=case.name):
                    report.return_value = {"process_info": case.info}
                    result = stop_resume.running_on_account(identity, "w1:p2", kind="codex")
                    if case.owner_proved:
                        assert isinstance(result, stop_resume.ClaudeUp)
                        self.assertEqual((result.session_id, result.pid, result.account), (identity, 456, "codex2"))
                    else:
                        self.assertIsInstance(result, stop_resume.ResumeFailed)

    def test_resume_of_a_running_codex_id_keeps_its_current_account(self) -> None:
        identity = self.saved_codex_name()
        with (patch.dict(os.environ, {"CODEX_HOME": str(self.root / ".codex2")}),
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({identity: (456,)}, ())),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(self.root / ".codex2")),
              patch.object(accounts, "codex_home_label", return_value="codex2"),
              patch.object(herdr, "launch_prepared_agent") as launch):
            result = stop_resume.resume(identity, to="codex1")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual(result.start_state, ClaudeStartState.ALREADY_RUNNING)
        self.assertEqual(result.account, "codex2")
        launch.assert_not_called()

    def test_closed_showrunner_uses_its_role_account_before_its_first_launch(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "showrunner", "alpha", staff.STAFF_ROOT, current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        self.client.rows.clear()
        self.select_launch_account("showrunners", "claude4")
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "open_tab", return_value="w1:p3"),
              patch.object(self.client, "tab_sessions", return_value=[herdr.TabSession("w1:p3", "alpha", "w1", "")]),
              patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start):
            result = stop_resume.resume("alpha")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(start.call_args.args[1]["environment"]["CLAUDE_CONFIG_DIR"], str(self.root / ".claude4"))

    def test_closed_row_resumes_in_its_own_pane_or_refuses_with_no_new_tab(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "showrunner", "alpha", staff.STAFF_ROOT, current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        refusal = herdr.OwnPaneNotAtShell("alpha", identity, "w1:p3", 30)
        cases: tuple[herdr.ExistingPane | herdr.OwnPaneNotAtShell, ...] = (herdr.ExistingPane("w1:p3", "own-terminal"), refusal)
        for own in cases:
            with self.subTest(own=type(own).__name__):
                self.client.rows.clear()
                with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch.object(self.client, "saved_row_tab", side_effect=[own]) as saved,
                      patch.object(self.client, "open_tab") as opened,
                      patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start):
                    result = stop_resume.resume("alpha")
                saved.assert_called_once()
                opened.assert_not_called()
                if isinstance(own, herdr.ExistingPane):
                    self.assertIsInstance(result, stop_resume.ClaudeUp)
                    self.assertEqual(cast(herdr.TabSession, start.call_args.args[0]).pane_id, "w1:p3")
                else:
                    self.assertEqual(result, stop_resume.ResumeFailed(identity, str(refusal)))
                    start.assert_not_called()

    def test_moved_showrunner_resumes_only_its_worker_children_with_native_dispatch_ids(self) -> None:
        fixture = StaffTestCase()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        pane_record.write("agents", self.entry)
        _ = fixture.fixture_git(fixture.root, "init", "-q")
        doc = fixture.root / "production.md"
        atomic_file.write_text_atomic(doc, f"# Production\n\n- **Merge branch:** `merge`\n")
        owner = fixture_member("showrunner", name="owner", runtime_id=self.entry["session_id"],
                               doc=staff.LiveDoc(remote.local_machine(), doc))
        _ = staff.set_home(owner.id, staff.SessionHome(self.root / ".claude3"))
        unit = fixture_member("unit", name="unit", parent=owner.id)
        foreign = fixture_worker("foreign", unit.id)
        codex = fixture_worker("codex-own", owner.id, backend=staff.CodexBackend(fixture.root / "codex"))
        claude = fixture_worker("claude-own", owner.id)
        runs = fixture.root / "runs"
        run = runs / "unit-run"
        run.mkdir(parents=True)
        for child in (codex, claude):
            agents_log.append(child.current_session, "impl", None, datetime.now(timezone.utc))
        fixture.write_json(run / "progress_history_state.json", {
            "owner_staff_id": owner.id, "pass": {child.name: {
                "worker_id": child.id, "status": "active", "instance_id": f"dispatch-{child.name}",
                "launcher_command": ["assign.sh", "--to", child.name],
            } for child in (codex, claude, foreign)}})
        for child in (codex, claude):
            backend = staff.backend(child)
            assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
            text = f"End your final reply with DONE dispatch-{child.name}."
            event = ({"type": "user", "message": {"role": "user", "content": text}}
                     if isinstance(backend, staff.ClaudeBackend) else
                     {"type": "response_item", "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": text}]}})
            atomic_file.write_text_atomic(worker_admission.transcript_source(child, backend), json.dumps(event) + "\n")
        with (patch("scripts.lib.unit_runs.run_roots", return_value=(runs,)),
              patch.object(unit_runs, "held", return_value=[str(run)]),
              patch.dict(os.environ, {"UNIT_RUN_DIR": str(run)}),
              patch.object(staff, "initial_snapshot", return_value=staff.local_snapshot()),
              patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start):
            _ = staff.set_run(owner.id, staff.OpenRun(run))
            self.assertEqual(unit_runs.director(run), owner.current_session)
            result = stop_resume.resume(owner.current_session, why="account move", to="claude4")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        message = cast(str, start.call_args.args[3])
        self.assertNotIn(f"Worker {foreign.id}:", message)
        self.assertNotIn(f"dispatch-{foreign.name}", message)
        for child in (codex, claude):
            self.assertEqual(message.count(f"Worker {child.id}: busy dispatch dispatch-{child.name}."), 1)
        self.assertIn("moved from claude3 to claude4", message)
        self.assertNotIn("assign.sh --to", message)

    def test_resume_without_a_pane_record_starts_the_staff_row(self) -> None:
        for label in ("codex1", "codex2"):
            home = self.root / f".{label}"
            home.mkdir(exist_ok=True)
            login = label + "@example.invalid"
            write_codex_auth(home, login)
            atomic_file.write_text_atomic(self.root / "notes" / f"{label}.md", f"---\nlogin: {login}\n---\n")
        recorded_identity = self.entry["session_id"]
        cases: tuple[tuple[staff.Kind, str, str, str, str], ...] = (
            ("unit", "alpha", "claude", "claude3", recorded_identity),
            ("producer", "own-codex", "codex", "codex1", recorded_identity),
            ("producer", "alpha", "claude", "claude3", fixture_runtime_id("producer-without-claude-history")),
            ("producer", "own-codex", "codex", "codex1", fixture_runtime_id("producer-without-codex-history")))
        pane_record.save("agents", {})
        for row_kind, name, family, selected, identity in cases:
            set_producer_profile("codex:gpt-test:high" if family == "codex" else "claude:opus:max")
            launch_configuration = models_registry.launch_snapshot()
            if family == "codex" and identity == recorded_identity:
                fixture_launch_transcript(self.root, {**self.entry, "kind": "codex",
                    "config_dir": str(self.root / ".codex1")}, staff.StaffSnapshot(()))
            row = staff.StaffRow(staff.StaffId("fixed-row"), row_kind, name, staff.StaffRoot(),
                                 current_session=staff.StaffId(identity),
                                 unit_type=staff.UnitDetails("direct") if row_kind == "unit" else staff.NotUnit())
            record = staff.StaffSnapshot((row,))
            for target in (None, "codex2" if family == "codex" else "claude4"):
                for panes in (self.client.rows, []):
                    expected = target or selected
                    started = False

                    def start_staff(member: staff.StaffRow, membership: staff.StaffSnapshot, client: herdr.Herdr,
                                    *, target_account: str | accounts.AccountSelection,
                                    configuration: models_registry.LaunchModelConfiguration | None = None) -> str:
                        nonlocal started
                        self.assertEqual((member, membership, client, target_account),
                                         (row, record, self.client, target or ""))
                        self.assertEqual(configuration, launch_configuration if row_kind == "producer" else None)
                        started = True
                        return "w1:p2"

                    def claude_live(reference: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                        self.assertEqual(reference, identity)
                        return sessions.LiveSessionProcess(456) if family == "claude" and started else sessions.SessionNotLive()

                    def codex_live(reference: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
                        if identity != recorded_identity and not kind:
                            self.assertEqual(reference, identity)
                            self.assertFalse(started)
                            return herdr.StoppedConversation()
                        self.assertEqual((reference, kind), (identity, "codex"))
                        return herdr.LiveConversation("codex", (456,)) if started else herdr.StoppedConversation()

                    with (self.subTest(family=family, target=target, panes=bool(panes), transcript=identity == recorded_identity),
                          patch.object(staff, "initial_snapshot", return_value=record),
                          patch.object(self.client, "rows", panes),
                          patch.object(restart, "start_row", side_effect=start_staff) as start,
                          patch.object(sessions, "session_liveness", side_effect=claude_live),
                          patch.object(herdr, "read_conversation", side_effect=codex_live),
                          patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(
                              self.root / f".{expected}")),
                          patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(
                              self.root / f".{expected}"))):
                        result = stop_resume.resume(str(row.id), to=target)
                        self.assertEqual(result, stop_resume.ClaudeUp(identity, "w1:p2", expected))
                        assert isinstance(result, stop_resume.ClaudeUp)
                        self.assertEqual(result.start_state, ClaudeStartState.STARTED)
                        if row_kind == "producer":
                            start.assert_called_once_with(row, record, self.client, target_account=target or "",
                                                          configuration=launch_configuration)
                        else:
                            start.assert_called_once_with(row, record, self.client, target_account=target or "")

    def test_resume_without_a_staff_row_or_pane_record_finds_no_session(self) -> None:
        identity = self.entry["session_id"]
        pane_record.save("agents", {})
        result = stop_resume._resume_once(identity, why="test", names=LaunchNames(staff.StaffSnapshot(())))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(result, stop_resume.SessionNotFound(identity))

    def test_kept_worker_resume_starts_only_the_director(self) -> None:
        from scripts.production import worker

        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root),
                             unit_type=staff.UnitDetails("direct"))
        record = staff.StaffSnapshot((row,))
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude3")
        for saved in (True, False):
            with self.subTest(saved=saved):
                if not saved:
                    pane_record.save("agents", {})
                with (patch.object(staff, "initial_snapshot", return_value=record),
                      patch.object(stop_resume, "running_on_account", side_effect=[sessions.SessionNotLive(), up]),
                      patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start_pane,
                      patch.object(stop_resume, "_watch_resume"),
                      patch.object(worker, "resume_workers") as worker_message,
                      patch.object(restart, "start_row", return_value="w1:p2") as start_row,
                      patch.object(shutdown_record, "remove_started") as remove):
                    result = stop_resume.resume(str(row.id), keep_workers=True)
                self.assertEqual(result, up, str(result))
                worker_message.assert_not_called()
                remove.assert_not_called()
                if saved:
                    start_pane.assert_called_once()
                    self.assertEqual(start_pane.call_args.args[3], "")
                    start_row.assert_not_called()
                else:
                    start_pane.assert_not_called()
                    start_row.assert_called_once_with(row, record, self.client, target_account="",
                        worker_scope=restart.WorkerRestartScope.SELECTED_ROWS)

    def test_stopped_paused_director_receives_the_notice_with_or_without_a_saved_pane(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        pause = staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance")
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root),
                             unit_type=staff.UnitDetails("direct"), paused=pause)
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude3")
        for saved in (True, False):
            with self.subTest(saved=saved):
                if not saved:
                    pane_record.save("agents", {})
                with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch.object(stop_resume, "running_on_account", side_effect=[sessions.SessionNotLive(), up]),
                      patch.object(stop_resume, "_start_session", return_value=sessions.LiveSessionProcess(456)) as start,
                      patch.object(restart, "start_row", return_value="w1:p2") as restore,
                      patch.object(stop_resume, "_watch_resume"),
                      patch.object(shutdown_record, "remove_started") as remove,
                      patch.object(worker_panes, "observe", return_value=())):
                    result = stop_resume.resume(str(row.id), why="a terminal restart")
                self.assertIsInstance(result, stop_resume.ClaudeUp, str(result))
                if saved:
                    self.assertEqual(result, up)
                    start.assert_called_once()
                    restore.assert_not_called()
                    message = cast(str, start.call_args.args[3])
                else:
                    start.assert_not_called()
                    restore.assert_called_once()
                    message = cast(herdr.OpeningPrompt, restore.call_args.kwargs["opening"]).text
                self.assertIn("You were stopped and resumed because a terminal restart.", message)
                self.assertIn("You are paused: maintenance.", message)
                self.assertNotIn("Continue where you stopped", message)
                remove.assert_not_called()

    def test_admitted_pane_run_with_no_start_fails_after_one_attempt(self) -> None:
        with patch.object(self.client, "run", self.start), patch.object(limit_stops, "record") as stop:
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertEqual(result, stop_resume.ResumeFailed("019b3a40-4250-7000-8000-000000000102", "never started"))
        stop.assert_called_once_with(limit_stops.ConfigLimit("shutdown", "start_seconds"), 20.0,
                                     "resume of session 019b3a40-4250-7000-8000-000000000102: never started")
        self.assertEqual(self.start.call_args_list, [
            call("pane", "send-keys", "w1:p2", "ctrl+g"),
            call("pane", "run", "w1:p2", ANY),
        ])
        self.assertEqual(self.clock.elapsed, 20.0)
        _, script = shlex.split(cast(str, self.start.call_args.args[3]))
        Path(script).unlink()

    def test_batch_without_a_tab_reaches_the_shared_restore(self) -> None:
        up = stop_resume.ClaudeUp("saved", "new-pane", "claude4")
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning("saved")),
              patch.object(stop_resume, "resume", return_value=up) as resumed):
            results = stop_resume.move_sessions(["saved"], "claude4", why="limit")
        self.assertEqual(results, [up])
        resumed.assert_called_once_with("saved", why="limit", to="claude4", client=self.client)


    def test_stale_launch_metadata_does_not_prevent_resume(self) -> None:
        identity = self.entry["session_id"]
        self.entry.update(session_id="sid-other", flags_read=False, ended=True)
        pane_record.write("agents", self.entry)
        tab = herdr.TabSession("w1:p2", "alpha", "w1", identity)
        with (patch.object(stop_resume, "_tab_of", return_value=tab), redirect_stderr(io.StringIO()) as output):
            result = stop_resume.resume(identity)
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIn("launch record anomaly:", output.getvalue())
        self.start.assert_called_once()
        self.assertIn(identity, self.launched)


    def test_failed_stop_bookkeeping_reports_an_anomaly_and_keeps_the_stopped_result(self) -> None:
        result = stop_resume.Stopped(self.entry["session_id"], 123)
        with (patch.object(stop_resume, "_stop", return_value=result),
              patch.object(pane_record, "end", side_effect=OSError("fixture write failed")),
              redirect_stderr(io.StringIO()) as output):
            self.assertEqual(stop_resume.stop("alpha"), result)
        self.assertEqual(output.getvalue().splitlines(),
                         [f"{result.session_id}: stop note anomaly: fixture write failed"])


    def test_staff_home_changes_only_after_the_target_pane_starts(self) -> None:
        row = staff.ensure("producer", name="TEST-account-home", runtime_id=self.entry["session_id"],
            worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        self.tab_titles["w1:t9"] = row.name
        row = pane_launch.staff_admitted(row)
        running_home = self.root / ".claude3"
        target_home = self.root / ".claude4"
        self.assertEqual(row.home, staff.SessionHome(running_home))
        starts: list[str] = []
        launch_configuration = models_registry.launch_snapshot()

        def started(tab: herdr.TabSession, entry: pane_launch.CurrentLaunch, label: str,
                    _message: str, *,
                    configuration: models_registry.LaunchModelConfiguration) -> sessions.LiveSessionProcess:
            self.assertEqual(configuration, launch_configuration)
            current = staff.by_id(row.id)
            assert current is not None
            self.assertEqual(current.home, staff.SessionHome(running_home))
            self.assertNotIn("config_dir", entry)
            self.assertNotIn("config_dir", pane_record.read("agents")[tab.pane_id])
            self.assertEqual(entry["environment"]["CLAUDE_CONFIG_DIR"], str(target_home))
            replacement = pane_record.launch(tab.pane_id, entry["session_id"], entry["cwd"], entry["environment"],
                                            ["claude", *pane_record.resume_arguments(entry)])
            pane_record.write("agents", replacement)
            starts.append(label)
            return sessions.LiveSessionProcess(456)

        with patch.object(stop_resume, "_start_session", side_effect=started):
            result = stop_resume.resume(row.id, to="claude4")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(starts, ["claude4"])
        current = staff.by_id(row.id)
        assert current is not None
        self.assertEqual(current.home, staff.SessionHome(target_home))
        saved = pane_record.read("agents")["w1:p2"]
        self.assertNotIn("config_dir", saved)
        self.assertNotIn("CLAUDE_CONFIG_DIR", saved["environment"])

        running_home = target_home
        target_home = self.root / ".claude3"
        for failed in (True, False):
            with self.subTest(destination="claude3", failed=failed):
                starts.clear()
                before = pane_record.record_path("agents").read_bytes()
                with patch.object(stop_resume, "_start_session",
                                  side_effect=OSError("fixture target start failed") if failed else started):
                    result = stop_resume.resume(row.id, to="claude3")
                current = staff.by_id(row.id)
                assert current is not None
                if failed:
                    self.assertIsInstance(result, stop_resume.ResumeFailed)
                    self.assertEqual(current.home, staff.SessionHome(running_home))
                    self.assertEqual(pane_record.record_path("agents").read_bytes(), before)
                    self.assertEqual(starts, [])
                else:
                    self.assertIsInstance(result, stop_resume.ClaudeUp)
                    self.assertEqual(starts, ["claude3"])
                    self.assertEqual(current.home, staff.SessionHome(target_home))

    def test_account_change_keeps_pane_data_until_the_start_publication(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity), home=staff.SessionHome(self.root / ".claude3"))
        retained = pane_launch.retained_launch(self.entry, staff.StaffSnapshot((row,)))
        pane_record.save("agents", {"w1:p2": retained}, record=staff.StaffSnapshot((row,)))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,)))):
            result = stop_resume.resume("alpha", to="claude4")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        saved = pane_record.read("agents")["w1:p2"]
        self.assertEqual(saved, retained)
        self.assertEqual(saved.get("staff_id"), row.id)
        self.assertNotIn("CLAUDE_CONFIG_DIR", saved["environment"])
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertIn("CLAUDE_CODE_SESSION_ID=" + identity, command)

    def test_own_pane_resume_saves_pane_data_with_the_fixed_staff_reference(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        retained = pane_launch.retained_launch(self.entry, staff.StaffSnapshot((row,)))
        pane_record.save("agents", {"w1:p2": retained}, record=staff.StaffSnapshot((row,)))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(stop_resume, "_exec_in_own_pane", side_effect=SystemExit) as execute):
            with self.assertRaises(SystemExit):
                _ = stop_resume.resume("alpha")
        self.assertEqual(pane_record.read("agents")["w1:p2"], retained)
        launched = cast(pane_launch.CurrentLaunch, execute.call_args.args[1])
        self.assertEqual(launched["session_id"], identity)
        self.assertEqual(launched["environment"]["CLAUDE_CODE_SESSION_ID"], identity)

    def test_resume_after_a_rename_keeps_the_fixed_staff_reference(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "renamed-alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        self.tab_titles["w1:t9"] = row.name
        retained = pane_launch.retained_launch(self.entry, staff.StaffSnapshot((row,)))
        pane_record.save("agents", {"w1:p2": retained}, record=staff.StaffSnapshot((row,)))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(stop_resume, "_exec_in_own_pane", side_effect=SystemExit) as execute):
            with self.assertRaises(SystemExit):
                _ = stop_resume.resume(row.name)
        self.assertEqual(pane_record.read("agents")["w1:p2"].get("staff_id"), row.id)
        execute.assert_called_once()
        launched = cast(pane_launch.CurrentLaunch, execute.call_args.args[1])
        self.assertEqual(launched["session_id"], identity)
        self.assertEqual(launched["name"], row.name)

    def test_failed_account_bookkeeping_reports_an_anomaly_and_resumes(self) -> None:
        with (patch.object(pane_record, "write", side_effect=OSError("fixture")),
              redirect_stderr(io.StringIO()) as output):
            result = stop_resume.resume("alpha", to="claude4")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIn("account record anomaly: fixture", output.getvalue())
        self.start.assert_called_once()


    def test_missing_prompt_confirmation_reports_an_anomaly_and_keeps_the_live_result(self) -> None:
        with (patch.object(self.client, "submit_opening_prompt", return_value=herdr.PromptNotSubmitted("fixture")),
              redirect_stderr(io.StringIO()) as output):
            result = stop_resume.resume("alpha")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIn("prompt anomaly: fixture", output.getvalue())
        self.start.assert_called_once()


    def test_missing_stay_generation_reports_an_anomaly_and_keeps_the_live_result(self) -> None:
        with (patch.object(sessions, "process_start", return_value=None), redirect_stderr(io.StringIO()) as output):
            result = stop_resume.resume("alpha")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIn("observer anomaly: process generation is unavailable", output.getvalue())
        self.start.assert_called_once()
        self.detach.assert_not_called()


    def test_failed_stay_launch_reports_an_anomaly_and_keeps_the_live_result(self) -> None:
        self.detach.side_effect = OSError("fixture")
        with redirect_stderr(io.StringIO()) as output:
            result = stop_resume.resume("alpha")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIn("observer anomaly: fixture", output.getvalue())
        self.start.assert_called_once()


    def test_failed_title_change_reports_an_anomaly_and_resumes(self) -> None:
        with (patch.object(self.client, "retitle", side_effect=herdr_types.HerdrFailure("fixture")),
              redirect_stderr(io.StringIO()) as output):
            result = stop_resume.resume("alpha")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertIn("title anomaly: fixture", output.getvalue())
        self.start.assert_called_once()


    def test_enveloped_resume_launch_paths_need_no_source_record(self) -> None:
        from scripts.lib import script_prompts

        with patch.object(script_prompts, "record", side_effect=AssertionError("recorded resume")):
            result = stop_resume.resume("alpha")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertTrue(self.client.prompts[0][1].text.startswith('<system-reminder source="script">'))


    def test_resume_does_not_type_into_a_pane_with_other_work(self) -> None:
        self.client.process_info["foreground_process_group_id"] = 998043
        pane_result = self.client.result

        def observe(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("pane", "process-info"):
                return {"process_info": self.client.process_info}
            return pane_result(*arguments, deadline=deadline)

        with (patch.object(self.client, "result", side_effect=observe),
              patch.object(time, "monotonic", lambda: self.clock.elapsed)):
            result = stop_resume.resume("alpha")
        self.assertEqual(result, stop_resume.ResumeFailed(
            self.entry["session_id"], "would send keys to a pane with other live work instead of the selected shell"))
        self.assertEqual(self.clock.elapsed, pane_reader.PROGRAM_TIMEOUT_SECONDS)
        self.start.assert_not_called()
        self.assertEqual(self.client.prompts, [])


    def test_resume_names_use_a_fresh_snapshot_under_the_row_lock(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(staff.StaffId("accounts"), "unit", "accounts", staff.StaffRoot(),
                             current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        for reference in (row.name, row.id, identity):
            self.launched.clear()
            self.client.prompts.clear()
            with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))) as read:
                result = stop_resume.resume(reference)
            self.assertIsInstance(result, stop_resume.ClaudeUp)
            self.assertEqual(read.call_count, 2)
            self.assertIn("resumed by name", self.client.prompts[0][1].text)
            self.assertTrue(self.client.prompts[0][1].text.startswith('<system-reminder source="script">'))
            self.assertNotIn("the herdr server restarted", self.client.prompts[0][1].text)

    def test_unknown_ambiguous_and_remote_names_refuse(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(staff.StaffId("accounts"), "unit", "accounts", staff.StaffRoot(),
                             current_session=identity, unit_type=staff.UnitDetails("direct"))
        other = staff.StaffRow(staff.StaffId("other"), "unit", "accounts", staff.StaffRoot(),
                               current_session=staff.StaffId("other-session"), unit_type=staff.UnitDetails("direct"))
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row, other))):
            for reference, text in (("absent", "unknown name"), ("accounts", "ambiguous name")):
                result = stop_resume.resume(reference)
                assert isinstance(result, stop_resume.ResumeFailed)
                self.assertIn(text, result.reason)
                if reference == "accounts":
                    self.assertIn("accounts", result.reason)
                    self.assertIn("other", result.reason)
                else:
                    self.assertEqual(result.reason, "unknown name")
        remote_row = staff.StaffRow(row.id, row.kind, row.name, row.parent,
            current_session=identity, worktree=staff.PresentWorktree("other-machine", self.root), unit_type=row.unit_type)
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((remote_row,))):
            result = stop_resume.resume("accounts")
        self.assertEqual(result, stop_resume.ResumeFailed("accounts", "session is on other-machine"))
        self.start.assert_not_called()
        self.kill.assert_not_called()

    def test_resume_accepts_the_configured_alias_for_the_local_machine(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(staff.StaffId("accounts"), "unit", "accounts", staff.StaffRoot(),
            current_session=identity, worktree=staff.PresentWorktree("mac", self.root),
            unit_type=staff.UnitDetails("direct"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(remote, "local_machine", return_value="Nates-MacBook-Pro-2023"),
              patch.object(remote, "this_machine", return_value="mac")):
            result = stop_resume.resume(str(row.id))
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.start.assert_called_once()

    def test_codex_record_uses_workers_home_without_claude_trust(self) -> None:
        _ = write_registry(self.root / "configuration/models.conf", {
            'roles': {'producer': 'codex:gpt-test:high'},
        }, update=True)
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("saved-codex-owner"), "producer", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        home = self.root / ".codex2"
        workers = self.root / ".codex1"
        self.entry.update(kind="codex", config_dir=str(home), model="")
        self.entry["environment"] = {"CLAUDE_CONFIG_DIR": str(home)}
        pane_record.write("agents", self.entry)
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", workers)) as role,
              patch.object(agent_accounts, "codex_home_role_label", return_value="codex2"),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "trust_claude_launch") as trust,
              patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(stop_resume, "_exec_in_own_pane", side_effect=SystemExit) as execute):
            with self.assertRaises(SystemExit):
                _ = stop_resume.resume("alpha")
        trust.assert_not_called()
        role.assert_not_called()
        entry = cast(pane_launch.CurrentLaunch, execute.call_args.args[1])
        self.assertNotIn("config_dir", entry)
        self.assertEqual(entry["environment"]["CODEX_HOME"], str(workers))

    def test_codex_own_pane_exec_publishes_the_target_home(self) -> None:
        source, target = self.root / ".codex1", self.root / ".codex2"
        write_codex_account(target, self.root / "notes", "codex2")
        self.select_launch_account("workers", "codex2")
        set_producer_profile("codex:gpt-test:high")
        row = fixture_member("producer", name="own-codex", runtime_id=self.entry["session_id"])
        _ = staff.set_home(row.id, staff.SessionHome(source))
        entry = self.entry.copy()
        entry.update(kind="codex", config_dir=str(source), environment={"CODEX_HOME": str(target)})
        tab = herdr.TabSession("w1:p2", row.name, "w1", row.current_session)
        with (patch.object(os, "chdir"), patch.object(os, "execvpe", side_effect=SystemExit)):
            with self.assertRaises(SystemExit):
                stop_resume._exec_in_own_pane(tab, entry, "codex2", "")  # pyright: ignore[reportPrivateUsage]
        current = staff.by_id(row.id)
        assert current is not None
        self.assertEqual(current.home, staff.SessionHome(target))

    def test_codex_own_pane_exec_has_no_prompt_and_uses_workers_home(self) -> None:
        _ = write_registry(self.root / "configuration/models.conf", {
            'roles': {'producer': 'codex:gpt-test:high'},
        }, update=True)
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("saved-codex-owner"), "producer", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        home = self.root / ".codex2"
        workers = self.root / ".codex1"
        self.entry.update(kind="codex", config_dir=str(home), model="")
        self.entry["environment"] = {"CLAUDE_CONFIG_DIR": str(home)}
        pane_record.write("agents", self.entry)
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(accounts, "role_account", return_value=accounts.CodexWorkersAccount("codex1", workers)) as role,
              patch.object(agent_accounts, "codex_home_role_label", return_value="codex2"),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "trust_claude_launch") as trust,
              patch.object(stop_resume, "resume_message", return_value="Continue this conversation.") as message,
              patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(os, "chdir"), patch.object(os, "execvpe", side_effect=SystemExit) as execute):
            with self.assertRaises(SystemExit):
                _ = stop_resume.resume("alpha")
        trust.assert_not_called()
        role.assert_not_called()
        message.assert_called_once()
        arguments = cast(list[str], execute.call_args.args[1])
        self.assertEqual(arguments[arguments.index("resume"):arguments.index("resume") + 2], ["resume", identity])
        self.assertEqual(arguments[arguments.index("--model") + 1], "gpt-test")
        self.assertIn('model_reasoning_effort="high"', arguments)
        self.assertEqual(arguments[0], str(self.root / "bin" / "codex"))
        self.assertEqual(arguments.count("--no-daemon"), 1)
        environment = cast(dict[str, str], execute.call_args.args[2])
        self.assertEqual(environment["CODEX_HOME"], str(workers))
        self.assertNotIn("Continue this conversation.", arguments)
        self.assertNotIn(str(stop_resume.SCRIPTS / "accounts/accounts.py"), arguments)

    def check_paused_codex_resume(self, kind: Literal["unit", "showrunner"], *, old_pin: bool = False,
                                  missing_model: bool = False) -> None:
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        roles = {kind: "claude:opus:high"}
        if not missing_model:
            roles[kind] += ", codex:gpt-test:high"
            if kind == "unit":
                roles["unit.demo/alpha"] = "claude:opus:high, codex:gpt-profile:medium"
        _ = write_registry(self.root / "configuration/models.conf",
                           {"roles": roles, "codex.agents": {"gpt-profile": "medium"}}, update=True)
        identity = self.entry["session_id"]
        source = self.root / ".codex1"
        write_codex_account(self.root / ".codex2", self.root / "notes", "codex2")
        self.select_launch_account("workers", "codex1")
        if kind == "unit":
            row = self.paused_move_unit(source)
        else:
            document = self.root / "production.md"
            _ = document.write_text("# Fixture production\n")
            row = fixture_member("showrunner", name="alpha", runtime_id=identity,
                                 doc=staff.LiveDoc(remote.local_machine(), document))
            _ = staff.set_home(row.id, staff.SessionHome(source))
            row = staff.pause(row.id, "review the change")
        fixture_session(identity, staff.CodexBackend(source))
        self.entry.update(kind="codex", environment={"CODEX_HOME": str(source)})
        self.entry["codex_policy"] = []
        if missing_model:
            self.entry["model"] = "gpt-saved"
        pane_record.write("agents", self.entry)
        if old_pin:
            self.assertTrue(moves.pin_member(row.id, "workers", "codex1", test_member=False,
                                             action=moves.MemberPinAction.ROLLBACK))
            self.assertIsInstance(moves.member_pin(row.id, "workers", test_member=False), note_file.NumberedAccountLabel)
        self.select_launch_account("workers", "codex2")
        with (patch.dict(os.environ, {"HERDR_PANE_ID": self.entry["pane_id"]}),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(unit_lookup, "checked_unit", return_value=unit_lookup.ProvedAbsentUnit()),
              patch.object(os, "chdir") as directory,
              patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute):
            try:
                result = stop_resume.resume(row.id)
            except SystemExit as exited:
                self.assertEqual(exited.code, 0)
            else:
                self.fail(f"Resume returned {result} without exec")
        execute.assert_called_once()
        directory.assert_called_once_with(str(self.root))
        arguments = cast(list[str], execute.call_args.args[1])
        self.assertEqual(arguments[arguments.index("resume") + 1], identity)
        self.assertEqual(arguments[arguments.index("--model") + 1], "gpt-saved" if missing_model else
                         "gpt-profile" if kind == "unit" else "gpt-test")
        environment = cast(dict[str, str], execute.call_args.args[2])
        self.assertEqual(environment["HERDR_PANE_ID"], self.entry["pane_id"])
        expected = self.root / ".codex2"
        self.assertEqual(environment["CODEX_HOME"], str(expected))
        self.assertEqual(staff.by_id(row.id), replace(row, home=staff.SessionHome(expected)))

    def test_paused_codex_unit_follows_the_new_workers_account(self) -> None:
        self.check_paused_codex_resume("unit")

    def test_paused_codex_showrunner_follows_the_new_workers_account(self) -> None:
        self.check_paused_codex_resume("showrunner")

    def test_paused_codex_unit_ignores_a_pin_from_the_previous_selection(self) -> None:
        self.check_paused_codex_resume("unit", old_pin=True)

    def test_a_codex_unit_uses_its_saved_model_when_the_role_names_claude(self) -> None:
        self.check_paused_codex_resume("unit", missing_model=True)

    def test_a_codex_showrunner_uses_its_saved_model_when_the_role_names_claude(self) -> None:
        self.check_paused_codex_resume("showrunner", missing_model=True)

    def check_claude_resume_keeps_its_program(self, kind: Literal["unit", "showrunner"]) -> None:
        _ = write_registry(self.root / "configuration/models.conf", {"roles": {kind: "codex:gpt-test:high"}}, update=True)
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        identity, machine = self.entry["session_id"], remote.local_machine()
        if kind == "unit":
            row = self.paused_move_unit(self.root / ".claude3")
        else:
            document = self.root / "production.md"
            _ = document.write_text("# Fixture production\n")
            row = fixture_member("showrunner", name="alpha", runtime_id=identity, doc=staff.LiveDoc(machine, document))
            row = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
        with (patch.dict(os.environ, {"HERDR_PANE_ID": self.entry["pane_id"]}),
              patch.object(unit_lookup, "checked_unit", return_value=unit_lookup.ProvedAbsentUnit()),
              patch.object(os, "chdir"), patch.object(accounts, "exec_prepared_agent", return_value=0) as execute,
              self.assertRaises(SystemExit)):
            _ = stop_resume.resume(row.id)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[0], "claude")
        arguments = cast(list[str], execute.call_args.args[2])
        self.assertEqual(arguments[arguments.index("--resume") + 1], identity)
        self.assertNotIn("gpt-test", arguments)
        environment = cast(dict[str, str], execute.call_args.args[3])
        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(self.root / ".claude3"))

    def test_a_claude_unit_keeps_its_program_when_the_role_names_codex(self) -> None:
        self.check_claude_resume_keeps_its_program("unit")

    def test_a_claude_showrunner_keeps_its_program_when_the_role_names_codex(self) -> None:
        self.check_claude_resume_keeps_its_program("showrunner")

    def test_codex_gate_keeps_the_conversation_family_only_on_resume(self) -> None:
        _ = write_registry(self.root / "configuration/models.conf",
                           {"roles": {"unit": "claude:opus:high, codex:gpt-test:high"}}, update=True)
        row = self.paused_move_unit(self.root / ".codex1")
        write_codex_account(self.root / ".codex2", self.root / "notes", "codex2")
        self.select_launch_account("workers", "codex2")
        environment = {"STAFF_ID": str(row.id), "CODEX_HOME": str(self.root / ".codex1")}
        with patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute:
            with self.subTest(operation="start"), self.assertRaisesRegex(accounts.AccountsError, "configured launch uses claude"):
                _ = accounts.exec_prepared_agent("codex", "codex", [], environment)
            execute.assert_not_called()
            with self.subTest(operation="resume"), self.assertRaises(SystemExit):
                _ = accounts.exec_prepared_agent("codex", "codex", ["resume", row.current_session], environment)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[2]["CODEX_HOME"], str(self.root / ".codex2"))

    def test_a_paused_codex_director_in_its_own_pane_receives_the_pause_notice(self) -> None:
        _ = write_registry(self.root / "configuration/models.conf",
                           {"roles": {"showrunner": "codex:gpt-test:high"}}, update=True)
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        identity = self.entry["session_id"]
        home = self.root / ".codex1"
        write_codex_account(home, self.root / "notes", "codex1")
        document = self.root / "production.md"
        _ = document.write_text("# Fixture production\n")
        row = fixture_member("showrunner", name="alpha", runtime_id=identity,
                             doc=staff.LiveDoc(remote.local_machine(), document))
        fixture_session(identity, staff.CodexBackend(home))
        paused = staff.pause(row.id, "wait for review")
        self.entry.update(kind="codex", environment={"CODEX_HOME": str(home)})
        pane_record.write("agents", self.entry)
        with (patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(os, "chdir"),
              patch.object(accounts, "exec_prepared_agent", return_value=0) as execute):
            try:
                result = stop_resume.resume(row.id, why="maintenance")
            except SystemExit as exited:
                self.assertEqual(exited.code, 0)
            else:
                self.fail(f"Resume returned {result} without exec")
        execute.assert_called_once()
        arguments = cast(list[str], execute.call_args.args[2])
        self.assertEqual(arguments[arguments.index("resume") + 1], identity)
        self.assertIn("You are paused: wait for review.", arguments[-1])
        self.assertNotIn("Continue where you stopped", arguments[-1])
        self.assertEqual(staff.by_id(row.id), paused)

    def test_saved_codex_resume_uses_the_configured_workers_account(self) -> None:
        identity = self.entry["session_id"]
        home = self.root / ".codex2"
        target = self.root / ".codex1"
        self.entry.update(kind="codex", config_dir=str(home), model="")
        self.entry["environment"] = {"CLAUDE_CONFIG_DIR": str(home)}
        pane_record.write("agents", self.entry)
        registry = self.root / "configuration/models.conf"
        cases = (
            ("alpha", "codex:gpt-test:high", None, False),
            ("i1716-resume-5-producer", "claude:opus:high", "codex:gpt-test:medium", True),
        )
        for name, default, named, bound in cases:
            with self.subTest(producer=name):
                if bound:
                    self.set_test_accounts()
                _ = write_registry(registry, {"roles": {"producer": default, f"producer.{name}": named}}, update=True)
                row = staff.StaffRow(staff.StaffId(f"{name}-owner"), staff.admission_kind("producer", name), name, staff.STAFF_ROOT,
                                     current_session=staff.StaffId(identity))
                self.tab_titles["w1:t9"] = name
                with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch.object(accounts, "role_account") as role,
                      patch.object(agent_accounts, "codex_home_role_label", return_value="codex2"),
                      patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                      patch.object(herdr, "trust_claude_launch") as trust,
                      patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
                      patch.object(stop_resume, "_exec_in_own_pane", side_effect=SystemExit) as execute):
                    with self.assertRaises(SystemExit):
                        _ = stop_resume.resume(name, to="codex3")
                role.assert_not_called()
                trust.assert_not_called()
                entry = cast(pane_launch.CurrentLaunch, execute.call_args.args[1])
                self.assertNotIn("config_dir", entry)
                self.assertEqual(entry["environment"]["CODEX_HOME"], str(target))
                request = cast(dict[str, object], json.loads(
                    entry["environment"][pane_launch.producer_launch_request_key(row.id)]))
                expected: dict[str, object] = {"member": row.id, "session": identity, "kind": "codex",
                                              "folder": str(self.root), "home": str(target)}
                if bound:
                    expected["revision"] = models_registry.launch_snapshot().revision
                    expected["settings"] = ["codex", "gpt-test", "medium", ""]
                self.assertEqual(request, expected)

    def test_own_empty_pane_executes_the_saved_launch(self) -> None:
        self.entry["ended"] = True
        pane_record.write("agents", self.entry)
        session_root = self.root / "session"
        session_root.mkdir(exist_ok=True)
        with (patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2", "SESSION_TEMP_ROOT": str(session_root)}),
              patch.object(os, "chdir") as directory,
              patch.object(os, "execvpe", side_effect=SystemExit(0)) as execute):
            with self.assertRaises(SystemExit):
                _ = stop_resume.resume("alpha")
        directory.assert_called_once_with(str(self.root))
        arguments = cast(list[str], execute.call_args.args[1])
        self.assertEqual(arguments[0], str(self.root / "bin" / "claude"))
        self.assertEqual(arguments[arguments.index("--resume") + 1], self.entry["session_id"])
        self.assertNotIn("--session-id", arguments)
        self.assertIn("resumed by name", arguments[-1])
        environment = cast(dict[str, str], execute.call_args.args[2])
        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(cast(staff.SessionHome, pane_launch.config_home(self.entry)).path))
        self.assertEqual(Path(environment["TMPDIR"]), session_folder.temp_folder(session_root / environment["CLAUDE_SESSION_FOLDER"]))
        self.assertTrue(pane_record.read("agents")["w1:p2"].get("ended", False))
        self.start.assert_not_called()
        observed = pane_record.launch("w1:p2", self.entry["session_id"], str(self.root),
            self.entry["environment"], ["claude", "--resume", self.entry["session_id"]])
        pane_record.write("agents", observed)
        self.assertFalse(pane_record.read("agents")["w1:p2"].get("ended", False))

        families: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        for family in families:
            with self.subTest(family=family, stale_contract=True):
                row = fixture_member("producer", name="row-name", runtime_id=self.entry["session_id"])
                _ = write_registry(self.root / "configuration/models.conf", {
                    'roles': {'producer': 'codex:gpt-test:high' if family == 'codex' else 'claude:opus:max'},
                }, update=True)
                variable = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
                source = self.root / (".codex1" if family == "codex" else ".claude3")
                target = self.root / (".codex2" if family == "codex" else ".claude4")
                if family == "codex":
                    write_codex_account(target, self.root / "notes", "codex2")
                    self.select_launch_account("workers", "codex2")
                _ = staff.set_home(row.id, staff.SessionHome(source))
                retained = self.entry.copy()
                retained.update(staff_id=row.id, kind=family, environment={variable: str(source)}, config_dir=str(source))
                pane_record.save("agents", {"w1:p2": retained})
                retained = pane_record.read("agents")["w1:p2"]
                contract_path = pane_record.record_directory() / f".producer-start-{row.id}"
                atomic_file.write_text_atomic(contract_path, json.dumps({
                    "member": row.id, "session": row.current_session, "kind": family,
                    "folder": str(self.root), "home": str(source), "attempt": "killed-start"}))
                contract_bytes = contract_path.read_bytes()
                self.launched.clear()
                self.tab_titles["w1:t9"] = row.name
                executed = self.root / f"{family}-exec.json"
                requests: list[pane_launch.ProducerLaunchRequest] = []
                launch_scope = pane_launch.producer_launch_request

                @contextmanager
                def observe_request(request: pane_launch.ProducerLaunchRequest) -> Generator[None]:
                    requests.append(request)
                    with launch_scope(request):
                        yield

                def execute_launch(program: str, arguments: list[str], environment: dict[str, str]) -> Never:
                    request = requests[-1]
                    atomic_file.write_text_atomic(executed, json.dumps({"program": program, "environment": environment,
                        "request": {"member": request.member, "session": request.session, "kind": request.kind,
                                    "folder": str(request.folder), "home": str(request.home)}}))
                    if family == "claude":
                        replacement = pane_record.launch("w1:p2", row.current_session, str(self.root), environment,
                                                         arguments, kind="claude")
                        replacement.update(pid=456, proc_start="generation-1")
                        with patch.dict(os.environ, environment, clear=True):
                            Context().run(pane_record.write, "agents", replacement)
                    os._exit(0)
                def conversation(identity: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
                    del kind
                    return (herdr.LiveConversation(pane_launch.agent_kind(retained), (456,)) if identity in self.launched
                            else herdr.StoppedConversation())
                claude_registry = (patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())
                                   if family == "codex" else nullcontext())
                with (patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}), patch.object(os, "chdir"),
                      patch.object(pane_launch, "producer_launch_request", side_effect=observe_request),
                      claude_registry,
                      patch.object(herdr, "read_conversation", side_effect=conversation),
                      patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                          pane_reader.EnvironmentThread(row.current_session), "generation-1",
                          {"HERDR_PANE_ID": "w1:p2", "HERDR_SESSION": "agents", variable: str(target)})),
                      patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(target)),
                      patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(target))):
                    child = os.fork()
                    if child == 0:
                        try:
                            with patch.object(os, "execvpe", side_effect=execute_launch):
                                _ = stop_resume.resume(row.name, to=target.name.removeprefix("."))
                        finally:
                            os._exit(1)
                    self.assertEqual(os.waitpid(child, 0), (child, 0))
                    invocation = cast(dict[str, object], json.loads(executed.read_text()))
                    self.assertEqual(invocation["program"], str(self.root / "bin" / family))
                    self.assertEqual(cast(dict[str, str], invocation["environment"])[variable], str(target))
                    self.assertEqual(json.loads(cast(dict[str, str], invocation["environment"])[
                        pane_launch.PRODUCER_LAUNCH_REQUEST_ENV + row.id.encode().hex()]), invocation["request"])
                    self.assertEqual(contract_path.read_bytes(), contract_bytes)
                    if family == "codex":
                        self.assertEqual(pane_record.read("agents"), {"w1:p2": retained})
                        self.assertEqual(cast(dict[str, str], invocation["request"])["home"], str(target))
                        self.assertEqual(invocation["request"], {
                            "member": row.id, "session": row.current_session, "kind": family,
                            "folder": str(self.root), "home": str(target)})
                    self.launched.add(row.current_session)
                    with patch.object(os, "execvpe", side_effect=AssertionError("the live session must not execute again")) as execute:
                        second = stop_resume.resume(row.name)
                    execute.assert_not_called()
                self.assertIsInstance(second, stop_resume.ClaudeUp)
                assert isinstance(second, stop_resume.ClaudeUp)
                self.assertEqual((second.session_id, second.pane_id), (row.current_session, "w1:p2"))
                self.assertEqual(list(pane_record.read("agents")), ["w1:p2"])
                if family == "claude":
                    self.assertTrue(pane_record.read("agents")["w1:p2"].get("producer_binding", False))
                else:
                    self.assertEqual(pane_record.read("agents"), {"w1:p2": retained})
                current = staff.by_id(row.id)
                assert current is not None
                self.assertEqual(current.home, staff.SessionHome(target))

    def test_unknown_name_lists_only_close_local_units_and_showrunners(self) -> None:
        from scripts.agents import remote

        machine = remote.local_machine()
        rows = (
            staff.StaffRow(staff.StaffId("accounts"), "unit", "accounts", staff.StaffRoot(),
                current_session=staff.StaffId("accounts-session"),
                worktree=staff.PresentWorktree(machine, self.root), unit_type=staff.UnitDetails("direct")),
            staff.StaffRow(staff.StaffId("team-accounts"), "showrunner", "team-accounts", staff.StaffRoot(),
                current_session=staff.StaffId("team-session"), doc=staff.LiveDoc(machine, self.root / "plan.md")),
            staff.StaffRow(staff.StaffId("account-worker"), "worker", "accounts-worker", staff.StaffRoot(),
                current_session=staff.StaffId("worker-session"), worktree=staff.PresentWorktree(machine, self.root)),
            staff.StaffRow(staff.StaffId("remote-accounts"), "unit", "accounts-remote", staff.StaffRoot(),
                current_session=staff.StaffId("remote-session"), worktree=staff.PresentWorktree("other-machine", self.root), unit_type=staff.UnitDetails("direct")),
            staff.StaffRow(staff.StaffId("unrelated"), "unit", "herdr", staff.StaffRoot(),
                current_session=staff.StaffId("herdr-session"), worktree=staff.PresentWorktree(machine, self.root), unit_type=staff.UnitDetails("direct")),
        )
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)) as read:
            self.assertEqual(stop_resume.resume("acc"), stop_resume.ResumeFailed(
                "acc", "unknown name; candidates: accounts, team-accounts"))
        self.assertEqual(read.call_count, 2)
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)):
            self.assertEqual(stop_resume.resume("absent"), stop_resume.ResumeFailed("absent", "unknown name"))
        self.start.assert_not_called()

    def test_own_pane_exec_failure_keeps_the_stop_state_and_records_failure(self) -> None:
        self.entry["ended"] = True
        pane_record.write("agents", self.entry)
        with (patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(os, "chdir"),
              patch.object(os, "execvpe", side_effect=OSError("exec refused")),
              patch.object(pane_launch, "finish_restore", wraps=pane_launch.finish_restore) as finish,
              patch.object(LaunchNames, "resume_proof") as proof):
            self.assertEqual(stop_resume.resume("alpha"), stop_resume.ResumeFailed(
                self.entry["session_id"], "exec refused"))
        proof.assert_not_called()
        self.assertTrue(finish.called)
        for invocation in finish.call_args_list:
            self.assertIsInstance(cast(object, invocation.args[3]), pane_launch.FailedResume)
        self.assertTrue(pane_record.read("agents")["w1:p2"].get("ended", False))
        self.start.assert_not_called()
        self.assertEqual(self.client.closed, [])

    def test_resume_of_a_live_target_is_an_idempotent_success(self) -> None:
        identity = self.entry["session_id"]
        self.launched.add(identity)
        self.client.native_ids["w1:p2"] = identity
        for target, registry in (("alpha", "configured"), (identity, "absent")):
            with self.subTest(target=target, registry=registry), patch.dict(os.environ):
                if registry == "absent":
                    _ = os.environ.pop("MODELS_LAUNCH_CONFIGURATION", None)
                    folder = self.root / "config-without-models"
                    _ = shutil.copytree(Path(os.environ["CONF_DIR"]), folder, ignore=shutil.ignore_patterns("models.conf"))
                    os.environ["CONF_DIR"] = str(folder)
                self.assertEqual(stop_resume.resume(target, to="claude4"), stop_resume.ClaudeUp(
                    identity, "w1:p2", "claude4"))
        self.start.assert_not_called()
        self.kill.assert_not_called()
        self.detach.assert_not_called()

        row = fixture_member("producer", name="alpha", runtime_id=identity)
        source = self.root / ".claude3"
        target = self.root / ".claude4"
        for unknown in (False, True):
            with self.subTest(unknown_account=unknown):
                _ = staff.set_home(row.id, staff.SessionHome(source))
                native = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "generation-1",
                    {"HERDR_PANE_ID": "w1:p2", "HERDR_SESSION": "agents", "CLAUDE_CONFIG_DIR": str(target)})
                with (patch.object(staff, "set_home", side_effect=staff.StaffUnreadable("fixture home write failed")),
                      patch.object(pane_reader, "native_process", return_value=native)):
                    observed = pane_record.launch("w1:p2", identity, str(self.root),
                        {"CLAUDE_CONFIG_DIR": str(target)}, ["claude", "--resume", identity])
                    observed.update(pid=456, proc_start="generation-1")
                    pane_record.write("agents", observed)
                saved = staff.by_id(row.id)
                assert saved is not None
                self.assertEqual(saved.home, staff.SessionHome(source))
                setting = (account.ProcessEnvironmentUnread("fixture account is unreadable") if unknown else
                           account.ConfiguredClaudeFolder(target))
                with (patch.object(pane_reader, "native_process", return_value=native),
                      patch.object(account, "process_config_dir", return_value=setting)):
                    resumed = stop_resume.resume("alpha")
                self.assertIsInstance(resumed, stop_resume.ClaudeUp)
                saved = staff.by_id(row.id)
                assert saved is not None
                self.assertEqual(saved.home, staff.SessionHome(source if unknown else target))
                self.start.assert_not_called()


    def test_running_codex_account_uses_its_live_process_home(self) -> None:
        from scripts.accounts import accounts
        from scripts.whoami import account

        identity = self.entry["session_id"]
        home = self.root / ".codex4"
        with (patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (987654,))),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(home)) as read,
              patch.object(accounts, "codex_home_label", return_value="codex4")):
            result = stop_resume.running_on_account(identity, "w1:p2", kind="codex")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual(result.account, "codex4")
        read.assert_called_once_with(987654)

    def test_resume_by_name_of_a_running_session_reports_success_without_a_launch(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(staff.StaffId("accounts"), "unit", "accounts", staff.StaffRoot(),
                             current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        self.client.native_ids["w1:p2"] = identity
        self.live.return_value = sessions.LiveSessionProcess(123)
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["resume", "accounts"]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            f"{identity}: unchanged; Claude runs on claude3 in w1:p2"])
        self.start.assert_not_called()
        self.kill.assert_not_called()

    def test_resume_arguments_use_the_current_row_name_after_a_rename_and_clear(self) -> None:
        fixed = staff.StaffId(self.entry["session_id"])
        current = staff.StaffId("019b3a40-4250-7000-8000-000000000103")
        owner = staff.StaffRow(fixed, "unit", "row-name", staff.StaffRoot(), current_session=current, worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        fixture_launch_transcript(self.root, {**self.entry, "session_id": str(current)}, staff.StaffSnapshot(()))
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((owner,))):
            arguments = stop_resume.resume_arguments(self.entry)
        self.assertEqual(arguments[arguments.index("--resume") + 1], current)
        self.assertEqual(arguments[arguments.index("-n") + 1], "row-name")
        self.assertEqual(arguments[arguments.index("--remote-control") + 1], "row-name")
        self.assertEqual(self.entry["name"], "alpha")

        runner = fixture_member("showrunner", name="resume-runner")
        unit = fixture_member("unit", name="resume-unit", parent=runner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        worker = fixture_worker("resume-worker", unit.id)
        _ = staff.set_worker_role(worker.id, staff.KnownWorkerRole("impl"))
        home = self.root / ".claude3"
        _ = staff.set_home(worker.id, staff.SessionHome(home))
        transcript = home / "projects/resume-worker" / f"{worker.current_session}.jsonl"
        tab = herdr.TabSession("w1:p2", worker.name, "w1", worker.current_session)

        for family, saved_model, turn_model, turn_effort in (
            ("claude", "sonnet", "opus", ""),
            ("claude", "sonnet", "opus", "xhigh"),
            ("claude", "opus", "", ""),
            ("claude", "", "", ""),
            ("codex", "sonnet", "opus", "xhigh"),
            ("codex", "opus", "", ""),
        ):
            with self.subTest(family=family, saved_model=saved_model, turn_model=turn_model, turn_effort=turn_effort):
                _ = write_registry(self.root / "configuration/models.conf", {
                    "roles": {
                        "worker.implement": "claude:sonnet:high, codex:gpt-test:high"
                        if family == "claude" else "codex:gpt-test:high",
                    },
                }, update=True)
                turn: dict[str, object] = {"type": "assistant", "message": {"model": turn_model}}
                if turn_effort:
                    turn["effort"] = turn_effort
                atomic_file.write_text_atomic(transcript, json.dumps(turn) + "\n" if turn_model else "")
                entry: pane_launch.CurrentLaunch = {**self.entry, "staff_id": worker.id,
                    "session_id": worker.current_session, "model": saved_model}
                self.launched.clear()
                _ = stop_resume._start_session(tab, entry, "claude3", "")  # pyright: ignore[reportPrivateUsage]
                arguments = self._typed(cast(tuple[str, ...], self.start.call_args.args))
                self.assertEqual(arguments[arguments.index("--resume") + 1], worker.current_session)
                self.assertNotIn("--model", arguments)
                self.assertNotIn("--effort", arguments)

    def test_a_moved_or_relaunched_member_gets_its_role_compact_window(self) -> None:
        _ = write_registry(self.root / "configuration/models.conf", {"compact_windows": {
            "producer": "300000", "showrunner": "250k", "worker": "200000"}}, update=True)
        fixed = staff.StaffId(self.entry["session_id"])
        worktree = staff.PresentWorktree(remote.local_machine(), self.root)

        def resumed(kind: staff.Kind) -> list[str]:
            owner = staff.StaffRow(fixed, kind, "row-name", staff.StaffRoot(), current_session=fixed, worktree=worktree,
                                   unit_type=staff.NotUnit() if kind == "producer" else staff.UnitDetails("direct"))
            with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((owner,))):
                return stop_resume.resume_arguments(self.entry)

        with patch.dict(os.environ, {"HOME": str(self.root)}):
            cases: tuple[tuple[staff.Kind, list[str]], ...] = (
                ("producer", ["--autocompact", "300000"]), ("showrunner", ["--autocompact", "250k"]),
                ("worker", ["--autocompact", "200000"]), ("unit", []))
            for kind, expected in cases:
                with self.subTest(kind=kind):
                    arguments = resumed(kind)
                    window = arguments.index("--autocompact") if "--autocompact" in arguments else len(arguments)
                    self.assertEqual(arguments[window:window + 2], expected)
                    self.assertEqual(arguments.count("--autocompact"), len(expected) // 2)
            _ = write_registry(self.root / "configuration/models.conf", {"compact_windows": {"unit": "150k"}}, update=True)
            for recorded, expected_window in (("", "150k"), ("400k", "400k")):
                with self.subTest(recorded=recorded):
                    if recorded:
                        autocompact.record(str(fixed), recorded)
                    arguments = resumed("unit")
                    self.assertEqual((arguments.count("--autocompact"), arguments[arguments.index("--autocompact") + 1]),
                                     (1, expected_window))

    def test_resume_reuses_the_open_shell_with_the_fixed_row_id(self) -> None:
        fixed = staff.StaffId(self.entry["session_id"])
        current = staff.StaffId("019b3a40-4250-7000-8000-000000000103")
        row = staff.StaffRow(fixed, "producer", "row-name", staff.StaffRoot(), current_session=current)
        foreign = staff.StaffRow(staff.StaffId("foreign-owner"), "producer", "another-production", staff.STAFF_ROOT,
                                 current_session=staff.StaffId("foreign-native"))
        retained = {**self.client.rows[0], "agent_session": {"kind": "none"}}
        self.publish_new_launch = True

        class ResumeCaller(Enum):
            OTHER_PANE = "another pane"
            TARGET_PANE = "the bound target pane"

        cases: list[tuple[str, bool, tuple[str, ...], bool, bool, bool, Literal["claude", "codex"], bool, ResumeCaller]] = [
                 (workspace, shared, commands, refuse_close, metadata, cross, "claude", False, ResumeCaller.OTHER_PANE)
                 for workspace, shared, commands, refuse_close, metadata, cross in (
                ("producers", False, (), False, False, False),  # Control: reuse the valid producer tab.
                ("morty", False, (), False, False, False),
                ("producers", True, (), False, False, False),
                ("morty", False, ("editor",), False, True, False),
                ("morty", False, ("background-job",), False, True, False),
                ("morty", False, (), True, True, False),
                ("morty", False, (), False, False, True))]
        cases.extend(("morty", False, ("editor",), False, True, False, family, True, ResumeCaller.OTHER_PANE)
                     for family in ("claude", "codex"))
        cases.append(("producers", False, ("python3",), False, False, False, "claude", False, ResumeCaller.TARGET_PANE))
        cases.append(("producers", False, (), False, False, False, "claude", False, ResumeCaller.OTHER_PANE))
        renamed_tab_case = len(cases) - 1
        cases.append(("producers", True, (), False, False, False, "claude", False, ResumeCaller.OTHER_PANE))
        for case, (workspace, shared, commands, refuse_close, metadata, cross, family, stale, caller) in enumerate(cases):
            shell = not commands
            exiting = case == len(cases) - 1
            with self.subTest(workspace=workspace, shared=shared, commands=commands, refuse_close=refuse_close,
                              family=family, stale=stale, caller=caller):
                _ = write_registry(self.root / "configuration/models.conf", {
                    'roles': {'producer': 'codex:gpt-test:high' if family == 'codex' else 'claude:opus:max'},
                }, update=True)
                foreign_source = workspace == "morty" and shell and not cross
                foreign_live = foreign_source
                operation_record = staff.StaffSnapshot((row, foreign)) if foreign_live else staff.StaffSnapshot((row,))
                variable = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
                source_home = self.root / (".codex1" if family == "codex" else ".claude3")
                target_home = self.root / (".codex2" if family == "codex" else ".claude4" if stale else ".claude3")
                if family == "codex":
                    write_codex_account(target_home, self.root / "notes", "codex2")
                self.select_launch_account("workers" if family == "codex" else "producers",
                                           target_home.name.removeprefix("."))
                saved = self.entry.copy()
                saved.update(kind=family, environment={variable: str(source_home)}, config_dir=str(source_home))
                self.client.rows[:] = [dict(retained)]
                if workspace == "producers" and not shared and shell:
                    herdr._write_layout("agents", herdr.SavedLayout(at=time.time(), workspaces=[  # pyright: ignore[reportPrivateUsage]
                        herdr.SavedSpace(name="producers", seen=time.time(), tabs=[herdr.SavedMemberTab(
                            staff_id=row.id,
                            seen=time.time())])]))
                if metadata:
                    self.client.rows[0]["agent_session"] = {"kind": "id", "value": current}
                self.client.closed.clear()
                self.client.native_ids.clear()
                self.launched.clear()
                self.start.reset_mock()
                fixture_launch_transcript(self.root, {**saved, "session_id": str(current)}, staff.StaffSnapshot(()))
                pane_record.save("agents", {self.entry["pane_id"]: saved}, record=staff.StaffSnapshot((row,)))
                if stale:
                    atomic_file.write_text_atomic(pane_record.record_directory() / f".producer-start-{row.id}", json.dumps({
                        "member": row.id, "session": current, "kind": family,
                        "folder": str(self.root), "home": str(source_home), "attempt": "killed-start"}))
                source = FakeClient([dict(retained)])
                source.session = "legacy"
                if cross:
                    pane_record.save("legacy", {self.entry["pane_id"]: self.entry})
                    unrelated = self.entry.copy()
                    unrelated.update(session_id="other-session", name="other")
                    pane_record.save("agents", {self.entry["pane_id"]: unrelated})
                def client_for(session: str) -> herdr.Herdr:
                    return source if session == "legacy" else self.client
                def close_source(pane: str) -> bool:
                    source.close_tab_of(pane)
                    return True
                self.tab_titles["w1:t9"] = "another-producer" if case == renamed_tab_case else row.name
                if shared:
                    self.client.rows.append({"pane_id": "w1:p3", "tab_id": "w1:t9", "label": "other work",
                                             "workspace_id": "w1", "agent_session": {"kind": "none"}})
                source_reads = 0
                foreground_test_support.write_argv(self.root / "proc", 457, ["claude"])
                foreground_test_support.write_argv(self.root / "proc", 458, ["claude"])
                foreground_test_support.write_argv(self.root / "proc", 456, [family, "resume", current])
                def layout(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                    nonlocal source_reads
                    if arguments == ("pane", "process-info", "--pane", "w1:p2") and exiting:
                        source_reads += 1
                        if source_reads == 1:
                            return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 458,
                                "foreground_processes": [{"pid": 458, "name": "claude", "argv": ["claude"]}]}}
                    if arguments == ("pane", "process-info", "--pane", "w1:p2") and foreign_live:
                        return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 457,
                            "foreground_processes": [{"pid": 457, "argv": ["claude"]}]}}
                    if arguments[:2] == ("workspace", "list"):
                        return {"workspaces": [{"workspace_id": "w1", "label": workspace},
                                                {"workspace_id": "w2", "label": "producers"}]}
                    if arguments == ("pane", "process-info", "--pane", "w2:p1") and current in self.launched:
                        return {"process_info": {"shell_pid": 998042, "foreground_process_group_id": 456,
                            "foreground_processes": [{"pid": 456, "name": family, "argv": [family, "resume", current]}]}}
                    return self.pane_result(*arguments, deadline=deadline)
                def run(*arguments: str) -> str:
                    if arguments[:2] == ("pane", "read"):
                        return ""
                    if arguments[:2] == ("agent", "prompt"):
                        self.assertEqual(self.client.native_ids[arguments[2]], current)
                        return ""
                    return self.pane_run(*arguments)
                def open_tab(space: str, title: str, cwd: str, environment: dict[str, str]) -> str:
                    self.assertEqual((space, title, cwd), ("producers", row.name, str(self.root)))
                    self.assertIn(variable, environment)
                    self.client.rows.append({"pane_id": "w2:p1", "tab_id": "w2:t1", "label": title,
                                             "terminal_id": "w2:p1-terminal",
                                             "workspace_id": "w2", "agent_session": {"kind": "none"}})
                    self.tab_titles["w2:t1"] = title
                    return "w2:p1"
                def activity(pane: str) -> herdr.PaneAtShell | herdr.PaneRunning:
                    return herdr.PaneRunning(commands) if pane == "w1:p2" and commands else herdr.PaneAtShell()
                def start(*arguments: str) -> str:
                    nonlocal foreign_live
                    foreign_live = False
                    self.assertEqual(self.client.closed, [])
                    self.assertEqual(arguments[:2], ("pane", "run"))
                    return ""
                self.start.side_effect = start
                def native(pid: int, kind: str) -> pane_reader.NativeAgentProcess:
                    self.assertEqual((pid, kind), (456, family))
                    return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(current), "generation-1",
                        {"HERDR_PANE_ID": "w2:p1", "HERDR_SESSION": "agents", variable: str(target_home)})
                def observe_native(pid: int, kind: str, reported: str = "") -> pane_reader.NativeAgentProcess:
                    del reported
                    if pid == 458:
                        raise pane_reader.NativeRegistryUnavailable("pid 458: native registry identity is unavailable")
                    if pid == 457:
                        return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(str(foreign.current_session)), "generation-1", {})
                    return native(pid, kind)
                def launch(session: str, destination: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                           prepared: herdr.PreparedAgentEnvironment, kind: Literal["claude", "codex"], arguments: list[str],
                           opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout: int, *, agent: str,
                           client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW,
                           configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff =
                           member_launch.LAUNCH_WITHOUT_STAFF) -> herdr.AgentLaunched:
                    nonlocal foreign_live
                    foreign_live = False
                    _ = client
                    del opening, timeout
                    self.assertIsInstance(configured, member_launch.ConfiguredLaunch)
                    self.assertIsInstance(destination, herdr.ExistingPane)
                    assert isinstance(destination, herdr.ExistingPane)
                    self.assertEqual((session, kind, agent), ("agents", family, row.name))
                    self.assertEqual(arguments[arguments.index("resume") + 1], current)
                    replacement = pane_record.launch(destination.pane, current, str(prepared.directory), prepared.env,
                                                     [kind, *arguments], kind=kind)
                    replacement.update(pid=456, proc_start="generation-1")
                    pane_record.write(session, replacement)
                    self.launched.add(current)
                    self.client.native_ids[destination.pane] = current
                    return herdr.AgentLaunched(destination.pane, herdr.PromptSubmissionNotRequired())
                def conversation(identity: str, kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
                    del kind
                    return (herdr.LiveConversation(pane_launch.agent_kind(saved), (456,)) if identity in self.launched
                            else herdr.StoppedConversation())
                close = (patch.object(self.client, "close_tab_confirmed", return_value=False)
                         if refuse_close else nullcontext())
                claude_registry = (patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())
                                   if family == "codex" else nullcontext())
                with (herdr.pane_evidence_run() if exiting else nullcontext(),
                      patch.object(staff, "initial_snapshot", return_value=operation_record),
                      patch.object(herdr, "Herdr", side_effect=client_for),
                      patch.object(source, "close_tab_confirmed", side_effect=close_source),
                      patch.object(pane_reader, "native_process", side_effect=observe_native), close, claude_registry,
                      patch.object(herdr, "read_conversation", side_effect=conversation),
                      patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(target_home)),
                      patch.object(herdr, "prepare_session_environment", return_value=herdr.PreparedAgentEnvironment(
                          self.root, {variable: str(target_home)})),
                      patch.object(herdr, "launch_prepared_agent", side_effect=launch) as codex_start,
                      patch.object(self.client, "run", side_effect=run),
                      patch.object(self.client, "result", side_effect=layout),
                      patch.object(self.client, "pane_activity", side_effect=activity),
                      patch.object(self.client, "open_tab", side_effect=open_tab) as opened,
                      patch.dict(os.environ, {"HERDR_SESSION": "agents", "HERDR_PANE_ID": self.entry["pane_id"]}
                                 if caller is ResumeCaller.TARGET_PANE else {}),
                      patch.object(stop_resume, "_exec_in_own_pane", side_effect=SystemExit) as execute):
                    if caller is ResumeCaller.TARGET_PANE:
                        with self.assertRaises(SystemExit):
                            _ = stop_resume._resume_once(str(current), why="recovery",  # pyright: ignore[reportPrivateUsage]
                                                         names=LaunchNames(operation_record))
                        execute.assert_called_once()
                        target = cast(herdr.TabSession, execute.call_args.args[0])
                        resumed = cast(pane_launch.CurrentLaunch, execute.call_args.args[1])
                        self.assertEqual((target.pane_id, target.session_id), (self.entry["pane_id"], current))
                        self.assertEqual(resumed["session_id"], current)
                        opened.assert_not_called()
                        self.start.assert_not_called()
                        codex_start.assert_not_called()
                        self.assertEqual(self.client.closed, [])
                        publication = pane_record.read("agents")[self.entry["pane_id"]]
                        self.assertEqual(publication.get("staff_id"), fixed)
                        continue
                    result = stop_resume._resume_once(str(current), why="recovery",  # pyright: ignore[reportPrivateUsage]
                                                     to=target_home.name.removeprefix(".") if stale else None,
                                                     names=LaunchNames(operation_record))
                    if not shell or refuse_close:
                        second = stop_resume.resume(row.name)
                        self.assertIsInstance(second, stop_resume.ClaudeUp)
                        assert isinstance(second, stop_resume.ClaudeUp)
                        self.assertEqual((second.session_id, second.pane_id), (current, "w2:p1"))
                        if family == "claude":
                            self.start.assert_called_once()
                        else:
                            codex_start.assert_called_once()
                            self.start.assert_not_called()
                        self.assertEqual([pane["pane_id"] for pane in self.client.rows], ["w1:p2", "w2:p1"])
                self.assertIsInstance(result, stop_resume.ClaudeUp)
                assert isinstance(result, stop_resume.ClaudeUp)
                valid = workspace == "producers" and not shared and shell
                expected = self.entry["pane_id"] if valid else "w2:p1"
                self.assertEqual((result.session_id, result.pane_id), (current, expected))
                if family == "claude":
                    command = self._typed(self.start.call_args.args)
                    self.assertEqual(command[2], expected)
                    self.assertEqual(command[command.index("--resume") + 1], current)
                if valid:
                    opened.assert_not_called()
                else:
                    opened.assert_called_once()
                self.assertEqual(self.client.closed, [self.entry["pane_id"]] if not valid and shell and not refuse_close and not cross and not foreign_source else [])
                self.assertEqual(list(pane_record.read("agents")),
                                 [self.entry["pane_id"], expected] if cross or not shell else [expected])
                if stale:
                    self.assertTrue(pane_record.read("agents")[expected].get("producer_binding", False))
                if cross:
                    self.assertEqual(source.closed, [self.entry["pane_id"]])
                    self.assertEqual(pane_record.read("legacy"), {})
                if shared:
                    self.assertEqual([pane["pane_id"] for pane in self.client.rows], ["w1:p3", "w2:p1"])

    def test_pane_command_unsets_conductor_variables_and_removes_saved_values(self) -> None:
        conductor = {"HERDR_TAB_ID": "w1:t9", "STAFF_ID": "conductor", "STAFF_OPERATION_FD": "81",
                     "PYTHONUNBUFFERED": "1", "REFUSAL_WATCH_INVENTORY": "inventory", "STAFF_ROW_FD_x": "82"}
        entry = self.entry.copy()
        entry["environment"] = {**entry["environment"], **conductor,
                                "STAFF_ROW_FD_saved": "83", "RESUME_TEST_VALUE": "kept"}
        with patch.dict(os.environ, conductor):
            command = stop_resume._pane_command(  # pyright: ignore[reportPrivateUsage]
                herdr.TabSession("w1:p2", "alpha", "w1", entry["session_id"]), entry, "claude3")
        environment = command[1:command.index("sh")]
        for key in (*conductor, "STAFF_ROW_FD_saved"):
            with self.subTest(key=key):
                self.assertEqual(environment[environment.index(key) - 1], "-u")
                self.assertFalse(any(argument.startswith(f"{key}=") for argument in environment))
        self.assertIn("RESUME_TEST_VALUE=kept", environment)

    def test_pane_command_trusts_the_codex_folder(self) -> None:
        folder = str(self.root / 'a.b "folder"')
        entry = pane_record.launch("w1:p2", "thread", folder, {"CODEX_HOME": "/account"}, ["codex"], kind="codex")
        program = str(self.root / "bin" / "codex")
        with patch.object(agent_program, "resolve_program", return_value=program):
            command = stop_resume._pane_command(  # pyright: ignore[reportPrivateUsage]
                herdr.TabSession("w1:p2", "test", "w1", "thread"), entry, "workers")
        self.assertEqual(command[-8:], [program, "--no-daemon", "-C", folder, "-c", 'projects={' + json.dumps(folder)
            + '={trust_level="trusted"}}', "resume", "thread"])

    def __init__(self, methodName: str = "runTest", *, configuration: FixtureConfiguration | None = None) -> None:
        super().__init__(methodName)
        self.configuration = configuration
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict(os.environ, {"STAFF_FILE": str(self.root / "staff.json")}):
            self.entry = pane_record.launch("w1:p2", "019b3a40-4250-7000-8000-000000000102", str(self.root),
                {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3"), "SHOWRUNNER_UNIT": "alpha"},
                ["claude", "-n", "alpha", "--remote-control", "alpha", "--model", "sonnet"])
        self.client = FakeClient([{"pane_id": "w1:p2", "tab_id": "w1:t9", "label": "alpha", "workspace_id": "w1",
                                   "agent_session": {"kind": "id", "value": "019b3a40-4250-7000-8000-000000000102"}}])
        self.client_result = self.client.result
        self.tab_titles: dict[str, str] = {"w1:t9": "alpha"}
        self.live = Mock(return_value=sessions.SessionNotLive())
        self.process = Mock(return_value=sessions.LiveSessionProcess(123))
        self.kill = Mock()
        self.signal_guard = patch.object(stop_resume, "_signal_process", self.kill)
        self.wait = Mock()
        self.start = Mock(return_value="")
        self.seed = Mock(return_value=0)
        self.detach = Mock()
        self.confirm = Mock(side_effect=confirmed_fixture_move)
        self.real_detach = stop_resume._detach  # pyright: ignore[reportPrivateUsage]
        self.clock = ResumeClock()
        self.launched: set[str] = set()
        self.publish_new_launch = False

    @override
    def setUp(self) -> None:
        configuration = self.root / "configuration"
        profile_switch = self.id().rsplit(".", 1)[-1] in PROFILE_SWITCH_TESTS
        if self.configuration is not None:
            self.configuration.copy_to(configuration)
        elif profile_switch:
            profile_switch_configuration().copy_to(configuration)
        elif write_config_fixture is WRITE_CONFIG_FIXTURE and write_machine_config is WRITE_MACHINE_CONFIG:
            stop_resume_configuration().copy_to(configuration)
        else:
            write_stop_resume_configuration(configuration)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(configuration)})))
        _ = self.enterContext(redirect_stderr(io.StringIO()))
        _ = self.enterContext(patch.object(accounts, "accounts_home", return_value=self.root))
        def resolved_program(tool: str, *, environment: Mapping[str, str]) -> str:
            self.assertTrue(environment)
            return str(self.root / "bin" / tool)
        _ = self.enterContext(patch.object(agent_program, "resolve_program", side_effect=resolved_program))
        _ = self.enterContext(patch.object(accounts, "role_account", return_value=accounts.NamedAccount(
            "claude3", self.root / ".claude3")))
        _ = self.enterContext(patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
            accounts.NamedAccount("claude4", self.root / ".claude4"))))
        _ = self.enterContext(patch.object(account, "process_config_dir", side_effect=self.process_account))
        _ = self.enterContext(patch.object(herdr, "repository_root", return_value=self.root))
        _ = self.enterContext(patch.object(herdr, "repository_trust_key", return_value=self.root))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root),
            "CODEX_HOME": str(self.root / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.root / ".claude3"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "AGENT_NOTES_DIR": str(self.root / "notes"),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "CLAUDE_CODE_SESSION_ID": "", "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
        })))
        _ = self.enterContext(patch.object(send, "STATE", self.root / "state/message"))
        self.assertTrue(moves.store_file().is_relative_to(self.root))
        write_staff_launch_accounts(self.root, claude="claude3")
        if profile_switch:
            self.set_test_accounts()
        install_launch_accounts(self.root)
        sessions.sessions_dir().mkdir(parents=True, exist_ok=True)
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        read_local_staff = staff.local_snapshot

        def local_staff() -> staff.StaffSnapshot:
            # Use the same fixture rows for local reads and name lookups.
            lookup = staff.initial_snapshot
            if isinstance(lookup, Mock):
                rows = cast(object, lookup.return_value)
                if isinstance(rows, staff.StaffSnapshot):
                    return rows
            return read_local_staff()

        _ = self.enterContext(patch.object(staff, "local_snapshot", side_effect=local_staff))
        _ = self.enterContext(patch.object(herdr, "shared_session", return_value="agents"))
        _ = self.enterContext(patch.object(herdr, "Herdr", return_value=self.client))
        _ = self.enterContext(patch.object(stop_resume, "_move_launch_client", return_value=self.client))
        _ = self.enterContext(patch.object(pane_record, "RECORD_DIR", self.root / "panes"))
        fixture_launch_transcript(self.root, self.entry, staff.StaffSnapshot(()))
        saved_records = pane_record.save
        def save(session: str, entries: dict[str, pane_record.PaneLaunch], *,
                 record: staff.StaffSnapshot | pane_launch.StaffSnapshotRead = pane_launch.StaffSnapshotRead.CURRENT) -> None:
            for entry in entries.values():
                fixture_launch_transcript(self.root, entry, record if isinstance(record, staff.StaffSnapshot) else staff.StaffSnapshot(()))
            saved_records(session, entries, record=record)
        _ = self.enterContext(patch.object(pane_record, "save", side_effect=save))
        publish_record = pane_record.write
        def write(session: str, entry: pane_record.PaneLaunch) -> None:
            source = entry.copy()
            if "session_id" in source:
                try:
                    _ = staff.native_id(source["session_id"])
                except staff.StaffRefused:
                    source["session_id"] = self.entry["session_id"]
            fixture_launch_transcript(self.root, source, staff.StaffSnapshot(()))
            publish_record(session, entry)
        _ = self.enterContext(patch.object(pane_record, "write", side_effect=write))
        pane_record.write("agents", self.entry)
        _ = self.enterContext(patch.object(stall_watch, "STATE_DIR",
                                         Path(self.enterContext(tempfile.TemporaryDirectory()))))
        _ = self.enterContext(patch.object(sessions, "session_liveness", self.observe))
        _ = self.enterContext(patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, ())))
        _ = self.enterContext(patch.object(sessions, "process_start", return_value="generation-1"))
        _ = self.enterContext(patch.object(session_records, "process_start", return_value="generation-1"))
        _ = self.enterContext(patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
            pane_reader.PaneSessionReport("019b3a40-4250-7000-8000-000000000102"), "generation-1", {})))
        _ = self.enterContext(patch.object(sessions, "process_liveness", self.process))
        _ = self.enterContext(patch.object(os, "kill", self.kill))
        # Stop tests supply signals; guard tests restore the shared function.
        _ = self.signal_guard.start()
        self.addCleanup(self.signal_guard.stop)
        _ = self.enterContext(patch.object(stop_resume, "Event", self.wait))
        cast(Mock, cast(Mock, self.wait.return_value).wait).side_effect = self.advance
        _ = self.enterContext(patch.object(self.client, "read", return_value="fixture% "))
        _ = self.enterContext(patch.object(self.client, "run", self.pane_run))
        _ = self.enterContext(patch.object(self.client, "run_in_pane", self.run_in_pane))
        _ = self.enterContext(patch.object(self.client, "result", self.pane_result))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.root / "proc")})))
        _ = self.enterContext(self.client.empty_shell(998042, self.root))
        from scripts.production.fake_unit_host import process
        process(os.environ, 123, 1, ["claude"], {}, cwd=self.root)
        _ = self.enterContext(patch.object(stop_resume, "monotonic", lambda: self.clock.elapsed))
        # Restore the real clock before the cleanup waits for the release worker.
        self.addCleanup(self.wait_for_release_worker)
        # Own the private inbox while the test saves requests. Close it before the cleanup checks the lock.
        owner = self.enterContext((review_hold.release_inbox() / "owner").open("a"))
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _ = self.enterContext(patch.object(time, "sleep", self.advance))
        _ = self.enterContext(patch.object(unit_runs, "held", return_value=[]))
        _ = self.enterContext(patch.object(pane_record, "seed", self.seed))
        _ = self.enterContext(patch.object(stop_resume, "_detach", self.detach))
        _ = self.enterContext(patch.object(stop_resume, "_confirm_move_start", self.confirm))
        _ = self.enterContext(patch.object(stop_resume.MoveTurn, "observe", return_value=""))
        _ = self.enterContext(patch.object(stop_resume, "_send_move_push"))
        _ = self.enterContext(patch.object(showrunners, "tell", return_value="fixture report"))


    def wait_for_release_worker(self) -> None:
        # The launcher passes this lock to the worker. Both can write under the test root.
        owner = self.root / "state/message/releases/owner"
        if owner.exists():
            with file_lock.exclusive_within(owner, TEST_HANG_GUARD_SECS) as result:
                self.assertIs(result, file_lock.LockResult.ACQUIRED)

    def run_in_pane(self, pane: str, command: list[str], *, terminal: str = "") -> None:
        RUN_IN_PANE(self.client, pane, command, terminal=terminal)

    def select_launch_account(self, role: role_map.Role, label: str) -> None:
        if role != "workers":
            _ = checked_groups_file(role_map.groups_file())
        role_map.write_role_map(role_map.RoleMapChange(role, label, "fixture selection",
                                                      datetime.now(timezone.utc).isoformat()))

    def set_test_accounts(self, *, claude: str = "claude3") -> None:
        path = fixture_groups_file(self.root)
        groups = cast(dict[str, object], json.loads(path.read_text()))
        groups["test"] = {"claude": claude, "codex": "codex1"}
        atomic_file.write_text_atomic(path, json.dumps(groups))

    def process_account(self, _pid: int) -> account.ConfiguredClaudeFolder:
        return account.ConfiguredClaudeFolder(self.root / (".claude4" if self.launched else ".claude3"))

    def advance(self, seconds: float) -> None:
        self.clock.elapsed += seconds

    def observe(self, session: str, registry: sessions.RegistryRead | None = None, *, deadline: float = math.inf
                ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
        if registry is not None:
            return session_records.session_liveness(session, registry=registry, deadline=deadline)
        return sessions.LiveSessionProcess(456) if session in self.launched else cast(
            sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown, self.live(session))

    def pane_result(self, *arguments: str, deadline: float = math.inf) -> dict[str, object]:
        if arguments[:2] == ("workspace", "list"):
            return {"workspaces": [{"workspace_id": "w1", "label": "producers"}]}
        if arguments[:2] == ("tab", "list"):
            return {"tabs": [{"tab_id": row.get("tab_id", str(row["pane_id"]) + ":tab"),
                              "workspace_id": row["workspace_id"],
                              "label": self.tab_titles.get(
                                  str(row.get("tab_id", str(row["pane_id"]) + ":tab")), row["label"]),
                              "pane_count": 1} for row in self.client.rows]}
        reply = self.client_result(*arguments, deadline=deadline)
        if arguments[:2] == ("pane", "process-info"):
            foreground_test_support.write_reply_argv(self.root / "proc", reply)
        return reply

    def pane_run(self, *arguments: str) -> str:
        if arguments[:2] == ("pane", "read") and arguments[3:] == ("--source", "visible"):
            return "────────\n❯ \n────────"
        if arguments[:2] == ("pane", "send-keys"):
            self.assertEqual(arguments[3:], ("ctrl+g",))
            return ""
        if arguments == ("session", "list", "--json"):
            return json.dumps({"sessions": [{"name": self.client.session, "running": True, "default": False,
                "session_dir": str(self.root), "socket_path": str(self.root / "herdr.sock")}]})
        if arguments[:2] in (("pane", "rename"), ("tab", "rename")):
            for row in self.client.rows:
                tab = str(row.get("tab_id", str(row["pane_id"]) + ":tab"))
                if arguments[:2] == ("pane", "rename") and arguments[2] == row["pane_id"]:
                    if tab not in self.tab_titles:
                        self.tab_titles[tab] = str(row["label"])
                    row["label"] = arguments[3]
                elif arguments[:2] == ("tab", "rename") and arguments[2] == tab:
                    self.tab_titles[tab] = arguments[3]
            return "{}"
        if arguments[3].startswith(". "):
            # Simulate the shell reading and removing the private launch script.
            _, name = shlex.split(arguments[3])
            script = Path(name)
            arguments = (*arguments[:3], script.read_text().split("\n", 1)[1].rstrip("\n"))
            script.unlink()
        result = cast(str, self.start(*arguments))
        command = self._typed(arguments)
        identity = command[command.index("--resume") + 1]
        self.launched.add(identity)
        self.client.native_ids[arguments[2]] = identity
        pane = arguments[2]
        if pane not in pane_record.read("agents"):
            references = (identity, self.entry["session_id"]) if "resume" in command else (identity,)
            original = next((entry for entry in pane_record.read("agents").values()
                             if pane_launch.reference_id(entry) in references), None)
            if original is None:
                names = LaunchNames.read()
                original = next((entry for entry in pane_record.launches()
                                 if names.resume(entry)["session_id"] == identity), None)
            assert original is not None
            environment = dict(original["environment"])
            for item in command[:command.index("exec")]:
                if "=" in item:
                    key, value = item.split("=", 1)
                    environment[key] = value
            replacement = pane_record.launch(pane, identity, command[command.index("resume") + 1], environment,
                ["claude", *command[command.index("exec") + 2:]])
            if self.publish_new_launch:
                replacement.update(pid=456, proc_start="generation-1")
                pane_record.write("agents", replacement)
            else:
                entries = pane_record.read("agents")
                entries[pane] = replacement
                pane_record.save("agents", entries)
        return result

    @staticmethod
    def _typed(arguments: tuple[str, ...]) -> tuple[str, ...]:
        """Read the agent command that follows the scope update."""
        _, command = split_scope_preamble(arguments[3])
        return (*arguments[:3], *shlex.split(command))

    def add_beta(self) -> None:
        second = pane_record.launch("w1:p4", "sid-beta", str(self.root),
            {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3")}, ["claude", "-n", "beta", "--model", "opus"])
        self.client.rows.append({"pane_id": "w1:p4", "terminal_id": "beta-terminal", "tab_id": "w1:t7", "label": "beta", "workspace_id": "w1",
                                 "agent_session": {"kind": "id", "value": "sid-beta"}})
        pane_record.write("agents", second)

    def alive_until_kill(self, _pid: int, _generation: str, **_limits: float
                        ) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
        return (sessions.LiveSessionProcess(123) if call(123, signal.SIGKILL) not in self.kill.call_args_list
                else sessions.SessionNotLive())

    def test_a_codex_producer_tab_gets_no_claude_session_folder(self) -> None:
        caller = str(self.root / "session" / "caller")
        prepared = herdr.PreparedAgentEnvironment(self.root, {"TMPDIR": caller, "CODEX_HOME": "home"})
        client = herdr.Herdr("agents")
        with (patch.dict(os.environ, {"TMPDIR": caller, "CLAUDE_SESSION_FOLDER": "caller"}),
              patch.object(herdr, "prepare_agent_environment", return_value=prepared),
              patch.object(client, "open_tab", return_value="w1:p1") as open_tab,
              patch.object(client, "pane_row", return_value={"pane_id": "w1:p1", "terminal_id": "t1"})):
            _ = stop_resume._reserve_producer_pane(  # pyright: ignore[reportPrivateUsage]
                stop_resume.ProducerFirstStart("alpha", self.root), "codex", self.root / ".codex", client)
        environment = cast(dict[str, str], open_tab.call_args.args[3])
        self.assertNotIn("TMPDIR", environment)
        self.assertEqual(environment["CODEX_HOME"], "home")

    def test_review_resume_keeps_the_lens_and_task_with_the_current_folder(self) -> None:
        run = str(self.root / "worker run")
        old, current = str(self.root / "old folder"), str(self.root / "staff folder")
        command = ["bash", str(stop_resume.SCRIPTS / "direct/review.sh"), "--lens", "contract",
                   "--phase", "4w", run, old, "old prompt.md", "review", "check the contract", "reviewing", "3"]
        seat = ClaudeChildResume(run_dir=run, seat="review2", role="review", staff_id="019b3a40-4250-7000-8000-000000000104",
                          turn_live=True, launcher_command=command)
        rebuilt = shlex.split(stop_resume.resume_worker_command(seat, current))
        self.assertEqual(rebuilt, ["bash", str(stop_resume.SCRIPTS / "direct/assign.sh"),
                                  "--to", "review2", "--session-dir", run, "--cwd", current,
                                  "--prompt", str(Path(run) / "review2.resume-prompt.md"),
                                  "--lens", "contract", "--phase", "4w", "--role", "review", "--pass", "3"])
        self.assertEqual(seat["launcher_command"], command)

    def test_saved_review_resumes_without_retired_allocation_options(self) -> None:
        run, cwd = str(self.root / "worker run"), str(self.root / "working tree")
        task = [run, cwd, "old prompt.md", "review", "check this change", "reviewing", "2"]
        command = ["bash", str(stop_resume.SCRIPTS / "direct/review.sh"),
                   "--pool", "code", "--lease", "x/y/7", "--phase", "3p", "--lens", "contract",
                   "--slot", "review", *task]
        seat = ClaudeChildResume(run_dir=run, seat="review2", role="review", staff_id="019b3a40-4250-7000-8000-000000000104",
                          turn_live=True, launcher_command=command)
        expected = ["bash", str(stop_resume.SCRIPTS / "direct/assign.sh"), "--to", "review2",
                    "--session-dir", run, "--cwd", cwd, "--prompt", str(Path(run) / "review2.resume-prompt.md"),
                    "--phase", "3p", "--lens", "contract", "--role", "review", "--pass", "2"]
        rebuilt = stop_resume.resume_worker_command(seat, cwd)
        self.assertEqual(shlex.split(rebuilt), expected)
        self.assertNotIn("--pool", shlex.split(rebuilt))
        self.assertNotIn("--lease", shlex.split(rebuilt))
        seat["launcher_command"] = shlex.split(rebuilt)
        self.assertEqual(stop_resume.resume_worker_command(seat, cwd), rebuilt)

    def test_positional_review_resume_keeps_the_pass_lens_and_delivery_file(self) -> None:
        run, cwd = str(self.root / "worker run"), str(self.root / "staff folder")
        ready = str(self.root / "final diff ready")
        for requested_lens in ("", "contract"):
            with self.subTest(requested_lens=requested_lens):
                command = ["bash", str(stop_resume.SCRIPTS / "direct/review.sh")]
                if requested_lens:
                    command.extend(("--lens", requested_lens))
                command.extend((run, "/old tree", "old prompt", "review", "check this change", "reviewing",
                                "3", "adversary", ready))
                seat = ClaudeChildResume(run_dir=run, seat="review2", role="review", staff_id="worker-id",
                                  turn_live=True, launcher_command=command)
                rebuilt = shlex.split(stop_resume.resume_worker_command(seat, cwd))
                options = dict(zip(rebuilt[2::2], rebuilt[3::2]))
                self.assertEqual(options["--pass"], "3")
                self.assertEqual(options["--lens"], requested_lens or "adversary")
                self.assertEqual(options["--early-ready"], ready)
                self.assertEqual(options["--cwd"], cwd)
                self.assertEqual(options["--prompt"], str(Path(run) / "review2.resume-prompt.md"))
                seat["launcher_command"] = rebuilt
                self.assertEqual(shlex.split(stop_resume.resume_worker_command(seat, cwd)), rebuilt)

    def test_saved_assignment_resume_keeps_task_options_and_repeated_images(self) -> None:
        run, cwd = str(self.root / "worker run"), str(self.root / "staff folder")
        task = ["--role", "review", "--model", "gpt-6.1", "--effort", "high",
                "--image", "/image one.png", "--image", "/image two.png", "--operation", "follow",
                "--family", "codex",
                "--phase", "3t", "--lens", "contract", "--pass", "4", "--reply-file", "/summary file",
                "--early-ready", "/ready file", "--style-since", "abc", "--style-until", "def",
                "--diff", "/saved diff", "--log", "/saved log", "--id-file", "/saved id",
                "--from-session-dir", "/former run", "--fix-cause", "keep this cause", "--paths", "/saved paths"]
        for launcher in ("assign.sh", "assign.py"):
            with self.subTest(launcher=launcher):
                saved = ["bash" if launcher.endswith(".sh") else "python3",
                         str(stop_resume.SCRIPTS / "direct" / launcher), "--new-worker", "former-worker",
                         "--session-dir", "/old run", "--cwd", "/old tree", "--prompt", "/old prompt", *task]
                seat = ClaudeChildResume(run_dir=run, seat="review2", role="impl", staff_id="worker-id",
                                  turn_live=True, launcher_command=saved)
                rebuilt = shlex.split(stop_resume.resume_worker_command(seat, cwd))
                self.assertEqual(rebuilt, ["bash", str(stop_resume.SCRIPTS / "direct/assign.sh"),
                                          "--to", "review2", "--session-dir", run, "--cwd", cwd,
                                          "--prompt", str(Path(run) / "review2.resume-prompt.md"), *task])
                self.assertEqual(seat["launcher_command"], saved)
                seat["launcher_command"] = rebuilt
                self.assertEqual(shlex.split(stop_resume.resume_worker_command(seat, cwd)), rebuilt)

    def test_writer_resume_uses_the_phase_folder_and_has_no_run_paths_fallback(self) -> None:
        run = str(self.root / "worker run")
        for phase in ("ad hoc", ""):
            with self.subTest(phase=phase):
                command = ["bash", str(stop_resume.SCRIPTS / "direct/assign.sh"), "--role", "implement",
                           "--session-dir", run, "--cwd", "/old tree", "--prompt", "old prompt", "--to", "writer"]
                if phase:
                    command.extend(("--phase", phase))
                seat = ClaudeChildResume(run_dir=run, seat="writer", role="impl", staff_id="worker-id",
                                  turn_live=True, launcher_command=command)
                rebuilt = shlex.split(stop_resume.resume_worker_command(seat, "/current tree"))
                options = dict(zip(rebuilt[2::2], rebuilt[3::2]))
                self.assertEqual(options["--role"], "implement")
                if phase:
                    self.assertEqual(options["--paths"], str(Path(run) / "phases/adhoc/files"))
                else:
                    self.assertNotIn("--paths", options)

    def test_resume_without_a_launcher_uses_the_shared_last_dispatch(self) -> None:
        from scripts.direct import progress_history

        run = self.root / "worker run"
        seat = ClaudeChildResume(run_dir=str(run), seat="worker", role="impl",
                          staff_id="019b3a40-4250-7000-8000-000000000104", turn_live=True, launcher_command=[])
        for role in ("review", "test"):
            with self.subTest(role=role):
                seat["role"] = role
                missing = progress_history.DispatchDetailNotRecorded.UNRECORDED
                dispatch = progress_history.RecordedDispatch(
                    role, "3t", "contract" if role == "review" else missing,
                    missing if role == "review" else "/saved/paths.txt")
                with patch.object(progress_history, "last_dispatch", return_value=dispatch) as read:
                    command = shlex.split(stop_resume.resume_worker_command(seat, "/current/tree"))
                read.assert_called_once_with(staff.StaffId(seat["staff_id"]))
                self.assertEqual(command[:2], ["bash", str(stop_resume.SCRIPTS / "direct/assign.sh")])
                options = dict(zip(command[2::2], command[3::2]))
                self.assertEqual(options["--role"], seat["role"])
                self.assertEqual(options["--phase"], "3t")
                self.assertEqual(options["--cwd"], "/current/tree")
                self.assertEqual(options["--prompt"], str(run / "worker.resume-prompt.md"))
                if role == "review":
                    self.assertEqual(options["--lens"], "contract")
                    self.assertNotIn("--paths", options)
                else:
                    self.assertEqual(options["--paths"], "/saved/paths.txt")

    def test_recovery_opens_a_fresh_tab_for_a_missing_pane_then_uses_the_shared_resume(self) -> None:
        self.client.rows.clear()
        def open_tab(space: str, title: str, cwd: str, environment: dict[str, str]) -> str:
            self.assertEqual((space, title, cwd), ("alpha", "alpha", str(self.root)))
            self.assertEqual(environment["CLAUDE_CONFIG_DIR"], str(self.root / ".claude3"))
            self.client.rows.append({"pane_id": "w2:p3", "terminal_id": "fresh-terminal", "label": title, "workspace_id": "w2",
                "agent_session": {"kind": "none"}})
            return "w2:p3"
        with patch.object(self.client, "open_tab", side_effect=open_tab) as opened:
            result = stop_resume.resume("019b3a40-4250-7000-8000-000000000102", why="watchdog recovery")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual((result.session_id, result.pane_id, result.account), ("019b3a40-4250-7000-8000-000000000102", "w2:p3", "claude3"))
        opened.assert_called_once()
        self.assertIn("019b3a40-4250-7000-8000-000000000102", self.launched)
        self.assertEqual(cast(pane_launch.NativePaneLaunch, pane_record.read("agents")["w2:p3"])["session_id"], "019b3a40-4250-7000-8000-000000000102")
        self.assertEqual(self._typed(self.start.call_args.args)[2], "w2:p3")

    def test_recovery_uses_the_locked_snapshot_for_the_renamed_row_title_and_arguments(self) -> None:
        from scripts.production import session_staff

        fixed = staff.StaffId(self.entry["session_id"])
        current = staff.StaffId("019b3a40-4250-7000-8000-000000000103")
        row = staff.StaffRow(fixed, "showrunner", "row-name", staff.StaffRoot(), current_session=current,
                             home=staff.SessionHome(self.root / ".claude3"), worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        record = staff.StaffSnapshot((row,))
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=record))
        retained = self.entry.copy()
        retained["session_id"] = current
        retained["staff_id"] = row.id
        fixture_launch_transcript(self.root, retained, record)
        pane_record.save("agents", {retained["pane_id"]: retained})
        self.client.rows.clear()
        opened: list[str] = []

        def open_tab(space: str, title: str, cwd: str, environment: dict[str, str]) -> str:
            _ = space, cwd, environment
            opened.append(title)
            self.client.rows.append({"pane_id": "w2:p3", "terminal_id": "fresh-terminal", "label": title, "workspace_id": "w2"})
            return "w2:p3"

        with (patch.object(staff, "initial_snapshot", return_value=record) as snapshot,
              patch.object(session_staff, "member_sources", return_value=session_staff.MemberSources(())),
              patch.object(self.client, "open_tab", side_effect=open_tab)):
            result = stop_resume.resume(str(fixed), why="recovery")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(opened, ["row-name"])
        self.assertEqual(snapshot.call_count, 3)
        command = self._typed(self.start.call_args.args)
        self.assertEqual(command[command.index("-n") + 1], "row-name")
        self.assertEqual(command[command.index("--resume") + 1], current)
        self.assertEqual(pane_launch.current_launch(pane_record.read("agents")["w2:p3"], record)["name"], "row-name")

    def test_recovery_retitles_an_existing_pane_with_the_current_row_name(self) -> None:
        from scripts.production import session_staff

        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "showrunner", "row-name", staff.StaffRoot(), current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))) as snapshot,
              patch.object(session_staff, "member_sources", return_value=session_staff.MemberSources(()))):
            result = stop_resume.resume(str(identity), why="recovery")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(self.client.rows[0]["label"], "row-name")
        command = self._typed(self.start.call_args.args)
        self.assertEqual(command[command.index("-n") + 1], "row-name")
        self.assertEqual(snapshot.call_count, 2)

    def test_recovery_reconciles_titles_and_preserves_unnamed_titles(self) -> None:
        from scripts.production import session_staff

        identity = staff.StaffId(self.entry["session_id"])
        cases = (
            ("stale-tab", "row-name", "row-name", "old-tab", 1),
            ("current-titles", "row-name", "row-name", "row-name", 2),
            ("unnamed", "", "manual-pane", "manual-tab", 1),
        )
        for case, name, pane_title, tab_title, attempts in cases:
            with self.subTest(case=case):
                retained = self.entry.copy()
                retained["name"] = name
                pane_record.save("agents", {retained["pane_id"]: retained})
                self.client.rows[0]["label"] = pane_title
                self.tab_titles["w1:t9"] = tab_title
                record = staff.StaffSnapshot((staff.StaffRow(
                    identity, "showrunner", name, staff.StaffRoot(), current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root)),)) if name else staff.StaffSnapshot(())
                state = self.root / case
                with (patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}),
                      patch.object(staff, "initial_snapshot", return_value=record),
                      patch.object(session_staff, "member_sources", return_value=session_staff.MemberSources(())),
                      patch.object(self.client, "retitle", wraps=self.client.retitle) as retitle,
                      patch.object(self.client, "run", wraps=self.client.run) as commands,
                      patch.object(self.client, "order_tabs", return_value={}) as order,
                      patch.object(self.client, "save_layout", wraps=self.client.save_layout) as save):
                    for _ in range(attempts):
                        self.launched.clear()
                        result = stop_resume.resume(str(identity), why="recovery")
                        self.assertIsInstance(result, stop_resume.ClaudeUp)
                    renames = [invocation for invocation in commands.call_args_list
                               if invocation.args[:2] in (("pane", "rename"), ("tab", "rename"))]
                    if case == "stale-tab":
                        self.assertEqual(renames, [call("tab", "rename", "w1:t9", name)])
                        order.assert_called_once()
                        save.assert_called_once()
                    else:
                        self.assertEqual(renames, [])
                        order.assert_not_called()
                        save.assert_not_called()
                        self.assertFalse(herdr.layout_path("agents").exists())
                    self.assertEqual(self.client.rows[0]["label"], name or pane_title)
                    self.assertEqual(self.tab_titles["w1:t9"], name or tab_title)
                    if name:
                        self.assertEqual(retitle.call_count, attempts)
                    else:
                        retitle.assert_not_called()

    def test_stopped_unit_resume_refuses_an_unreadable_owner_report(self) -> None:
        parent = fixture_member("showrunner", name="unit-owner")
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        with patch.object(unit_lookup, "checked_unit", return_value=unit_lookup.UnknownUnit("pane list denied")):
            result = stop_resume.resume(str(row.id))
        self.assertEqual(result, stop_resume.ResumeFailed(row.current_session, "pane list denied"))
        self.start.assert_not_called()

    def test_stopped_unit_resumes_when_an_unreadable_record_belongs_to_another_session(self) -> None:
        parent = fixture_member("showrunner", name="unit-owner")
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        place = herdr.HerdrPlace("agents", self.entry["pane_id"])
        shell = herdr.HerdrProcess(998042, place, {"CLAUDE_CODE_SESSION_ID": row.current_session},
                                   "zsh", str(self.root))
        directory = sessions.sessions_dir()
        other = directory / "4242.json"
        contents = json.dumps({"pid": 4242, "sessionId": fixture_runtime_id("other-session"), "procStart": "generation-1"})
        _ = other.write_text(contents)

        def start(*_command: str) -> str:
            _ = (directory / "456.json").write_text(json.dumps({
                "pid": 456, "sessionId": row.current_session, "procStart": "generation-1",
                "name": row.name, "messagingSocketPath": "", "updatedAt": 2,
            }))
            return ""

        self.start.side_effect = start
        with (patch.object(time, "monotonic", lambda: self.clock.elapsed),
              patch.object(sessions, "session_liveness", session_records.session_liveness),
              patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
              patch.object(herdr, "herdr_processes", return_value=[shell])):
            result = stop_resume.resume(str(row.id), to="claude4")
        self.assertIsInstance(result, stop_resume.ClaudeUp, result)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual((result.pane_id, result.session_id, result.account), (place.pane, row.current_session, "claude4"))
        self.assertEqual(other.read_text(), contents)
        self.start.assert_called_once()

    def test_stopped_unit_resumes_in_its_pane_with_a_detached_holder(self) -> None:
        from scripts.production.fake_unit_host import process

        parent = fixture_member("showrunner", name="unit-owner")
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        place = herdr.HerdrPlace("agents", self.entry["pane_id"])
        shell, supervisor = 998042, 998043
        process(os.environ, supervisor, 1, ["python3", "supervise"],
                {"HERDR_PANE_ID": place.pane}, cwd=self.root)
        detached = herdr.HerdrProcess(supervisor, place, {"CLAUDE_CODE_SESSION_ID": row.current_session},
                                     "python3", str(self.root),
                                     herdr.ProcessAncestry({supervisor: 1}, {shell: 34816, supervisor: 0}))
        shell_process = herdr.HerdrProcess(shell, place, {"CLAUDE_CODE_SESSION_ID": row.current_session},
                                          "zsh", str(self.root))
        with (patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
              patch.object(herdr, "herdr_processes", return_value=[shell_process, detached])):
            result = stop_resume.resume(str(row.id), to="claude4")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual((result.pane_id, result.session_id, result.account), (place.pane, row.current_session, "claude4"))
        self.assertEqual(self.start.call_args.args[:3], ("pane", "run", place.pane))

    def test_stopped_unit_waits_only_for_non_agent_holders(self) -> None:
        parent = fixture_member("showrunner", name="unit-owner")
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        place = herdr.HerdrPlace("agents", self.entry["pane_id"])
        shell, holder = 998042, 998043
        ancestry = herdr.ProcessAncestry({holder: shell}, {shell: 34816, holder: 34816})
        shell_process = herdr.HerdrProcess(shell, place, {"CLAUDE_CODE_SESSION_ID": row.current_session},
                                          "zsh", str(self.root), ancestry)
        _ = write_config_fixture(self.root / "configuration/shutdown.conf", "holder_exit_seconds=.25\n")
        for command, runs_agent, exits_after_wait, expected_wait in (
                ("node", True, False, 0.0),
                ("python3", False, False, 0.25),
                ("python3", False, True, 0.1),
        ):
            with self.subTest(command=command, exits_after_wait=exits_after_wait):
                self.clock.elapsed = 0
                began = time.monotonic()
                process = herdr.HerdrProcess(holder, place, {}, command, str(self.root), ancestry, runs_agent)
                before = [shell_process, process]
                after = [shell_process] if exits_after_wait else before

                def observe(**_options: object) -> list[herdr.HerdrProcess]:
                    return after if self.clock.elapsed else before

                def clock() -> float:
                    return began + self.clock.elapsed

                with (patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
                      patch.object(herdr, "herdr_processes", side_effect=observe),
                      patch.object(time, "monotonic", new=clock),
                      patch.object(stop_resume, "monotonic", new=clock),
                      patch.object(unit_lookup, "checked_unit", wraps=unit_lookup.checked_unit) as check):
                    result = stop_resume.resume(str(row.id), to="claude4")
                self.assertAlmostEqual(self.clock.elapsed, expected_wait)
                if exits_after_wait:
                    self.assertIsInstance(result, stop_resume.ClaudeUp)
                    self.assertEqual(self.start.call_args.args[:3], ("pane", "run", place.pane))
                    self.assertEqual(check.call_count, 2)
                else:
                    self.assertEqual(result, stop_resume.ResumeFailed(row.current_session,
                        f"no foreground agent. Blocking processes are {command} (inside the shell tree)"))
                    self.start.assert_not_called()
                    self.assertEqual(check.call_count, 1 if runs_agent else 3)


    def test_recovery_fixture_rejects_an_unrecorded_resume_identity(self) -> None:
        with self.assertRaises(AssertionError):
            _ = self.pane_run("pane", "run", "w2:p3", "exec claude --resume unrecorded-session")
        self.assertNotIn("w2:p3", pane_record.read("agents"))

    def test_fixed_owner_resume_uses_current_pane_and_preserves_staff_and_retained_record(self) -> None:
        from scripts.production.staff_test_support import isolated_staff_file, isolated_source_readers, source_environment

        path = self.root / "staff.json"
        with (isolated_staff_file(path, {}),
              patch.dict(os.environ, source_environment(self.root / "sources")),
              isolated_source_readers()):
            sessions.sessions_dir().mkdir(parents=True, exist_ok=True)
            parent = staff.ensure("showrunner", name="demo", runtime_id="019b3a40-4250-7000-8000-000000000101")
            owner = staff.ensure("unit", name="alpha", parent=staff.ReportsTo(parent.id), runtime_id=self.entry["session_id"])
            owner = staff.set_home(owner.id, staff.SessionHome(self.root / ".claude3"))
            current = staff.native_id("019b3a40-4250-7000-8000-000000000103")
            _ = staff.update_current_session(owner.current_session, current)
            fixture_launch_transcript(self.root, {**self.entry, "session_id": str(current)}, staff.StaffSnapshot(()))
            folder = self.root / "staff-folder"
            _ = staff.set_worktree(owner.id, staff.PresentWorktree(remote.local_machine(), folder), expected=owner.worktree)
            self.client.rows[0]["agent_session"] = {"kind": "id", "value": current}
            pane_record.write("agents", self.entry)
            record = pane_record.record_path("agents")
            before = path.read_bytes(), record.read_bytes(), record.stat().st_mtime_ns
            result = stop_resume.resume(owner.id, why="fixture changed conversation")
            self.assertIsInstance(result, stop_resume.ClaudeUp)
            assert isinstance(result, stop_resume.ClaudeUp)
            self.assertEqual((result.session_id, result.pane_id, result.account), (current, "w1:p2", "claude3"))
            arguments = self._typed(self.start.call_args.args)
            self.assertEqual(arguments[arguments.index("--resume") + 1], current)
            self.assertNotIn(owner.id, arguments)
            self.assertEqual(self.launched, {current})
            self.assertIn(str(folder), arguments)
            self.assertEqual((path.read_bytes(), record.read_bytes(), record.stat().st_mtime_ns), before)

        from scripts.herdr.test_worker_panes import WorkerPaneTests
        from dataclasses import replace

        case = WorkerPaneTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        _ = case.enterContext(patch.object(pane_record, "RECORD_DIR", pane_launch.record_directory()))
        _ = copy_config_file_fixture(Path(__file__).resolve().parents[2] / "config/shutdown.conf",
                                     case.root / "conf/shutdown.conf")
        owner = case.worker("selected-native")
        foreign = replace(owner, id=staff.StaffId("foreign-native"),
                          current_session=staff.StaffId("019b3a40-4250-7000-8000-000000000199"))
        case.world.add(owner, "w1:p7", label="misleading-current")
        case.world.add(foreign, "w1:p8", label=owner.name)
        case.world.locations["w1:p7"]["agent_session"] = {"value": "stale-report"}
        case.world.locations["w1:p8"]["agent_session"] = {"value": owner.current_session}
        case.world.record(owner, "w1:p8")
        entries = pane_record.read("agents")
        _ = entries.pop("w1:p7", None)
        pane_record.save("agents", entries)

        def native_liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            for pid, process in case.world.processes.items():
                if process.current_identity == identity:
                    return sessions.LiveSessionProcess(pid)
            return sessions.SessionNotLive()

        with (self.subTest(record="reused pane"),
              patch.object(sessions, "session_liveness", side_effect=native_liveness)):
            result = stop_resume.resume(owner.id)
            self.assertIsInstance(result, stop_resume.ClaudeUp)
            assert isinstance(result, stop_resume.ClaudeUp)
            self.assertEqual((result.session_id, result.pane_id), (owner.current_session, "w1:p7"))
            self.assertEqual(case.world.launches, [])


    def test_stop_returns_as_soon_as_term_takes_effect(self) -> None:
        self.live.return_value = sessions.LiveSessionProcess(123)
        def exits_soon(_pid: int, _generation: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            return sessions.LiveSessionProcess(123) if self.clock.elapsed < 0.1 else sessions.SessionNotLive()
        self.process.side_effect = exits_soon
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped("019b3a40-4250-7000-8000-000000000102", 123))
        self.assertLessEqual(self.clock.elapsed, 0.1)
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])

    def prompt_retirement_fixture(self, *, alerted: bool) -> tuple[Path, staff.StaffRow]:
        """Publish cancellation requests for the watcher with an isolated send.py recorder."""
        from scripts.production.staff_test_support import unit_membership

        row = unit_membership("production", "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id(self.entry["session_id"]))
        row = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), self.root), expected=row.worktree)
        self.entry["environment"].update({"SHOWRUNNER_UNIT": "production", "SHOWRUNNER_UNIT_ID": "alpha"})
        pane_record.write("agents", self.entry)
        state = self.root / "stall-watch"
        state.mkdir(exist_ok=True)
        sender = self.root / "retire.py"
        log = self.root / "retire.json"
        _ = sender.write_text("import json, pathlib, sys\n"
                              + f"pathlib.Path({str(log)!r}).write_text(json.dumps(sys.argv[1:]))\n")
        _ = self.enterContext(patch.object(stall_watch, "STATE_DIR", state))
        _ = self.enterContext(patch.object(stall_watch, "SEND", sender))
        prompt = stall_watch.PromptWait(session_id="019b3a40-4250-7000-8000-000000000102", created=0,
            key="stall-watch:prompt:production:alpha", since=0, alerted=alerted, tool="permission", retiring=False, told=60)
        stall_watch.save_prompt(stall_watch.watched_staff_unit("production", "alpha", row).prompt_path, prompt)
        return log, row

    def assert_prompt_cancellation_requested(self, log: Path, row: staff.StaffRow) -> None:
        self.assertFalse(log.exists(), "stop and move must never send")
        path = stall_watch.watched_staff_unit("production", "alpha", row).prompt_path
        self.assertTrue(path.exists())
        requests = list(stall_watch.STATE_DIR.glob("*.prompt.cancel.json"))
        self.assertTrue(requests)
        for request in requests:
            record = cast(dict[str, object], json.loads(request.read_text()))
            self.assertEqual(set(record), {"session_id", "at"})
            self.assertEqual(record["session_id"], "019b3a40-4250-7000-8000-000000000102")
            self.assertIsInstance(record["at"], (float, int))

    def drain_prompt_cancellations(self) -> None:
        with (patch.object(showrunners, "load_settings", return_value={}),
              patch.object(showrunners, "registered_showrunners", return_value=showrunners.ShowrunnerDiscovery()),
              patch.object(stall_watch, "processes", return_value=[]),
              patch.object(stall_watch, "prompt_grace_seconds", return_value=120),
              patch.object(unit_lookup, "read_run_states", return_value=unit_lookup.RunStates({}))):
            _ = stall_watch.tick(100)

    def test_stop_requests_prompt_cancellation_before_returning_without_sending(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        self.assert_prompt_cancellation_requested(log, row)
        worker = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "impl", staff.ReportsTo(staff.StaffId("holder")),
                             current_session=staff.StaffId(self.entry["session_id"]))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((worker,))),
              patch.object(worker_panes, "observe", return_value=[worker_panes.StoppedWorker(worker, "w1:p2", "w1:p2-terminal")]),
              patch.object(stop_resume, "_stop", side_effect=AssertionError("a proved shell needs no native stop")),
              patch.object(stop_resume, "_retire_prompt", wraps=stop_resume._retire_prompt) as retire):  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(stop_resume.stop(worker.id), stop_resume.NotRunning(self.entry["session_id"]))
        retire.assert_called_once_with(self.entry["session_id"])
        self.assert_prompt_cancellation_requested(log, row)

    def test_move_requests_prompt_cancellation_before_resuming_without_sending(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=False)
        def start_after_request(*arguments: str) -> str:
            self.assertIn("exec", self._typed(arguments))
            self.assert_prompt_cancellation_requested(log, row)
            return ""
        self.start.side_effect = start_after_request
        with patch.object(moves, "test_member_account", side_effect=AssertionError("A live move read test accounts.")):
            self.assertEqual(stop_resume.move("alpha", "claude4", why="limit"),
                             stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4"))
        self.assert_prompt_cancellation_requested(log, row)

    def test_failed_prompt_retirement_stays_requested_until_the_watcher_confirms_it(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        sender = self.root / "retire.py"
        original = sender.read_text()
        _ = sender.write_text(original + "raise SystemExit(3)\n")
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        self.assert_prompt_cancellation_requested(log, row)
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.drain_prompt_cancellations()
        self.assertIn("stall-watch: retire:", errors.getvalue())
        path = stall_watch.watched_staff_unit("production", "alpha", row).prompt_path
        self.assertTrue(list(stall_watch.STATE_DIR.glob("*.prompt.cancel.json")))
        _ = sender.write_text(original)
        self.drain_prompt_cancellations()
        self.assertFalse(path.exists())
        self.assertEqual(list(stall_watch.STATE_DIR.glob("*.prompt.cancel.json")), [])
        self.assertEqual(json.loads(log.read_text()), ["retire", "--to", "user", "--from", "stall-watch",
                                                      "--key", "stall-watch:prompt:production:alpha"])

    def test_cancellation_key_errors_cannot_prevent_stop_bookkeeping_or_move_resume(self) -> None:
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        errors = io.StringIO()
        with (patch.object(stall_watch, "retire_session_prompt", side_effect=KeyError("session_id")),
              redirect_stderr(errors)):
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped("019b3a40-4250-7000-8000-000000000102", 123))
        self.assertTrue(pane_record.read("agents")["w1:p2"].get("ended"))
        self.assertIn("019b3a40-4250-7000-8000-000000000102: prompt cancellation:", errors.getvalue())
        pane_record.write("agents", self.entry)
        self.live.return_value = sessions.SessionNotLive()
        self.process.side_effect = None
        self.process.return_value = sessions.LiveSessionProcess(456)
        with (patch.object(stall_watch, "retire_session_prompt", side_effect=KeyError("session_id")),
              redirect_stderr(errors)):
            self.assertIsInstance(stop_resume.move("alpha", "claude4", why="limit"), stop_resume.ClaudeUp)
        self.assertEqual(errors.getvalue().count("prompt cancellation:"), 2)

    def test_stop_and_move_never_take_a_held_watcher_lock(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        real_flock = fcntl.flock
        forbidden_attempts: list[tuple[int, int]] = []
        with (stall_watch.STATE_DIR / "lock").open("a+") as lock:
            real_flock(lock, fcntl.LOCK_EX)
            held = os.fstat(lock.fileno())
            watcher_identity = (held.st_dev, held.st_ino)

            def forbid_watcher_lock(file: int | io.IOBase, operation: int) -> None:
                descriptor = file if isinstance(file, int) else file.fileno()
                stat = os.fstat(descriptor)
                identity = (stat.st_dev, stat.st_ino)
                if identity == watcher_identity:
                    forbidden_attempts.append(identity)
                    raise AssertionError("watcher lock must not be acquired")
                real_flock(file, operation)

            with patch.object(fcntl, "flock", side_effect=forbid_watcher_lock):
                self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
                self.assertIsInstance(stop_resume.move("alpha", "claude4", why="limit"), stop_resume.ClaudeUp)
        self.assertEqual(forbidden_attempts, [], "stop and move must never attempt the watcher lock")
        self.assert_prompt_cancellation_requested(log, row)

    def test_a_delayed_cancellation_never_retires_a_resumed_sessions_new_prompt(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        path = stall_watch.watched_staff_unit("production", "alpha", row).prompt_path
        stall_watch.save_prompt(path, stall_watch.PromptWait(session_id="019b3a40-4250-7000-8000-000000000102", created=time.time() + 1,
            key="stall-watch:prompt:production:alpha", since=200, alerted=False, tool="new-request", retiring=False))
        self.drain_prompt_cancellations()
        self.assertFalse(log.exists())
        self.assertEqual(list(stall_watch.STATE_DIR.glob("*.prompt.cancel.json")), [])
        saved = stall_watch.saved_prompt(path)
        assert saved is not None
        self.assertEqual((saved["since"], saved["retiring"]), (200, False))

    def test_a_malformed_cancellation_does_not_stop_valid_requests(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        bad = stall_watch.STATE_DIR / "aaa.prompt.cancel.json"
        _ = bad.write_text("{")
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.drain_prompt_cancellations()
        self.assertIn(str(bad), errors.getvalue())
        self.assertTrue(bad.exists())
        self.assertTrue(log.exists())
        self.assertFalse(stall_watch.watched_staff_unit("production", "alpha", row).prompt_path.exists())

    def test_a_mac_stop_publishes_cancellation_without_any_lookup(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        with (patch("platform.system", return_value="Darwin"),
              patch.object(pane_record, "launch_for_session", side_effect=AssertionError("no launch lookup")) as launch,
              patch.object(staff_sources, "unit_parent", side_effect=AssertionError("no remote lookup")) as parent,
              patch.object(showrunners, "socket_for", side_effect=AssertionError("no socket lookup")) as socket):
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        launch.assert_not_called()
        parent.assert_not_called()
        socket.assert_not_called()
        self.assert_prompt_cancellation_requested(log, row)

    def test_launch_deletion_after_stop_cannot_lose_the_old_alerts_cancellation(self) -> None:
        log, row = self.prompt_retirement_fixture(alerted=True)
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        # Launch deletion must preserve pending prompt cancellation.
        pane_record.record_path("agents").unlink()
        self.drain_prompt_cancellations()
        self.assertEqual(json.loads(log.read_text()), ["retire", "--to", "user", "--from", "stall-watch",
                                                      "--key", "stall-watch:prompt:production:alpha"])
        self.assertFalse(stall_watch.watched_staff_unit("production", "alpha", row).prompt_path.exists())
        self.assertEqual(list(stall_watch.STATE_DIR.glob("*.prompt.cancel.json")), [])

    def test_missing_pane_recovery_does_not_duplicate_a_live_session(self) -> None:
        self.client.rows.clear()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.client.native_ids["w1:p2"] = self.entry["session_id"]
        with patch.object(self.client, "open_tab") as opened:
            result = stop_resume.resume("019b3a40-4250-7000-8000-000000000102", why="recovery")
        self.assertEqual(result, stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "", "claude3", pid=123))
        opened.assert_not_called()
        self.start.assert_not_called()

    def test_seed_reads_only_the_selected_session_pane(self) -> None:
        self.add_beta()
        _ = stop_resume.stop("alpha")
        self.seed.assert_called_once()
        select = cast(Callable[[pane_reader.PaneIdentity], bool], self.seed.call_args.kwargs["select"])
        self.assertEqual([pane["pane_id"] for pane in self.client.panes() if select(pane)], ["w1:p2"])

    def test_move_resume_failure_is_pending_and_rerun_finishes_without_restopping(self) -> None:
        self.start.side_effect = herdr_types.HerdrFailure("registry temporarily unreadable")
        with patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped("019b3a40-4250-7000-8000-000000000102", 123)):
            pending = stop_resume.move("alpha", "claude4", why="limit")
        self.assertIsInstance(pending, stop_resume.ResumePending)
        assert isinstance(pending, stop_resume.ResumePending)
        self.assertEqual(accounts.move_result_line(pending),
                         "019b3a40-4250-7000-8000-000000000102: stopped, resume pending on claude4: registry temporarily unreadable")
        entries = moves.read_moves()
        self.assertEqual([entry["kind"] for entry in entries], ["requested", "failed"])
        self.assertEqual(entries[0]["move_id"], entries[1]["move_id"])
        remaining = moves.pending_move_requests()
        self.assertEqual(len(remaining), 1)
        failed, = remaining
        self.assertEqual(failed.request.target, "claude4")
        self.detach.assert_not_called()
        self.start.side_effect = None
        self.assertEqual(stop_resume.main(["retry"]), 0)
        self.assertEqual(moves.pending_move_requests(), ())
        self.detach.assert_called_once()
        self.assertEqual(self.detach.call_args.args[1], "stay")
        self.detach.reset_mock()
        self.start.reset_mock()
        self.seed.reset_mock()
        before = pane_record.record_path("agents").read_bytes()
        with patch.object(stop_resume, "_stop", side_effect=AssertionError("rerun stopped the destination")), \
                patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "019b3a40-4250-7000-8000-000000000102"}):
            self.assertEqual(stop_resume.move("alpha", "claude4", why="limit"),
                             stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4"))
        self.start.assert_not_called()
        self.seed.assert_not_called()
        self.confirm.assert_called_once()
        self.detach.assert_not_called()
        self.assertEqual(pane_record.record_path("agents").read_bytes(), before)


    def test_resume_starts_a_stopped_paused_unit_and_only_a_live_resume_releases_it(self) -> None:
        parent = fixture_member("showrunner", name="demo")
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        _ = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
        paused = staff.pause(str(row.id), "review")
        hold = review_hold.director_pause(paused, directory=review_hold.message_state_directory())
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("reviewer", 0.0, "The review is ready."),), 0.0)
        held = hold.path.read_bytes()

        with (patch.dict(os.environ, {"HERDR_PANE_ID": "w9:p9"}),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send_message,
              patch.object(staff, "begin_resume", wraps=staff.begin_resume) as begin_resume,
              patch.object(quota_state, "no_worker_mode", return_value=False), redirect_stdout(io.StringIO())):
            self.assertEqual(shutdown.main(["resume", row.name]), 0)
            self.start.assert_called_once()
            self.assertEqual(self.launched, {row.current_session})
            [(pane, notice)] = self.client.prompts
            self.assertEqual(pane, self.entry["pane_id"])
            self.assertIn("You are paused: review.", notice.text)
            self.assertIn("send.py pending", notice.text)
            self.assertEqual(staff.by_id(row.id), paused)
            self.assertEqual(hold.path.read_bytes(), held)
            begin_resume.assert_not_called()
            send_message.assert_not_called()

            self.assertEqual(shutdown.main(["resume", row.name]), 0)
            self.start.assert_called_once()
            self.assertEqual(self.client.prompts, [(pane, notice)])
            begin_resume.assert_called_once_with(row.id, paused.paused)
            send_message.assert_called_once_with(
                f"session:{row.current_session}", "agents lifecycle",
                "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                key=hold.continuation_key, recipient_kind=None, once_per_key=True)
        self.assertEqual(staff.by_id(row.id), replace(paused, paused=staff.Active()))

    def test_resume_continues_a_live_codex_director_after_the_default_pause(self) -> None:
        parent = fixture_member("showrunner", name="demo")
        for kind, name in (("unit", "alpha"), ("showrunner", "demo")):
            with self.subTest(kind=kind):
                row = (parent if kind == "showrunner" else
                       fixture_member("unit", name=name, parent=parent.id, runtime_id=self.entry["session_id"],
                                      worktree=staff.PresentWorktree(remote.local_machine(), self.root)))
                _ = staff.set_home(row.id, staff.SessionHome(self.root / ".codex2"))
                paused = staff.pause(str(row.id), "review")
                assert isinstance(paused.paused, staff.Paused)

                with (patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({row.current_session: (456,)}, ())),
                      patch.object(account, "process_codex_home",
                                   return_value=account.ProcessCodexHome(self.root / ".codex2")),
                      patch.object(stop_resume, "member_machine", return_value=remote.local_machine()),
                      patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send_message,
                      patch.object(quota_state, "no_worker_mode", return_value=False),
                      redirect_stdout(io.StringIO()) as output):
                    self.assertEqual(shutdown.main(["resume", row.name]), 0)
                self.assertEqual(staff.by_id(row.id), replace(paused, paused=staff.Active()))
                self.assertIn(f"{row.name}: active", output.getvalue())
                self.start.assert_not_called()
                send_message.assert_called_once()
                self.assertEqual(send_message.call_args.args[2],
                                 "Continue where you stopped. Resume your existing workers. Do not open new workers.")
                self.assertEqual(send_message.call_args.kwargs["key"], paused.paused.resume_key(row.id))

    def test_resume_keeps_a_running_test_director_paused_until_its_profile_publishes(self) -> None:
        parent = fixture_member("test_showrunner", name="i1716-fixture-parent")
        row = fixture_member("test_unit", name="i1716-fixture-director", parent=parent.id,
                             runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        paused = staff.pause(row.id, "Fixture pause.")
        groups = checked_groups_file(self.root / "groups.json")
        atomic_file.write_text_atomic(groups, '{"test":{"claude":"claude3"}}')
        operation = "a" * 32
        running = stop_resume.ClaudeUp(row.current_session, self.entry["pane_id"], "claude3")
        with (patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "groups_file", return_value=groups),
              patch.object(stop_resume, "running_on_account", return_value=running),
              patch.object(stop_resume, "resume", side_effect=AssertionError("The director is running.")),
              patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send_message,
              patch.object(staff, "begin_resume", wraps=staff.begin_resume) as begin_resume,
              patch.object(quota_state, "no_worker_mode", return_value=False), redirect_stdout(io.StringIO())):
            self.assertTrue(moves.pin_member(row.id, "units", "claude3", test_member=True,
                                            paused_profile=moves.PausedProfilePin(operation, stage=True)))
            with redirect_stderr(io.StringIO()) as error:
                self.assertEqual(shutdown.main(["resume", row.name]), 1)
            self.assertIn("paused profile move is pending", error.getvalue())
            self.assertEqual(staff.by_id(row.id), paused)
            begin_resume.assert_not_called()
            send_message.assert_not_called()

            self.assertTrue(moves.pin_member(row.id, "units", "claude3", test_member=True,
                                            paused_profile=moves.PausedProfilePin(operation, stage=False)))
            self.assertEqual(shutdown.main(["resume", row.name]), 0)
            begin_resume.assert_called_once_with(row.id, paused.paused)
            send_message.assert_called_once()
        self.assertEqual(staff.by_id(row.id), replace(paused, paused=staff.Active()))

    def test_resume_starts_a_stopped_paused_showrunner_in_its_own_pane(self) -> None:
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        document = self.root / "production.md"
        _ = document.write_text("# Fixture production\n")
        row = fixture_member("showrunner", name="alpha", runtime_id=self.entry["session_id"],
                             doc=staff.LiveDoc(remote.local_machine(), document))
        _ = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
        _ = staff.set_code_mode(row.id)
        transcript = self.root / ".claude3/projects/fixture" / f"{row.current_session}.jsonl"
        _ = transcript.write_text('{"type":"repl-mode","replMode":true}\n', encoding="utf-8")
        paused = staff.pause(str(row.id), "review", keep_workers=True)
        hold = review_hold.director_pause(paused, directory=review_hold.message_state_directory())
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("reviewer", 0.0, "The review is ready."),), 0.0)
        held = hold.path.read_bytes()

        errors = io.StringIO()
        with (patch.dict(os.environ, {"HERDR_PANE_ID": self.entry["pane_id"]}), redirect_stderr(errors),
              patch.object(os, "chdir"), patch.object(accounts, "exec_prepared_agent", return_value=0) as execute,
              patch.object(restart_support, "send_message") as send_message,
              patch.object(staff, "begin_resume", wraps=staff.begin_resume) as begin_resume):
            try:
                status = shutdown.main(["resume", str(row.id)])
            except SystemExit as exited:
                self.assertEqual(exited.code, 0)
            else:
                self.fail(f"Resume returned {status} without exec: {errors.getvalue()}")
        execute.assert_called_once()
        arguments = cast(list[str], execute.call_args.args[2])
        self.assertEqual(arguments[:-1], stop_resume.resume_arguments(self.entry))
        self.assertIn("You are paused: review.", arguments[-1])
        self.assertNotIn("Continue where you stopped", arguments[-1])
        self.assertEqual(self.client.prompts, [])
        self.assertEqual(staff.by_id(row.id), paused)
        self.assertEqual(hold.path.read_bytes(), held)
        begin_resume.assert_not_called()
        send_message.assert_not_called()

    def test_paused_saved_pane_resume_uses_the_live_unbound_replacement(self) -> None:
        replacement = staff.native_id(fixture_runtime_id("paused-resume-replacement"))

        def conversation(identity: str, *_args: object) -> herdr.StoppedConversation | herdr.LiveConversation:
            return herdr.LiveConversation("claude", (456,)) if identity == replacement else herdr.StoppedConversation()

        for bound in (False, True):
            with self.subTest(bound=bound), ExitStack() as scope:
                case = set_up_fixture(scope.callback, StopResumeTests())
                _ = subprocess.run(["git", "init", "-q", str(case.root)], check=True, capture_output=True)
                document = case.root / "showrunner.md"
                _ = document.write_text("# Showrunner\n")
                row = fixture_member("showrunner", name="alpha", runtime_id=case.entry["session_id"],
                                     doc=staff.LiveDoc(remote.local_machine(), document))
                home = case.root / ".claude3"
                _ = staff.set_home(row.id, staff.SessionHome(home))
                _ = staff.set_code_mode(row.id)
                row = staff.pause(row.id, "review")
                projects = home / "projects/fixture"
                source = projects / f"{row.current_session}.jsonl"
                (projects / f"{replacement}.jsonl").touch()
                opening = stop_resume.code_mode_opening(row, staff.initial_snapshot(), case.root, home,
                    code_mode.CodeModeSwitch(source))
                transcript = herdr.SessionTranscript(home, replacement)
                replacement_row = replace(row, current_session=replacement)
                if bound:
                    _ = opening.before_prompt(transcript)
                    self.assertEqual(staff.by_id(row.id), replacement_row)
                else:
                    with (patch.object(staff, "update_current_session", side_effect=InterruptedError("before binding")),
                          self.assertRaises(InterruptedError)):
                        _ = opening.before_prompt(transcript)
                pending = stop_resume.pending_director_opening(row)
                assert isinstance(pending, code_mode.PendingDirectorOpening)

                case.launched.add(replacement)
                with (patch.object(herdr, "read_conversation", side_effect=conversation),
                      patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", "w1:p9")),
                      patch.object(case.client, "composer", return_value=herdr.ComposerInput("")),
                      patch.object(account, "process_config_dir", return_value=account.ConfiguredClaudeFolder(home)),
                      patch.object(herdr, "launch_prepared_agent", side_effect=AssertionError("another conversation would start")) as launch,
                      patch.object(restart_support, "send_message", return_value={"kind": "sent"}) as send_message,
                      patch.object(quota_state, "no_worker_mode", return_value=False), redirect_stdout(io.StringIO())):
                    if bound:
                        self.assertEqual(shutdown.main(["resume", str(row.id)]), 0)
                    else:
                        result = stop_resume.resume(row.id, why="maintenance")
                        self.assertIsInstance(result, stop_resume.ClaudeUp, result)
                        assert isinstance(result, stop_resume.ClaudeUp)
                        self.assertEqual((result.session_id, result.pane_id), (replacement, "w1:p9"))
                    send_message.assert_not_called()
                    [(pane, confirmed)] = case.client.prompts
                    self.assertEqual(pane, "w1:p9")
                    self.assertEqual(confirmed.text, pending.text)
                    self.assertIn("You are paused: review.", confirmed.text)
                    self.assertEqual(staff.by_id(row.id), replacement_row)
                    self.assertFalse(pending.path.exists())

                    if bound:
                        pause = row.paused
                        assert isinstance(pause, staff.Paused)
                        self.assertEqual(shutdown.main(["resume", str(row.id)]), 0)
                        self.assertEqual(staff.by_id(row.id), replace(replacement_row, paused=staff.Active()))
                        self.assertEqual(case.client.prompts, [(pane, confirmed)])
                        send_message.assert_called_once_with(
                            f"session:{replacement}", "agents lifecycle",
                            "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                            key=pause.resume_key(row.id), recipient_kind=None, once_per_key=True)
                case.start.assert_not_called()
                launch.assert_not_called()

    def test_shutdown_resume_with_an_explicit_target_finishes_a_pending_move_and_reruns_with_one_line(self) -> None:
        for state in ("pending move", "paused account change"):
            with self.subTest(state=state), ExitStack() as scope:
                case = StopResumeTests("runTest")
                _ = scope.callback(case.doCleanups)
                case.setUp()
                continuation = scope.enter_context(patch.object(restart_support, "send_message",
                    return_value={"kind": "sent", "how": "fixture"}))
                _ = scope.enter_context(patch.object(quota_state, "no_worker_mode", return_value=False))
                pause: staff.Paused | staff.Active = staff.Active()
                if state == "pending move":
                    case.start.side_effect = herdr_types.HerdrFailure("cannot start yet")
                    self.assertIsInstance(stop_resume.move("alpha", "claude4", why="limit"), stop_resume.ResumePending)
                    case.start.side_effect = None
                else:
                    parent = fixture_member("showrunner", name="demo")
                    owner = fixture_member("unit", name="alpha", parent=parent.id,
                        runtime_id=case.entry["session_id"],
                        worktree=staff.PresentWorktree(remote.local_machine(), case.root))
                    _ = staff.set_home(owner.id, staff.SessionHome(case.root / ".claude3"))
                    pause = staff.pause(str(owner.id), "review").paused

                    def launch(pane: str, command: list[str], *, terminal: str = "") -> None:
                        case.run_in_pane(pane, command, terminal=terminal)
                        arguments = case._typed(case.start.call_args.args)
                        environment = dict(item.split("=", 1) for item in arguments[:arguments.index("exec")] if "=" in item)
                        publication = pane_record.launch(pane, owner.current_session, str(case.root), environment,
                            ["claude", *arguments[arguments.index("exec") + 2:]])
                        pane_record.write("agents", publication)

                    _ = scope.enter_context(patch.object(case.client, "run_in_pane", side_effect=launch))
                for iteration in range(2):
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        status = shutdown.main(["resume", "alpha", "--why", "finish move", "--to", "claude4"])
                    self.assertEqual(status, 0, errors.getvalue() + output.getvalue())
                    self.assertEqual(len(output.getvalue().splitlines()), 1)
                    if iteration == 0:
                        self.assertIn("Claude is up on claude4", output.getvalue())
                    elif state == "paused account change":
                        self.assertEqual(output.getvalue(), "alpha: active\n")
                    else:
                        self.assertIn("unchanged; Claude runs on claude4", output.getvalue())
                    self.assertNotIn("unchanged", errors.getvalue())
                    if iteration == 0:
                        self.assertNotIn("unchanged", output.getvalue())
                        if state == "pending move":
                            path = moves.latest_request_path(case.entry["session_id"])
                            self.assertTrue(path.exists())
                            with redirect_stdout(io.StringIO()) as shown:
                                self.assertEqual(stop_resume.main(["result"]), 0)
                            self.assertEqual(shown.getvalue(), "No sessions need a move.\n")
                            self.assertFalse(path.exists())
                    if state == "paused account change":
                        current = staff.by_current_session(case.entry["session_id"])
                        assert current is not None
                        self.assertEqual(current.home, staff.SessionHome(case.root / ".claude4"))
                        self.assertEqual(current.resume_pending, staff.NoPendingResume())
                        if iteration == 0:
                            self.assertEqual(current.paused, pause)
                            continuation.assert_not_called()
                        else:
                            self.assertIsInstance(current.paused, staff.Active)
                            assert isinstance(pause, staff.Paused)
                            continuation.assert_called_once_with(
                                f"session:{current.current_session}", "agents lifecycle",
                                "Continue where you stopped. Resume your existing workers. Do not open new workers.",
                                key=pause.resume_key(current.id), recipient_kind=None, once_per_key=True)
                    else:
                        continuation.assert_not_called()

    def test_move_prepares_all_folders_before_the_first_launch(self) -> None:
        self.add_beta()
        other = self.root / "studio"
        other.mkdir()
        pane_record.write("agents", pane_record.launch("w1:p4", "sid-beta", str(other),
            {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3")}, ["claude", "-n", "beta"]))
        target = self.root / ".claude4/.claude.json"
        def start(*_arguments: str) -> str:
            self.assertEqual(set(cast(dict[str, object], json.loads(target.read_text())["projects"])), {str(self.root), str(other)})
            return ""
        self.start.side_effect = start
        with patch.object(herdr, "repository_trust_key", side_effect=Path):
            results = stop_resume.move_sessions(["alpha", "beta"], "claude4", why="limit")
        self.assertEqual(self.start.call_count, 2)
        self.assertTrue(all(isinstance(result, stop_resume.ClaudeUp) for result in results), results)

    def test_failed_batch_trust_write_prevents_start(self) -> None:
        target = self.root / ".claude4/.claude.json"
        atomic_file.write_text_atomic(target, "invalid JSON")
        result, = stop_resume.move_sessions(["alpha"], "claude4", why="limit")
        self.assertIsInstance(result, stop_resume.StopFailed)
        self.assertIn("trust anomaly", str(result))
        self.start.assert_not_called()
        self.assertEqual(target.read_text(), "invalid JSON")

    def test_move_writes_target_trust_before_start(self) -> None:
        target = self.root / ".claude4/.claude.json"
        atomic_file.write_text_atomic(target, json.dumps({"projects": {}, "unrelated": "keep"}))
        def start_after_trust(*arguments: str) -> str:
            self.assertIsInstance(herdr.claude_trust(self.root, target), herdr.Trusted)
            run_scope_preamble(arguments[3])
            command = self._typed(arguments)
            self.assertEqual(command[command.index("exec") + 1], "claude4")
            return ""
        self.start.side_effect = start_after_trust
        with fake_current_scope(self.root / "memory", "target.scope", conf_dir=self.root / "configuration") as updates:
            results = stop_resume.move_sessions(["alpha"], "claude4", why="usage limit")
            self.assertEqual(updates.read_text().splitlines(), [" ".join(
                ["--user", "set-property", "--runtime", "target.scope", *agent_scope.agent_memory_properties(runtime=True)])])
        self.start.assert_called_once()
        result = results[0]
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        assert isinstance(result, stop_resume.ClaudeUp)
        self.assertEqual(json.loads(target.read_text())["unrelated"], "keep")


    def test_a_new_session_herdr_has_no_id_for_is_found_through_the_launches_read_first(self) -> None:
        self.client.rows[0]["agent_session"] = None
        pane_record.record_path("agents").unlink()
        member = fixture_member("producer", name="alpha", runtime_id=self.entry["session_id"],
            worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        _ = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        self.client.process_info = {"shell_pid": 998042, "foreground_process_group_id": 123,
            "foreground_processes": [{"pid": 123, "argv": ["claude"]}]}
        def seed(_session: str, *, select: Callable[[pane_reader.PaneIdentity], bool]) -> int:
            self.assertEqual({pane["pane_id"] for pane in self.client.panes() if select(pane)}, {"w1:p2"})
            pane_record.write("agents", self.entry)
            self.client.process_info = {"shell_pid": 998042, "foreground_process_group_id": 998042,
                "foreground_processes": [{"pid": 998042, "argv": ["zsh"]}]}
            return 0
        unrelated = pane_launch.launch("w9:p9", fixture_runtime_id("unrelated-seed"), str(self.root), {}, ["claude", "-n", "unrelated"])
        pane_record.save("agents", {"w9:p9": unrelated})
        self.seed.side_effect = seed
        def read(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("workspace", "list"):
                return {"workspaces": [{"workspace_id": "w1", "label": "producers"}]}
            return self.pane_result(*arguments, deadline=deadline)
        with patch.object(self.client, "result", side_effect=read):
            self.assertEqual(stop_resume.move_sessions(["alpha"], "claude4", why="limit"),
                             [stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4")])

    def test_launches_are_read_while_claude_runs_before_any_stop(self) -> None:
        order: list[str] = []
        def seed(_session: str, *, select: Callable[[pane_reader.PaneIdentity], bool]) -> int:
            self.assertEqual({pane["pane_id"] for pane in self.client.panes() if select(pane)}, {"w1:p2"})
            order.append("seed")
            return 0
        self.seed.side_effect = seed
        def stop_one(session: str) -> stop_resume.NotRunning:
            order.append("stop")
            return stop_resume.NotRunning(session)
        with patch.object(stop_resume, "_stop", side_effect=stop_one):
            _ = stop_resume.move_sessions(["019b3a40-4250-7000-8000-000000000102", "sid-beta"], "claude4", why="limit")
        self.assertEqual(order, ["seed", "stop", "stop"])
        self.launched.clear()
        self.seed.side_effect = herdr_types.HerdrFailure("no reply")
        self.assertEqual(stop_resume.stop("019b3a40-4250-7000-8000-000000000102"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))

    def test_proof_workspace_refuses_a_stop_outside_its_panes(self) -> None:
        self.signal_guard.stop()
        identity = self.entry["session_id"]
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.client.rows.append({"pane_id": "w2:p1", "workspace_id": "w2", "label": "proof-TEST"})
        def read(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            if arguments[:2] == ("pane", "process-info"):
                self.assertEqual(arguments[-1], "w2:p1")
                return {"process_info": {"foreground_processes": [{"pid": 456}]}}
            return self.client_result(*arguments, deadline=deadline)
        with (patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": "w2"}),
              patch.object(self.client, "result", side_effect=read)):
            result = stop_resume.stop("alpha")
        self.assertIsInstance(result, stop_resume.StopFailed)
        assert isinstance(result, stop_resume.StopFailed)
        self.assertEqual(result.session_id, identity)
        self.assertIn("proof workspace w2", result.reason)
        self.assertIn("pid 123", result.reason)
        self.kill.assert_not_called()

    def test_proof_workspace_refuses_a_pid_in_no_pane(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.client.process_info = {"foreground_processes": [{"pid": 456}]}
        with (patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": "w1"}),
              patch.object(self.client, "result", side_effect=self.client_result)):
            result = stop_resume.stop("alpha")
        self.assertIsInstance(result, stop_resume.StopFailed)
        assert isinstance(result, stop_resume.StopFailed)
        self.assertIn("proof workspace w1", result.reason)
        self.assertIn("pid 123", result.reason)
        self.kill.assert_not_called()

    def test_proof_workspace_allows_a_pid_in_its_pane(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.client.process_info = {"foreground_processes": [{"pid": 123}]}
        with (patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": "w1"}),
              patch.object(self.client, "result", side_effect=self.client_result)):
            result = stop_resume.stop("alpha")
        self.assertEqual(result, stop_resume.Stopped(self.entry["session_id"], 123))
        self.kill.assert_called_once_with(123, signal.SIGTERM)

    def test_stop_without_a_proof_workspace_reads_no_process_info(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with patch.dict(os.environ):
            _ = os.environ.pop("SHUTDOWN_PROOF_WORKSPACE", None)
            _ = os.environ.pop("STAFF_FILE", None)
            _ = os.environ.pop("SHUTDOWN_STATE_DIR", None)
            with patch.object(self.client, "result", side_effect=self.client_result) as read:
                result = stop_resume.stop("alpha")
        self.assertEqual(result, stop_resume.Stopped(self.entry["session_id"], 123))
        self.assertFalse(any(item.args[:2] == ("pane", "process-info") for item in read.call_args_list))
        self.kill.assert_called_once_with(123, signal.SIGTERM)

    def test_proof_workspace_unset_refuses_staff_file_signals(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with patch.dict(os.environ):
            _ = os.environ.pop("SHUTDOWN_PROOF_WORKSPACE", None)
            _ = os.environ.pop("SHUTDOWN_STATE_DIR", None)
            result = stop_resume.stop("alpha")
        self.assertIsInstance(result, stop_resume.StopFailed)
        assert isinstance(result, stop_resume.StopFailed)
        self.assertIn("SHUTDOWN_PROOF_WORKSPACE", result.reason)
        self.kill.assert_not_called()

    def test_proof_workspace_unset_refuses_shutdown_state_signals(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with patch.dict(os.environ):
            _ = os.environ.pop("SHUTDOWN_PROOF_WORKSPACE", None)
            _ = os.environ.pop("STAFF_FILE", None)
            result = stop_resume.stop("alpha")
        self.assertIsInstance(result, stop_resume.StopFailed)
        assert isinstance(result, stop_resume.StopFailed)
        self.assertIn("SHUTDOWN_PROOF_WORKSPACE", result.reason)
        self.kill.assert_not_called()

    def test_proof_workspace_refuses_unreadable_pane_processes(self) -> None:
        self.signal_guard.stop()
        replies: tuple[dict[str, object] | Exception, ...] = (
            {}, {"process_info": {"foreground_processes": [{"pid": 123.0}]}},
            herdr_types.HerdrFailure("pane unavailable"), OSError("herdr unavailable"))
        for reply in replies:
            with self.subTest(reply=reply):
                self.live.return_value = sessions.LiveSessionProcess(123)
                self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
                def read(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                    if arguments[:2] == ("pane", "process-info"):
                        if isinstance(reply, Exception):
                            raise reply
                        return reply
                    return self.client_result(*arguments, deadline=deadline)
                with (patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": "w1"}),
                      patch.object(self.client, "result", side_effect=read)):
                    result = stop_resume.stop("alpha")
                self.assertIsInstance(result, stop_resume.StopFailed)
                assert isinstance(result, stop_resume.StopFailed)
                self.assertIn("proof workspace w1", result.reason)
                self.kill.assert_not_called()

    def test_proof_workspace_checks_membership_again_before_sigkill(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.client.process_info = {"foreground_processes": [{"pid": 123}]}
        def move_pane(_pid: int, _number: int) -> None:
            self.client.rows[0]["workspace_id"] = "w2"
        self.kill.side_effect = move_pane
        with (patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": "w1"}),
              patch.object(self.client, "result", side_effect=self.client_result)):
            result = stop_resume.stop("alpha")
        self.assertIsInstance(result, stop_resume.StopFailed)
        self.kill.assert_called_once_with(123, signal.SIGTERM)

    def test_proof_workspace_does_not_guard_signal_zero(self) -> None:
        self.signal_guard.stop()
        with (patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": "w2"}),
              patch.object(herdr, "Herdr", side_effect=AssertionError("unexpected pane read"))):
            stop_resume._signal_process(123, 0)  # pyright: ignore[reportPrivateUsage]
        self.kill.assert_called_once_with(123, 0)

    def test_proof_workspace_refuses_an_empty_workspace(self) -> None:
        self.signal_guard.stop()
        self.live.return_value = sessions.LiveSessionProcess(123)
        with patch.dict(os.environ, {"SHUTDOWN_PROOF_WORKSPACE": ""}):
            result = stop_resume.stop("alpha")
        self.assertIsInstance(result, stop_resume.StopFailed)
        self.kill.assert_not_called()

    def test_a_move_warning_stopped_by_its_send_limit_writes_one_stop_line(self) -> None:
        tab = herdr.TabSession("w1:p2", "alpha", "w1", "019b3a40-4250-7000-8000-000000000102")
        with (patch.object(stop_resume, "_tab_of", return_value=tab),
              patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("send", 15)),
              patch.object(limit_stops, "record") as stop,
              self.assertRaises(subprocess.TimeoutExpired)):
            stop_resume._warn_session("alpha", "claude3", "quota", 30)  # pyright: ignore[reportPrivateUsage]
        stop.assert_called_once_with(limit_stops.CodeLimit("scripts/agents/stop_resume.py _WARN_SEND_SECONDS"), 15,
                                     "account move warning to alpha")

    def test_stop_sends_term_then_kill_to_the_same_claude_and_only_marks_its_launch_ended(self) -> None:
        self.live.return_value = sessions.LiveSessionProcess(123)
        def signal_delivered(_pid: int, sig: int) -> None:
            if sig == signal.SIGKILL:
                self.live.return_value = sessions.SessionNotLive()
                self.process.return_value = sessions.SessionNotLive()
        self.kill.side_effect = signal_delivered
        group = review_hold.BatchRecipientKey.director(self.entry["session_id"])
        with review_hold.pause_lock(staff.StaffId(group.value)):
            before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with patch.object(limit_stops, "record") as stop:
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped("019b3a40-4250-7000-8000-000000000102", 123))
        stop.assert_called_once_with(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), 2.0,
                                     "session 019b3a40-4250-7000-8000-000000000102 (pid 123) still ran after SIGTERM")
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
        self.assertTrue(all(0 < invocation.args[0] <= 0.1
                            for invocation in cast(Mock, cast(Mock, self.wait.return_value).wait).call_args_list))
        launch_path = pane_record.record_path("agents")
        expected = cast(dict[str, dict[str, object]], json.loads(before[launch_path]))
        expected["w1:p2"]["ended"] = True
        self.assertEqual(json.loads(launch_path.read_bytes()), expected)
        after = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(set(after), set(before))
        self.assertEqual({path: content for path, content in after.items() if path != launch_path},
                         {path: content for path, content in before.items() if path != launch_path})
        self.start.assert_not_called()

    def test_stop_does_not_kill_an_exited_or_replaced_process(self) -> None:
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.assertEqual(stop_resume.stop("019b3a40-4250-7000-8000-000000000102"), stop_resume.Stopped("019b3a40-4250-7000-8000-000000000102", 123))
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])

    def test_stop_never_reports_success_for_a_live_process_in_either_runtime(self) -> None:
        identity = self.entry["session_id"]
        for kind in ("claude", "codex"):
            with (self.subTest(kind=kind),
                  patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation(kind, (123,)))):
                self.kill.reset_mock()
                self.clock.elapsed = 0
                targets: list[staff.SessionProcessGeneration] = []
                result = stop_resume.stop(identity, on_target=targets.append)
                self.assertIsInstance(result, stop_resume.StopFailed)
                self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
                self.assertEqual(targets, [staff.SessionProcessGeneration(123, "generation-1")])

    def test_stop_refuses_launch_evidence_even_when_a_caller_says_live(self) -> None:
        identity = self.entry["session_id"]
        with (patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (123,))),
              patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.LaunchArgument(identity), "generation-1", {}))):
            result = stop_resume.stop(identity)
        self.assertIsInstance(result, stop_resume.StopFailed)
        assert isinstance(result, stop_resume.StopFailed)
        self.assertIn("launch argument does not prove", result.reason)
        self.kill.assert_not_called()

    def test_stop_unknown_never_reports_stopped_or_sends_a_signal(self) -> None:
        identity = self.entry["session_id"]
        for kind in ("Claude", "Codex"):
            with (self.subTest(kind=kind), redirect_stderr(io.StringIO()) as output,
                  patch.object(herdr, "read_conversation", return_value=herdr.UnknownConversation(
                      f"test-tab ({kind} conversation unknown)"))):
                result = stop_resume.stop(identity)
            self.assertIsInstance(result, stop_resume.StopFailed)
            self.kill.assert_not_called()
            self.assertEqual(output.getvalue(), "")
            assert isinstance(result, stop_resume.StopFailed)
            self.assertIn("test-tab", result.reason)

    def test_codex_release_keeps_an_unknown_native_process_unproved(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "worker", "alpha", staff.STAFF_ROOT, current_session=identity)
        unknown = "pid 998071 (Codex thread unknown)"
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[]),
              patch.object(runtime_sessions, "session_liveness", return_value=runtime_sessions.SessionNotLive()),
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, (unknown,))),
              redirect_stderr(io.StringIO()) as output):
            result = stop_resume.release_source(row, staff.CodexBackend(self.root / "codex"))
        self.assertIsInstance(result, SourceReleaseUnknown)
        assert isinstance(result, SourceReleaseUnknown)
        self.assertIn(unknown, result.reason)
        self.assertEqual(output.getvalue(), "")
        self.kill.assert_not_called()

    def test_source_release_confirms_the_native_process_exit(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "worker", "alpha", staff.STAFF_ROOT, current_session=identity)
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        result = stop_resume.release_source(row, staff.ClaudeBackend())
        self.assertIsInstance(result, SourceReleased)
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])

    def test_switch_source_release_keeps_its_fence_through_an_unproved_stop(self) -> None:
        identity = self.entry["session_id"]
        row = fixture_member("test_producer", name="i1716-gomez-2-stop-source", runtime_id=identity)
        row = staff.publish_owner(row, row.current_session, "claude", remote.local_machine(),
                                  started_at=datetime.now(timezone.utc))
        fenced = staff.fence_switch_owner(row)
        with patch.object(herdr, "read_conversation", return_value=herdr.UnknownConversation("Fixture terminal is unknown.")):
            refused = stop_resume.release_source(fenced, staff.ClaudeBackend())
        self.assertIsInstance(refused, SourceReleaseUnknown)
        assert isinstance(refused, SourceReleaseUnknown)
        self.assertIn("Fixture terminal is unknown.", refused.reason)
        self.assertEqual(staff.by_id(row.id), fenced)
        self.kill.assert_not_called()
        self.start.assert_not_called()

        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.assertIsInstance(stop_resume.release_source(fenced, staff.ClaudeBackend()), SourceReleased)
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])
        self.assertEqual(staff.by_id(row.id), fenced)
        self.assertIsInstance(staff.resolve_owner(staff.snapshot(), row.id), staff.OwnerFenced)
        self.assertEqual(shutdown_record.read(), [])

    def test_set_model_switch_restores_a_real_peer_revision_for_a_unit(self) -> None:
        self.check_unit_switch_preflight(refuse=False)

    def test_set_model_switch_refuses_preflight_before_fencing_the_unit(self) -> None:
        self.check_unit_switch_preflight(refuse=True)

    def check_unit_switch_preflight(self, *, refuse: bool) -> None:
        from scripts.agents import set_model
        from scripts.lib.conf_fixture import APPROVED_MODEL_PROFILES

        machine = remote.local_machine()
        parent = fixture_member("test_showrunner", name="i1716-gomez-13-peer-showrunner")
        unit = fixture_member("test_unit", name="i1716-gomez-13-peer-unit-director", parent=parent.id,
                              worktree=staff.PresentWorktree(machine, self.root))
        unit = staff.set_home(unit.id, staff.SessionHome(self.root / ".claude3"))
        unit = staff.publish_owner(unit, unit.current_session, "claude", machine, started_at=datetime.now(timezone.utc))
        run = self.root / "unit-open-run"
        run.mkdir()
        pass_record.write_state(run, {"run_id": str(uuid4()), unit_runs.OWNER_FIELD: unit.id, "open_phases": []})
        unit = staff.set_run(unit.id, staff.OpenRun(run))
        registry = models_registry.registry_path()
        _ = write_registry(registry, {'roles': {'unit': 'claude:opus:high'}},
                           base_text=registry.read_text() + APPROVED_MODEL_PROFILES)
        self.select_launch_account("workers", "codex2")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        scope = set_model.ProfileMoveScope("units", f"{parent.name}/{unit.name}")
        target = set_model.ProfileMoveTarget("gpt-test", "high", account.label)
        request = unit.name + "-request"
        peer = ProfileSwitchRevision(self)
        if refuse:
            peer.refuse_preflight.add(unit.id)
        claims = moves.read_member_move_claims(unit.id)
        with (peer.connected((unit,)), patch.object(accounts, "check_profile_switch_account", return_value=account)):
            preview = set_model.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)
            result = set_model.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(peer.preflight_attempts, [frozenset({unit.id})])
            if refuse:
                self.assertEqual((result.exit_code, result.report.get("status")), (1, "pending"), result.report)
                outcome, = result.report.get("members", [])
                self.assertIn("Fixture preflight refused.", outcome["reason"])
                self.assertEqual(staff.authority_snapshot().by_id(unit.id), unit)
                self.assertEqual(moves.read_member_move_claims(unit.id), claims)
                self.assertEqual((peer.stopped, peer.export_attempts, peer.started), ([], [], []))
                return
            self.assertEqual((result.exit_code, result.report.get("status")), (0, "confirmed"), result.report)
            _ = peer.assert_revision(result.report.get("operation_id", ""), (unit,))
            published = staff.authority_snapshot().by_id(unit.id)
            assert published is not None
            self.assertEqual(published.run, staff.OpenRun(run))

    def test_retry_exports_a_reserved_switch_without_a_revision(self) -> None:
        self.check_retry_exports_saved_switch(stop_resume.ProfileSwitchStep.PANE_RESERVED)

    def test_retry_exports_a_proved_switch_without_a_revision(self) -> None:
        self.check_retry_exports_saved_switch(stop_resume.ProfileSwitchStep.DESTINATION_PROVED)

    def test_deferred_profile_switch_recovers_from_stopped_and_removes_the_old_journal(self) -> None:
        self.set_test_accounts()
        name = "i1716-gomez-15-deferred-switch"
        machine = remote.local_machine()
        member = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        previous, operation = uuid4().hex, uuid4().hex
        revision = "fixture revision"
        root = shutdown_state_root() / "profile-switches"
        key = moves.native_row_key(member.id)
        old_path = root / moves.native_row_key(previous) / key
        new_path = root / moves.native_row_key(operation) / key
        peer = ProfileSwitchRevision(self)
        with (peer.connected((member,)), patch.object(accounts, "check_profile_switch_account", return_value=account)):
            stopped = stop_resume.stop_profile_switch(member, staff.authority_snapshot(), target, account.label,
                previous, revision, original, publish_profile=lambda: None, verify_profile=lambda: None,
                restore_profile=lambda: self.fail("The switch restored the source profile."),
                pin_account=False, retain_claim=False)
            assert isinstance(stopped, stop_resume.ProfileSwitchStopped), stopped
            saved = stop_resume.ProfileSwitchJournal.read(old_path, member)
            self.assertIs(saved.step, stop_resume.ProfileSwitchStep.STOPPED)
            work = old_path.with_suffix(".work.json").read_text(encoding="utf-8")
            admitted = moves.read_member_move_claims(member.id).admitted
            assert isinstance(admitted, moves.MemberMoveClaim), admitted
            self.assertEqual(admitted.request.operation, previous)

            record = staff.authority_snapshot()
            fenced = record.by_id(member.id)
            assert fenced is not None
            recovered = stop_resume.stop_profile_switch(fenced, record, target, account.label, operation, revision,
                original, previous_operation=previous, pin_account=False, retain_claim=False,
                publish_profile=lambda: self.fail("Retry published the profile."),
                verify_profile=lambda: self.fail("Retry checked the source profile."),
                restore_profile=lambda: self.fail("Retry restored the source profile."))
            assert isinstance(recovered, stop_resume.ProfileSwitchStopped), recovered
            self.assertTrue(recovered.needs_export)
            self.assertEqual(stop_resume.ProfileSwitchJournal.read(new_path, member), saved)
            self.assertEqual(new_path.with_suffix(".work.json").read_text(encoding="utf-8"), work)
            self.assertEqual(moves.read_member_move_claims(member.id).admitted,
                             replace(admitted, request=replace(admitted.request, operation=operation)))

            stop_resume.export_profile_switch(operation, (member.id,))
            result = recovered.start()
            self.assertIsInstance(result, stop_resume.ProfileSwitchConfirmed)
            _ = peer.assert_revision(operation, (member,))

        self.assertEqual(peer.stopped, [member.current_session])
        self.assertEqual(peer.preflight_attempts, [frozenset({member.id})])
        self.assertEqual(peer.export_attempts, [(operation, frozenset({member.id}))])
        self.assertIs(stop_resume.ProfileSwitchJournal.read(new_path, member).step,
                      stop_resume.ProfileSwitchStep.WORK_CONFIRMED)
        self.assertFalse(old_path.exists())

    def test_a_switch_to_claude_publishes_its_session_id_in_the_real_staff_record(self) -> None:
        machine = remote.local_machine()
        source = fixture_member("test_producer", name="i1716-l6005-switch", runtime_id=str(uuid4()),
                                worktree=staff.PresentWorktree(machine, self.root))
        source = staff.set_home(source.id, staff.SessionHome(self.root / ".codex1"))
        at = datetime.now(timezone.utc)
        source = staff.publish_owner(source, source.current_session, "codex", machine, started_at=at)
        target = models_registry.LaunchSettings("claude", "opus", "high", "")
        account = accounts.NamedAccount("claude3", self.root / ".claude3")
        operation = sha256(source.name.encode()).hexdigest()[:32]
        with patch.object(accounts, "check_profile_switch_account", return_value=account):
            launch, repeat = (restart.prepare_profile_switch(source, staff.authority_snapshot(), target, account.label, operation)
                              for _attempt in range(2))
        identity = staff.native_id(launch.arguments[launch.arguments.index("--session-id") + 1])
        self.assertEqual(repeat, launch)
        self.assertEqual(UUID(identity).version, 4)
        self.assertIn(UUID(identity).hex[:12], launch.title)
        with (patch.object(staff, "_default_file", return_value=staff.record_path()),
              patch.object(staff, "_under_test_root", return_value=False)):
            fenced = staff.fence_switch_owner(source)
            published = staff.publish_switch_owner(fenced, identity, staff.NativeOwnerStart("claude", machine, at), home=launch.home)
        self.assertEqual(published.current_session, identity)

    def test_retry_preserves_the_successor_of_a_main_profile_switch(self) -> None:
        machine = remote.local_machine()
        name = "i1716-gomez-14-main-successor"
        source = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, self.root))
        source = staff.set_home(source.id, staff.SessionHome(self.root / ".claude3"))
        at = datetime.now(timezone.utc)
        source = staff.publish_owner(source, source.current_session, "claude", machine, started_at=at)
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(name.encode()).hexdigest()[:32]
        request = moves.MemberMoveRequest(operation, "fixture revision", account.label, moves.ProfileFamilyMove.SWITCH)
        pane = "w1:p6"
        identity = staff.native_id(fixture_runtime_id(name + "-destination"))
        proof = staff.NativeOwnerStart("codex", machine, at)
        destination = restart.ProvedSwitchDestination(identity, pane, proof)
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(source.id)

        with patch.object(accounts, "check_profile_switch_account", return_value=account):
            launch = restart.prepare_profile_switch(source, staff.authority_snapshot(), target, account.label, operation)
            work = restart.export_profile_work(launch)
            _ = moves.queue_member_move(source.id, request)
            self.assertIsInstance(moves.admit_member_move(source.id, request, request.revision), moves.MemberMoveClaim)
            fenced = staff.fence_switch_owner(source)
            published = staff.publish_switch_owner(fenced, identity, proof, home=launch.home)
            journal = stop_resume.ProfileSwitchJournal(fenced, at, stop_resume.ProfileSwitchStep.DESTINATION_PROVED,
                                                       pane=pane, destination=identity, account_applied=True)
            save_main_switch_journal(path, journal)
            atomic_file.write_text_atomic(path.with_suffix(".work.json"), json.dumps(work))
            native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {})
            foreground = herdr.ForegroundLaunch(native, 123, str(self.root), ["codex"])

            with (patch.object(state_backup_peer, "preflight_for_switch") as preflight,
                  patch.object(state_backup_peer, "export_for_switch") as export,
                  patch.object(state_backup_peer, "restore_for_switch") as restore,
                  patch.object(staff, "fence_switch_owner") as fence,
                  patch.object(stop_resume, "stop") as stop,
                  patch.object(restart, "profile_switch_pane") as reserve,
                  patch.object(self.client, "command_terminal", return_value="fixture-terminal"),
                  patch.object(self.client, "foreground_launch", return_value=foreground),
                  patch.object(restart, "start_profile_destination", return_value=destination) as observe,
                  patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(at)) as resume):
                result = stop_resume.switch_profile(published, staff.authority_snapshot(), target, account.label,
                    operation, request.revision, original, publish_profile=lambda: self.fail("Retry published the profile."),
                    verify_profile=lambda: self.fail("Retry checked the source profile."),
                    restore_profile=lambda: self.fail("Retry restored the source profile."))

        self.assertEqual(result, stop_resume.ProfileSwitchConfirmed(published))
        self.assertEqual(staff.authority_snapshot().by_id(source.id), published)
        for call in (preflight, export, restore, fence, stop, reserve):
            call.assert_not_called()
        observe.assert_called_once()
        resume.assert_called_once()
        self.assertIs(stop_resume.ProfileSwitchJournal.read(path, source).step, stop_resume.ProfileSwitchStep.WORK_CONFIRMED)
        self.assertIs(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def check_retry_exports_saved_switch(self, step: stop_resume.ProfileSwitchStep) -> None:
        name = "i1716-gomez-13-export-" + step.name.lower().replace("_", "-")
        machine = remote.local_machine()
        member = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(name.encode()).hexdigest()[:32]
        pane = f"pane-{member.id}"
        destination = staff.native_id(fixture_runtime_id(name + "-peer-destination"))
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        peer = ProfileSwitchRevision(self)
        with (peer.connected((member,)),
              patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              patch.object(restart, "profile_switch_pane") as reserve):
            stopped = stop_resume.stop_profile_switch(member, staff.authority_snapshot(), target, account.label,
                operation, "fixture revision", original, publish_profile=lambda: None, verify_profile=lambda: None,
                restore_profile=lambda: None, pin_account=False, retain_claim=False)
            assert isinstance(stopped, stop_resume.ProfileSwitchStopped), stopped
            self.assertEqual(peer.stopped, [member.current_session])
            saved = stop_resume.ProfileSwitchJournal.read(path, member)
            self.assertIs(saved.step, stop_resume.ProfileSwitchStep.STOPPED)
            journal = replace(saved, step=step, pane=pane, herdr_session=self.client.session,
                              terminal_id="fixture-terminal", launch_marker="fixture",
                              destination=destination if step is stop_resume.ProfileSwitchStep.DESTINATION_PROVED else "")
            journal.save(path)
            self.assertEqual(peer.staged_revisions(), [])
            self.assertFalse(journal.exported)

            fenced = staff.authority_snapshot().by_id(member.id)
            assert fenced is not None
            result = stop_resume.switch_profile(fenced, staff.authority_snapshot(), target, account.label,
                operation, "fixture revision", original, publish_profile=lambda: self.fail("Retry published the profile."),
                verify_profile=lambda: self.fail("Retry checked the source profile."),
                restore_profile=lambda: self.fail("Retry restored the source profile."))
            assert isinstance(result, stop_resume.ProfileSwitchConfirmed), result
            self.assertEqual(result.member.current_session, destination)
            reserve.assert_not_called()
            self.assertEqual(peer.preflight_attempts, [frozenset({member.id})])
            self.assertEqual(peer.export_attempts, [(operation, frozenset({member.id}))])
            _ = peer.assert_revision(operation, (member,))
            confirmed = stop_resume.ProfileSwitchJournal.read(path, member)
            self.assertEqual((confirmed.step, confirmed.pane, confirmed.exported),
                             (stop_resume.ProfileSwitchStep.WORK_CONFIRMED, pane, True))

    def test_peer_restore_refusal_keeps_the_proved_switch_fenced_until_retry(self) -> None:
        machine = remote.local_machine()
        name = "i1716-gomez-10-peer-restore"
        member = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(name.encode()).hexdigest()[:32]
        destination = staff.native_id(fixture_runtime_id(name + "-destination"))
        peer = ProfileSwitchPeer(self.root)
        peer.refusal = "Fixture peer evidence is unavailable."
        proofs: list[restart.ProvedSwitchDestination] = []
        publications: list[staff.StaffId] = []
        publish_owner = staff.publish_switch_owner

        def start(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            proof = restart.ProvedSwitchDestination(destination, pane, staff.NativeOwnerStart("codex", machine, started_at))
            proofs.append(proof)
            peer.prove(member.id, proof, launch.home)
            return proof

        def publish(fenced: staff.StaffRow, identity: staff.StaffId, proof: staff.NativeOwnerStart, *,
                    home: staff.SessionHome,
                    code_mode: staff.CodeMode | staff.NoCodeMode | staff.UnchangedCodeMode = staff.UnchangedCodeMode.CURRENT
                    ) -> staff.StaffRow:
            self.assertEqual(peer.imports, [(operation, member.id), (operation, member.id)])
            self.assertEqual((identity, proof), (destination, proofs[0].proof))
            self.assertEqual((peer.root / "restored-run" / f"{operation}.txt").read_text(),
                             peer.revisions[operation].revision.digest)
            if isinstance(staff.resolve_owner(staff.snapshot(), member.id), staff.OwnerFenced):
                publications.append(identity)
            return publish_owner(fenced, identity, proof, home=home, code_mode=code_mode)

        def switch() -> stop_resume.ProfileSwitchConfirmed | stop_resume.ProfileSwitchPending | stop_resume.ProfileSwitchRolledBack:
            current = staff.by_id(member.id)
            assert current is not None
            return stop_resume.switch_profile(current, staff.snapshot(), target, account.label, operation,
                "fixture revision", original, publish_profile=lambda: None, verify_profile=lambda: None,
                restore_profile=lambda: None)

        with (peer.connected(), patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(member.current_session, 123)) as stop,
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(restart, "profile_switch_pane", return_value="w1:p6") as reserve,
              patch.object(self.client, "command_terminal", return_value="fixture-terminal"),
              patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch.object(staff, "publish_switch_owner", side_effect=publish),
              patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc))) as resume):
            self.assertEqual(switch(), stop_resume.ProfileSwitchPending(peer.refusal))
            fenced = staff.by_id(member.id)
            assert fenced is not None
            self.assertEqual((fenced.current_session, fenced.owner_receipts), (member.current_session, member.owner_receipts))
            self.assertIsInstance(staff.resolve_owner(staff.snapshot(), member.id), staff.OwnerFenced)
            self.assertEqual(peer.imports, [(operation, member.id)])
            self.assertEqual(publications, [])
            resume.assert_not_called()
            claim = moves.read_member_move_claims(member.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertEqual(claim.request.operation, operation)
            peer.refusal = ""
            confirmed = switch()
            self.assertIsInstance(confirmed, stop_resume.ProfileSwitchConfirmed, confirmed)
            self.assertEqual(switch(), confirmed)

        first, retry = proofs
        self.assertEqual(first, retry)
        self.assertEqual(publications, [destination])
        stop.assert_called_once_with(member.current_session, "claude")
        reserve.assert_called_once()
        resume.assert_called_once()
        self.assertIs(moves.read_member_move_claims(member.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_profile_switch_rollback_leaves_a_replacement_in_the_saved_pane(self) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-rollback-replacement",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        at = datetime.now(timezone.utc)
        source = staff.fence_switch_owner(staff.publish_owner(member, member.current_session, "claude", machine, started_at=at))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        operation = sha256(member.name.encode()).hexdigest()[:32]
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        pane = "w1:p6"
        destination = staff.native_id(fixture_runtime_id(member.name + "-destination"))
        unrelated = staff.native_id(fixture_runtime_id(member.name + "-unrelated"))
        journal = stop_resume.ProfileSwitchJournal(source, at, stop_resume.ProfileSwitchStep.ROLLBACK_RESERVED,
            pane=pane, destination=destination, herdr_session=self.client.session, terminal_id="fixture-terminal")
        journal.save(path)
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(unrelated), "fixture", {})
        foreground = herdr.ForegroundLaunch(native, 124, str(self.root), ["codex"])
        self.assertIsNone(staff.authority_snapshot().by_current_session(unrelated))
        with (patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (123,))),
              patch.object(self.client, "command_terminal", return_value="fixture-terminal"),
              patch.object(self.client, "foreground_launch", return_value=foreground) as observe,
              patch.object(stop_resume, "stop") as stop,
              patch.object(restart, "start_profile_destination") as start):
            result = stop_resume.switch_profile(source, staff.authority_snapshot(), target, "codex1", operation,
                "fixture revision", original, publish_profile=lambda: self.fail("Rollback published a profile."),
                verify_profile=lambda: self.fail("Rollback checked the source profile."),
                restore_profile=lambda: self.fail("Rollback restored the source profile."))
        self.assertEqual(result, stop_resume.ProfileSwitchPending(
            "the rollback destination does not match the saved pane and native ID"))
        observe.assert_called_once_with(pane, "codex")
        stop.assert_not_called()
        start.assert_not_called()
        self.assertEqual(stop_resume.ProfileSwitchJournal.read(path, source), journal)

        legacy = replace(journal, version=0, herdr_session="", terminal_id="")
        legacy.save(path)
        with (patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (123,))),
              patch.object(self.client, "foreground_launch") as observe,
              patch.object(stop_resume, "stop") as stop):
            result = stop_resume.switch_profile(source, staff.authority_snapshot(), target, "codex1", operation,
                "fixture revision", original, publish_profile=lambda: self.fail("Rollback published a profile."),
                verify_profile=lambda: self.fail("Rollback checked the source profile."),
                restore_profile=lambda: self.fail("Rollback restored the source profile."))
        self.assertEqual(result, stop_resume.ProfileSwitchPending(
            "the rollback destination does not match the saved pane and native ID: the switch has no proved destination pane"))
        observe.assert_not_called()
        stop.assert_not_called()

    def test_profile_switch_rollback_requires_the_legacy_successor_receipt(self) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-rollback-receipt",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        at = datetime.now(timezone.utc)
        source = staff.fence_switch_owner(staff.publish_owner(member, member.current_session, "claude", machine, started_at=at))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        destination = staff.native_id(fixture_runtime_id(member.name + "-destination"))
        current = staff.publish_switch_owner(source, destination,
            staff.NativeOwnerStart("codex", machine, at + timedelta(seconds=1)), home=staff.SessionHome(self.root / ".codex1"))
        operation = sha256(member.name.encode()).hexdigest()[:32]
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        journal = stop_resume.ProfileSwitchJournal(source, at, stop_resume.ProfileSwitchStep.ROLLBACK_RESERVED,
            pane="w1:p6", destination=destination, rollback_owner=current, version=0)
        journal.save(path)

        with (patch.object(staff, "fence_switch_owner") as fence,
              patch.object(herdr, "read_conversation") as read,
              patch.object(restart, "start_profile_destination") as start):
            result = stop_resume.switch_profile(current, staff.authority_snapshot(), target, "codex1", operation,
                "fixture revision", original, publish_profile=lambda: self.fail("Rollback published a profile."),
                verify_profile=lambda: self.fail("Rollback checked the source profile."),
                restore_profile=lambda: self.fail("Rollback restored the source profile."))
        self.assertEqual(result, stop_resume.ProfileSwitchPending("the legacy successor has no ownership receipt"))
        self.assertEqual(staff.authority_snapshot().by_id(member.id), current)
        self.assertEqual(stop_resume.ProfileSwitchJournal.read(path, member), journal)
        for action in (fence, read, start):
            action.assert_not_called()

    def test_profile_switch_checks_the_destination_before_fencing_its_successor(self) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-rollback-proof",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        at = datetime.now(timezone.utc)
        source = staff.fence_switch_owner(staff.publish_owner(member, member.current_session, "claude", machine, started_at=at))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        destination = staff.native_id(fixture_runtime_id(member.name + "-destination"))
        unrelated = staff.native_id(fixture_runtime_id(member.name + "-unrelated"))
        current = staff.publish_switch_owner(source, destination, staff.NativeOwnerStart("codex", machine, at),
                                             home=staff.SessionHome(self.root / ".codex1"))
        operation = sha256(member.name.encode()).hexdigest()[:32]
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        journal = stop_resume.ProfileSwitchJournal(source, at, stop_resume.ProfileSwitchStep.ROLLBACK_RESERVED,
            pane="w1:p6", destination=destination, rollback_owner=current, herdr_session=self.client.session,
            terminal_id="fixture-terminal")
        journal.save(path)
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(unrelated), "fixture", {})
        foreground = herdr.ForegroundLaunch(native, 124, str(self.root), ["codex"])

        with (patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (123,))),
              patch.object(self.client, "command_terminal", return_value="fixture-terminal"),
              patch.object(self.client, "foreground_launch", return_value=foreground) as observe,
              patch.object(staff, "fence_switch_owner") as fence,
              patch.object(stop_resume, "stop") as stop):
            result = stop_resume.switch_profile(current, staff.authority_snapshot(), target, "codex1", operation,
                "fixture revision", original, publish_profile=lambda: self.fail("Rollback published a profile."),
                verify_profile=lambda: self.fail("Rollback checked the source profile."),
                restore_profile=lambda: self.fail("Rollback restored the source profile."))
        self.assertEqual(result, stop_resume.ProfileSwitchPending(stop_resume.ROLLBACK_PANE_MISMATCH))
        self.assertEqual(staff.authority_snapshot().by_id(member.id), current)
        observe.assert_called_once_with(journal.pane, "codex")
        fence.assert_not_called()
        stop.assert_not_called()

    def test_profile_switch_rollback_checks_terminal_and_foreground_before_each_signal(self) -> None:
        identity = staff.native_id(fixture_runtime_id("destination"))
        native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {})
        pane = restart.ProfileSwitchPane(self.client.session, "w1:p6", "fixture-terminal")
        foreground = herdr.ForegroundLaunch(native, 124, str(self.root), ["codex"])
        for signal_to_block in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal_to_block=signal_to_block), ExitStack() as stack:
                terminal = stack.enter_context(patch.object(self.client, "command_terminal", return_value=pane.terminal))
                observe = stack.enter_context(patch.object(self.client, "foreground_launch", return_value=foreground))
                if signal_to_block == signal.SIGTERM:
                    observe.return_value = replace(foreground, pid=125)

                def change_terminal(_pid: int, _signal: int) -> None:
                    terminal.return_value = "other-terminal"

                signalled = stack.enter_context(patch.object(stop_resume, "_signal_process", side_effect=change_terminal))
                _ = stack.enter_context(patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (124,))))
                _ = stack.enter_context(patch.object(pane_reader, "native_process", return_value=native))
                _ = stack.enter_context(patch.object(herdr, "check_native_target", return_value=True))
                _ = stack.enter_context(patch.object(stop_resume, "_same_process", return_value=True))
                _ = stack.enter_context(patch.object(stop_resume, "stop_grace_seconds", return_value=0.0))
                _ = stack.enter_context(patch.object(limit_stops, "record"))
                rollback = stop_resume.ProfileRollbackTarget(self.client, pane, foreground)
                token = stop_resume._profile_rollback_target.set(rollback)  # pyright: ignore[reportPrivateUsage]
                try:
                    result = stop_resume.stop(identity, "codex", exact_native=True)
                finally:
                    stop_resume._profile_rollback_target.reset(token)  # pyright: ignore[reportPrivateUsage]
                assert isinstance(result, stop_resume.StopFailed), result
                self.assertIn(stop_resume.ROLLBACK_PANE_MISMATCH, result.reason)
                self.assertEqual(signalled.call_args_list, [] if signal_to_block == signal.SIGTERM else [call(124, signal.SIGTERM)])

    def test_profile_switch_source_stop_has_no_fallback_when_staff_lookup_misses(self) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-source-miss",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        at = datetime.now(timezone.utc)
        source = staff.fence_switch_owner(staff.publish_owner(member, member.current_session, "claude", machine, started_at=at))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(member.name.encode()).hexdigest()[:32]
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        journal = stop_resume.ProfileSwitchJournal(source, at, stop_resume.ProfileSwitchStep.FENCED)
        journal.save(path)
        _ = path.with_suffix(".work.json").write_text("{}")
        snapshot = staff.authority_snapshot()
        replacement = replace(source, id=staff.StaffId(fixture_runtime_id("replacement row")),
                              name=source.current_session, current_session=staff.native_id(fixture_runtime_id("replacement native")))
        absent = staff.StaffSnapshot((replacement,))
        with (patch.object(staff, "authority_snapshot", return_value=snapshot),
              patch.object(staff, "initial_snapshot", return_value=absent),
              patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "preflight_profile_switch"),
              patch.object(stop_resume, "stop_target", return_value=replacement.current_session) as fallback,
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))) as read,
              patch.object(stop_resume, "_signal_process") as signal_process):
            result = stop_resume.switch_profile(source, snapshot, target, account.label, operation,
                "fixture revision", original, publish_profile=lambda: self.fail("Retry published the profile."),
                verify_profile=lambda: self.fail("Retry checked the source profile."),
                restore_profile=lambda: self.fail("Retry restored the source profile."))
        self.assertEqual(result, stop_resume.ProfileSwitchPending("the fenced source changed before the stop"))
        fallback.assert_not_called()
        read.assert_not_called()
        signal_process.assert_not_called()
        self.assertEqual(stop_resume.ProfileSwitchJournal.read(path, source), journal)

    @contextmanager
    def profile_pane_sessions(self) -> Generator[None]:
        """Use the fixture sessions for the native scan and keep tab titles in memory."""
        def sessions_in_pane(row: dict[str, object], _run: pane_reader.PaneEvidenceRun) -> frozenset[str]:
            identity = pane_reader.pane_session(row)
            return frozenset({identity}) if identity else frozenset()

        with (patch.object(self.client, "_row_pane_sessions", side_effect=sessions_in_pane),
              patch.object(self.client, "order_tabs"), patch.object(self.client, "save_layout")):
            yield

    def test_live_members_change_program_in_both_directions(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind):
                world = LiveSwitchWorld(self, kind, "claude", name=f"l2400-both-{kind}")
                first = world.member.current_session
                with world.connected():
                    moved = world.switch("codex", f"{kind} first")
                    assert isinstance(moved, stop_resume.ProfileSwitchConfirmed), moved
                    second = moved.member.current_session
                    world.assert_settled(second, "codex")
                    self.assertEqual(world.switch("codex", f"{kind} first"), moved)
                    returned = world.switch("claude", f"{kind} second")
                    assert isinstance(returned, stop_resume.ProfileSwitchConfirmed), returned
                    world.assert_settled(returned.member.current_session, "claude")
                self.assertEqual(world.stopped, [first, second])
                self.assertEqual(len({first, second, returned.member.current_session}), 3)
                self.assertEqual([launch.settings.kind for launch in world.launches], ["codex", "claude"])

    def test_a_live_switch_continues_after_a_stop_at_each_end_step(self) -> None:
        points = ((staff, "record_switch_source"), (staff, "fence_switch_owner"), (stop_resume, "stop"),
                  (staff, "publish_switch_owner"), (staff, "end_live_switch"), (moves, "finish_member_move"))
        for index, (module, name) in enumerate(points):
            for after in (False, True):
                with self.subTest(point=name, after=after):
                    world = LiveSwitchWorld(self, "unit", "claude", name=f"l2400-stop-{index}-{after}")
                    operation = f"{name} {after}"
                    with world.connected():
                        real = cast(Callable[..., object], getattr(module, name))

                        def interrupt(*arguments: object, **options: object) -> object:
                            if after:
                                _ = real(*arguments, **options)
                            raise SystemExit("Fixture stop.")

                        with patch.object(module, name, side_effect=interrupt), self.assertRaisesRegex(SystemExit, "Fixture stop"):
                            _ = world.switch("codex", operation)
                        result = world.switch("codex", operation)
                        assert isinstance(result, stop_resume.ProfileSwitchConfirmed), result
                        world.assert_settled(result.member.current_session, "codex")
                    self.assertEqual(len(world.launches), 1)

    def check_unconfirmed_way_back(self, world: LiveSwitchWorld, source: staff.NativeFamily) -> None:
        target: staff.NativeFamily = "codex" if source == "claude" else "claude"
        old = world.member.current_session
        world.refuse_start.add(target)
        world.unconfirmed.add(source)
        with world.connected():
            result = world.switch(target, world.member.name)
            assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
            label = world.account(source).label
            self.assertEqual(result.reason, f"Fixture session remained at its shell. The old session is back on {label}. " +
                             "Its first prompt is not confirmed.")
            world.assert_settled(old, source)
            self.assertEqual(world.restored, [world.member.name])
            self.assertEqual(world.switch(target, world.member.name), result)
            world.refuse_start.clear()
            second = world.switch(target, world.member.name + " again")
            assert isinstance(second, stop_resume.ProfileSwitchConfirmed), second
            world.assert_settled(second.member.current_session, target)

    def test_a_live_way_back_ends_without_a_confirmed_first_prompt(self) -> None:
        sources: tuple[staff.NativeFamily, ...] = ("codex", "claude")
        for kind in LIVE_DIRECTOR_KINDS:
            for source in sources:
                with self.subTest(kind=kind, source=source):
                    self.check_unconfirmed_way_back(
                        LiveSwitchWorld(self, kind, source, name=f"l2400-back-{kind}-{source}"), source)

    def test_a_test_way_back_ends_without_a_confirmed_first_prompt(self) -> None:
        self.check_unconfirmed_way_back(LiveSwitchWorld(self, "test_producer", "claude", name="l2400-back-test"), "claude")

    def test_a_live_way_back_stays_open_until_the_old_session_starts(self) -> None:
        world = LiveSwitchWorld(self, "unit", "claude", name="l2400-back-open")
        old = world.member.current_session
        world.refuse_start |= {"claude", "codex"}
        with world.connected():
            pending = world.switch("codex", "open way back")
            self.assertIsInstance(pending, stop_resume.ProfileSwitchPending, pending)
            self.assertIsInstance(world.claim, moves.MemberMoveClaim)
            world.refuse_start.remove("claude")
            result = world.switch("codex", "open way back")
            assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
            self.assertEqual(result.reason, "Fixture session remained at its shell.")
            world.assert_settled(old, "claude")

    def test_a_new_conversation_after_a_live_switch_keeps_the_member(self) -> None:
        world = LiveSwitchWorld(self, "producer", "codex", name="l2400-clear")
        with world.connected():
            moved = world.switch("claude", "before clear")
            assert isinstance(moved, stop_resume.ProfileSwitchConfirmed), moved
            successor = staff.native_id(str(uuid4()))
            row = staff.update_current_session(moved.member.current_session, successor)
            world.running = {successor: "claude"}
            world.environments[successor] = {}
            self.assertEqual(row.current_session, successor)
            repeated = world.switch("claude", "before clear")
            self.assertEqual(repeated, stop_resume.ProfileSwitchConfirmed(row))
            later = world.switch("codex", "after clear")
            assert isinstance(later, stop_resume.ProfileSwitchConfirmed), later
            world.assert_settled(later.member.current_session, "codex")
        self.assertEqual(world.stopped, [world.member.current_session, successor])

    def test_a_new_conversation_before_the_end_of_a_live_switch_ends_it(self) -> None:
        for back in (False, True):
            with self.subTest(back=back):
                world = LiveSwitchWorld(self, "unit", "claude", name=f"l2400-clear-open-{back}")
                if back:
                    world.refuse_start.add("codex")
                with world.connected():
                    with (patch.object(restart, "resume_profile_work", side_effect=SystemExit("Fixture stop.")),
                          self.assertRaises(SystemExit)):
                        _ = world.switch("codex", "clear before the end")
                    family: staff.NativeFamily = "claude" if back else "codex"
                    successor = staff.native_id(str(uuid4()))
                    _ = staff.update_current_session(world.row.current_session, successor)
                    world.running = {successor: family}
                    result = world.switch("codex", "clear before the end")
                    self.assertIsInstance(result, stop_resume.ProfileSwitchRolledBack if back
                                          else stop_resume.ProfileSwitchConfirmed, result)
                    world.assert_settled(successor, family)
                    self.assertEqual(world.switch("codex", "clear before the end"), result)
                self.assertEqual(len(world.launches), 1)

    def test_a_live_switch_keeps_the_unread_messages(self) -> None:
        from scripts.message import switch_queue

        entries = (switch_queue.QueuedInput("m1", "first"), switch_queue.QueuedInput("m2", "second"))
        unreadable = switch_queue.QueueUnreadable("fixture daemon refused")
        for case in ("moved", "repeated", "check failed", "unreadable", "read failed", "repeated read failed",
                     "keep failed", "way back", "way back keep failed", "way back read failed"):
            with self.subTest(case=case):
                world = LiveSwitchWorld(self, "unit", "codex", name=f"l2400-queue-{case.replace(' ', '-')}")
                kept: list[switch_queue.QueuedInput] = []
                refusals = ([staff.StaffUnreadable("fixture staff is unreadable")]
                            if case in ("keep failed", "way back keep failed") else [])

                def read(home: Path, session: str) -> tuple[switch_queue.QueuedInput, ...] | switch_queue.QueueUnreadable:
                    self.assertEqual((home, session), (self.root / ".codex1", world.member.current_session))
                    owner = world.row.ownership
                    assert isinstance(owner, staff.RecordedOwnership)
                    self.assertTrue(owner.fenced)
                    if case == "unreadable":
                        return unreadable
                    if case.endswith("read failed") and session in world.running:
                        raise OSError("fixture daemon refused")
                    # A stopped daemon holds no queue.
                    return entries if session in world.running else ()

                def keep(member: staff.StaffId, items: tuple[switch_queue.QueuedInput, ...]) -> None:
                    self.assertEqual(member, world.member.id)
                    if refusals:
                        raise refusals.pop()
                    kept.extend(items)

                def received(_home: Path, _session: str, items: tuple[switch_queue.QueuedInput, ...]
                             ) -> tuple[switch_queue.QueuedInput, ...]:
                    if case == "check failed":
                        raise OSError("fixture check failed")
                    return items[1:] if case.startswith("way back") else items

                errors = io.StringIO()
                with (world.connected(), patch.object(switch_queue, "read_source_queue", side_effect=read),
                      patch.object(switch_queue, "keep_for_member", side_effect=keep),
                      patch.object(switch_queue, "without_received", side_effect=received), redirect_stderr(errors)):
                    if case.startswith("way back"):
                        world.refuse_start.add("claude")
                    if case in ("repeated", "check failed", "repeated read failed"):
                        stop = stop_resume.stop

                        def interrupt(native: str, kind: str) -> Never:
                            _ = stop(native, kind)
                            raise SystemExit("Fixture stop.")

                        with patch.object(stop_resume, "stop", side_effect=interrupt), self.assertRaises(SystemExit):
                            _ = world.switch("claude", case)
                    result = world.switch("claude", case)
                    if case.endswith("keep failed"):
                        messages = "m2" if case.startswith("way back") else "m1, m2"
                        self.assertEqual(result, stop_resume.ProfileSwitchPending(
                            f"{world.member.name}: the session runs, but the unread messages {messages} of " +
                            f"{world.member.current_session} are not saved: fixture staff is unreadable"))
                        self.assertEqual((kept, len(world.running)), ([], 1))
                        self.assertIsInstance(world.claim, moves.MemberMoveClaim)
                        result = world.switch("claude", case)
                    self.assertIs(world.claim, moves.NoAdmittedMemberMove.NONE)
                    self.assertEqual(world.switch("claude", case), result)
                    delivered = [*kept]
                    self.assertEqual(world.switch("claude", case), result)
                    self.assertEqual(kept, delivered)
                unread = case == "unreadable" or case.endswith("read failed")
                note = f"cannot read the unread messages of {world.member.current_session}: fixture daemon refused" if unread else ""
                if case.startswith("way back"):
                    assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
                    self.assertEqual(result.reason, "Fixture session remained at its shell." + (f" C{note[1:]}." if note else ""))
                else:
                    assert isinstance(result, stop_resume.ProfileSwitchConfirmed), result
                    self.assertEqual(result.note, note)
                self.assertEqual(kept, [] if unread else [*entries[1:]] if case.startswith("way back") else [*entries])
                self.assertEqual("fixture daemon refused" in errors.getvalue(), unread)

    def test_a_live_switch_restores_code_mode_in_the_second_move(self) -> None:
        variable = {code_mode.CODE_MODE_ENV: "1"}
        cases: tuple[tuple[staff.Kind, str], ...] = (("unit", "variable"), ("showrunner", "variable"), ("unit", "mark"),
                                                     ("showrunner", "mark"), ("unit", "off"))
        for kind, mode in cases:
            with self.subTest(kind=kind, mode=mode):
                world = LiveSwitchWorld(self, kind, "claude", name=f"l2400-code-{kind}-{mode}",
                                        environment=variable if mode == "variable" else {})
                if mode == "mark":
                    _ = staff.set_code_mode(world.member.id)
                with world.connected():
                    for family in ("codex", "claude"):
                        result = world.switch(family, f"{kind} {mode} {family}")
                        assert isinstance(result, stop_resume.ProfileSwitchConfirmed), result
                self.assertEqual(world.launches[-1].environment.get(code_mode.CODE_MODE_ENV) == "1", mode != "off")

    def test_a_live_way_back_returns_in_code_mode(self) -> None:
        world = LiveSwitchWorld(self, "unit", "claude", name="l2400-code-back",
                                environment={code_mode.CODE_MODE_ENV: "1"})
        world.refuse_start.add("codex")
        with world.connected():
            result = world.switch("codex", "code mode way back")
        assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
        self.assertEqual(world.launches[-1].environment[code_mode.CODE_MODE_ENV], "1")
        self.assertEqual(result.member.code_mode, world.member.code_mode)

    def test_a_live_codex_account_is_a_profile_pin(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind):
                world = LiveSwitchWorld(self, kind, "claude", name=f"l2400-pin-{kind}")
                with (world.connected(), patch.object(moves, "member_move_revision", return_value="fixture selection"),
                      patch.object(moves, "pin_member", return_value=True) as pin):
                    result = world.switch("codex", f"{kind} pin", pin_account=True)
                self.assertIsInstance(result, stop_resume.ProfileSwitchConfirmed, result)
                pin.assert_called_once_with(world.member.id, "workers", "codex1", expected_revision="fixture selection",
                                            test_member=False, action=moves.MemberPinAction.PROFILE)

    def write_live_profiles(self, **roles: str) -> None:
        from scripts.lib.conf_fixture import APPROVED_MODEL_PROFILES

        registry = models_registry.registry_path()
        _ = write_registry(registry, {"roles": roles}, base_text=registry.read_text() + APPROVED_MODEL_PROFILES)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture pool.",
                                                     datetime.now(timezone.utc).isoformat()))

    def test_an_open_move_names_a_command_that_its_parser_accepts(self) -> None:
        world = LiveSwitchWorld(self, "unit", "claude", name="l2400-open")
        member = world.member
        operation = sha256(b"open move").hexdigest()[:32]
        request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        scope = moves.ProfileMoveScope("units", member.id)
        target = moves.ProfileMoveTarget("gpt-test", "high", "codex1")
        account_move = replace(request, driver=moves.NativeGroupMove(member.id, member.current_session))
        parse = cast(Callable[[list[str]], shutdown.CommandLine], getattr(shutdown, "_parse_command"))
        set_model = (f"agents set-model units gpt-test high --member {member.id} --account codex1 "
                     "--request-id open-request --preview-id open-preview")
        for case, move, command in (("resume", request, f"agents resume {member.name}"),
                                    ("account", account_move, f"agents move {member.name} codex1"),
                                    ("submission", request, set_model)):
            with self.subTest(case=case):
                saved = (moves.claim_profile_submission("open-request", moves.profile_submission_inputs(scope, target),
                                                        "open-preview", "{}", operation_id=operation)
                         if case == "submission" else nullcontext())
                with saved:
                    text = stop_resume.open_move_refusal(member, move)
                self.assertEqual(text, f"{member.name}: the move to codex1 is still open. To finish it, run `{command}`.")
                options = parse(shlex.split(text.split("`")[1])[1:])
                self.assertEqual(options.command, command.split()[1])

    def test_a_resume_finishes_the_set_model_move_of_a_paused_live_member(self) -> None:
        profiles: dict[staff.NativeFamily, tuple[str, str]] = {"claude": ("opus", "high"), "codex": ("gpt-test", "high")}
        ready = accounts.PickReason("fixture", accounts.NoWindow(), accounts.NoWindow(), "ready")
        for kind in LIVE_DIRECTOR_KINDS:
            for source, target in (("claude", "codex"), ("codex", "claude")):
                with self.subTest(kind=kind, source=source):
                    family: staff.NativeFamily = "claude" if source == "claude" else "codex"
                    target_family: staff.NativeFamily = "codex" if target == "codex" else "claude"
                    world = LiveSwitchWorld(self, kind, family, name=f"l2400-paused-{kind}-{source}")
                    self.write_live_profiles(**{kind: ":".join((source, *profiles[family]))})
                    world.end_session()
                    _ = staff.pause(str(world.member.id), "fixture", keep_workers=True)
                    label = world.account(target_family).label
                    model, effort = profiles[target_family]
                    client = herdr.Herdr(herdr.shared_session())
                    sent = herdr.PromptSubmitted(datetime.now(timezone.utc))
                    with (world.connected(), redirect_stdout(io.StringIO()) as output,
                          patch.object(set_model, "_refuse_codex_production"),
                          patch.object(restart, "resume_profile_work", RESUME_PROFILE_WORK),
                          patch.object(restart.ProfileSwitchPane, "verify"),
                          patch.object(restart, "_codex_profile_prompt", return_value=sent) as codex,
                          patch.object(client, "submit_opening_prompt", return_value=sent) as claude,
                          patch.object(accounts, "profile_account_capacity",
                                       return_value=accounts.ProfileAccountCapacity(label, (replace(ready, label=label),)))):
                        code = set_model.run(kind + "s", model, effort, member=world.member.id, account=label)
                        report = cast(set_model.ModelPreview, json.loads(output.getvalue()))
                        self.assertEqual((code, report.get("status")), (0, "scheduled"), report)
                        self.assertEqual((world.launches, world.stopped), ([], []))
                        result = stop_resume.resume(str(world.member.id))
                        assert isinstance(result, stop_resume.ClaudeUp), result
                        self.assertNotEqual(result.session_id, world.member.current_session)
                        world.assert_settled(result.session_id, target_family)
                        self.assertIsInstance(world.row.paused, staff.Paused)
                        find = cast(Callable[[staff.StaffRow, None], object], getattr(stop_resume, "_open_profile_move"))
                        self.assertIs(find(world.row, None), stop_resume.NoOpenProfileMove.CURRENT)
                    launch, = world.launches
                    self.assertEqual((launch.settings.kind, launch.settings.model, launch.settings.effort),
                                     (target_family, model, effort))
                    self.assertEqual((codex.call_count, claude.call_count), (1, 0) if target == "codex" else (0, 1))
                    prompt = (cast(str, codex.call_args.args[4]) if target == "codex"
                              else cast(herdr.OpeningPrompt, claude.call_args.args[1]).text)
                    self.assertIn("You are paused: fixture. Start no work until the pause ends.", prompt)
                    self.assertIn(world.member.current_session, prompt)
                    self.assertNotIn("Continue the last unfinished authorized work", prompt)
                    self.assertNotIn("Resume the ", prompt)

    def test_a_live_switch_finishes_after_a_pause_or_a_new_run(self) -> None:
        points = ("after fence", "stop refused", "after stop", "unconfirmed", "after publication", "way back")
        for point in points:
            for change in ("run", "pause"):
                with self.subTest(point=point, change=change):
                    world = LiveSwitchWorld(self, "unit", "claude", name=f"l2400-{change}-{point.replace(' ', '-')}")
                    old, run = world.member.current_session, staff.OpenRun(self.root / "new-run")
                    with world.connected():
                        if point == "stop refused":
                            with patch.object(stop_resume, "stop", return_value=stop_resume.StopFailed(old, "fixture refused")):
                                self.assertEqual(world.switch("codex", point), stop_resume.ProfileSwitchPending("fixture refused"))
                        elif point in ("unconfirmed", "way back"):
                            # The way back stays open because its old session does not start.
                            world.refuse_start |= {"claude", "codex"} if point == "way back" else set()
                            world.unconfirmed.add("codex")
                            self.assertIsInstance(world.switch("codex", point), stop_resume.ProfileSwitchPending)
                            world.unconfirmed.clear()
                            world.refuse_start.clear()
                        else:
                            module, name = {"after fence": (staff, "fence_switch_owner"), "after stop": (stop_resume, "stop"),
                                            "after publication": (staff, "publish_switch_owner")}[point]
                            real = cast(Callable[..., object], getattr(module, name))

                            def interrupt(*arguments: object, **options: object) -> Never:
                                _ = real(*arguments, **options)
                                raise SystemExit("Fixture stop.")

                            with patch.object(module, name, side_effect=interrupt), self.assertRaises(SystemExit):
                                _ = world.switch("codex", point)
                        if change == "run":
                            _ = staff.set_run(world.member.id, run)
                        else:
                            _ = staff.pause(str(world.member.id), "fixture", keep_workers=True)
                        result = world.switch("codex", point)
                        if point == "way back":
                            assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
                            world.assert_settled(old, "claude")
                        else:
                            assert isinstance(result, stop_resume.ProfileSwitchConfirmed), result
                            world.assert_settled(result.member.current_session, "codex")
                        self.assertEqual(world.switch("codex", point), result)
                    self.assertEqual(world.row.run, run if change == "run" else world.member.run)
                    self.assertEqual(isinstance(world.row.paused, staff.Paused), change == "pause")
                    self.assertEqual(len(world.launches), 1)

    def test_a_resume_finishes_an_open_switch_of_a_member_that_pauses(self) -> None:
        ready = accounts.PickReason("codex1", accounts.NoWindow(), accounts.NoWindow(), "ready")
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind):
                world = LiveSwitchWorld(self, kind, "claude", name=f"l2400-pause-open-{kind}")
                self.write_live_profiles(**{kind: "claude:opus:high"})
                world.unconfirmed.add("codex")
                with (world.connected(), redirect_stdout(io.StringIO()) as output,
                      patch.object(set_model, "_refuse_codex_production"),
                      patch.object(accounts, "profile_account_capacity",
                                   return_value=accounts.ProfileAccountCapacity("codex1", (ready,)))):
                    _ = set_model.run(kind + "s", "gpt-test", "high", member=world.member.id, account="codex1")
                    report = cast(set_model.ModelPreview, json.loads(output.getvalue()))
                    self.assertEqual(report.get("status"), "pending", report)
                    moved = world.row.current_session
                    self.assertNotEqual(moved, world.member.current_session)
                    _ = staff.pause(str(world.member.id), "fixture", keep_workers=True)
                    world.unconfirmed.clear()
                    running = stop_resume.ClaudeUp(str(moved), "", "codex1", 0.0,
                                                   start_state=ClaudeStartState.ALREADY_RUNNING)
                    sent = restart_support.MessageUnconfirmed(kind="unconfirmed", reason="fixture")
                    with (patch.object(stop_resume, "running_on_account", return_value=running),
                          patch.object(restart_support, "send_message", return_value=sent) as message,
                          redirect_stderr(io.StringIO()) as errors):
                        code = shutdown.main(["resume", str(world.member.id)])
                    world.assert_settled(moved, "codex")
                # A producer also gets the message that ends its pause. A unit or showrunner stays paused.
                producer = kind == "producer"
                self.assertEqual((code, message.call_count), (int(producer), int(producer)), errors.getvalue())
                self.assertEqual(isinstance(world.row.paused, staff.Paused), not producer)
                self.assertEqual(len(world.launches), 1)

    def test_a_refused_admission_keeps_the_old_form_of_a_live_row(self) -> None:
        for kind in LIVE_DIRECTOR_KINDS:
            with self.subTest(kind=kind):
                world = LiveSwitchWorld(self, kind, "claude", name=f"l2400-refused-{kind}")
                with world.connected():
                    before = world.row
                    other = moves.MemberMoveRequest("0" * 32, "other revision", "codex1", moves.ProfileFamilyMove.SWITCH)
                    _ = moves.queue_member_move(world.member.id, other)
                    self.assertIsInstance(moves.admit_member_move(world.member.id, other, other.revision), moves.MemberMoveClaim)
                    refused = world.switch("codex", "refused")
                    assert isinstance(refused, stop_resume.ProfileSwitchPending), refused
                    self.assertIn("the move to codex1 is still open", refused.reason)
                    self.assertEqual(world.row, before)
                self.assertEqual((world.stopped, world.launches), ([], []))

    def open_producer_switch(self, world: LiveSwitchWorld, point: str) -> None:
        """Leave the program change of a producer open at one point."""
        points: dict[str, tuple[object, str]] = {
            "after admission": (moves, "admit_member_move"), "after record": (staff, "record_switch_source"),
            "after fence": (staff, "fence_switch_owner"), "after stop": (stop_resume, "stop"),
            "after publication": (staff, "publish_switch_owner"), "after end": (staff, "end_live_switch")}
        if point == "stop refused":
            with patch.object(stop_resume, "stop", return_value=stop_resume.StopFailed("x", "fixture stop refused")):
                self.assertEqual(stop_resume.resume(world.member.name),
                                 stop_resume.ResumeFailed(world.member.current_session, "fixture stop refused"))
            return
        if point == "start unknown":
            with patch.object(restart, "start_profile_destination", side_effect=ValueError("fixture start unknown")):
                self.assertEqual(stop_resume.resume(world.member.name),
                                 stop_resume.ResumeFailed(world.member.current_session, "fixture start unknown"))
            return
        module, name = points[point]
        real = cast(Callable[..., object], getattr(module, name))

        def interrupt(*arguments: object, **options: object) -> Never:
            _ = real(*arguments, **options)
            raise SystemExit("Fixture stop.")

        with patch.object(module, name, side_effect=interrupt), self.assertRaises(SystemExit):
            _ = stop_resume.resume(world.member.name)

    def test_a_producer_row_that_returns_ends_its_open_switch(self) -> None:
        def saved(_row: staff.StaffRow, family: staff.NativeFamily) -> models_registry.LaunchSettings:
            return models_registry.LaunchSettings(family, "opus" if family == "claude" else "gpt-test", "high", "")

        for point in ("after admission", "after record", "after fence", "stop refused", "after stop", "start unknown",
                      "after publication", "after end"):
            with self.subTest(point=point):
                world = LiveSwitchWorld(self, "producer", "claude", name="l2400-return-" + point.replace(" ", "-"))
                old = world.member.current_session
                self.write_live_profiles(producer="codex:gpt-test:high")
                normal = stop_resume.ClaudeUp(old, "w1:p1", "claude3", 0, start_state=ClaudeStartState.ALREADY_RUNNING)

                def observe(_client: herdr.Herdr, _family: str) -> herdr.ForegroundLaunch:
                    native, = world.running
                    return herdr.ForegroundLaunch(pane_reader.NativeAgentProcess(
                        pane_reader.PaneSessionReport(native), "generation", {}), 123, str(self.root), [])

                with (world.connected(), patch.object(member_launch, "saved_launch_settings", side_effect=saved),
                      patch.object(restart.ProfileSwitchPane, "observe", side_effect=observe),
                      patch.object(stop_resume, "_resume_through_restart", return_value=normal) as regular):
                    self.open_producer_switch(world, point)
                    _ = write_registry(models_registry.registry_path(),
                                       {"roles": {f"producer.{world.member.name}": "claude:opus:high"}}, update=True)
                    result = stop_resume.resume(world.member.name)
                    assert isinstance(result, stop_resume.ClaudeUp), result
                    if point == "after end":
                        # The switch was complete. The changed row starts a second one.
                        self.assertNotEqual(result.session_id, old)
                        world.assert_settled(result.session_id, "claude")
                    else:
                        self.assertEqual(result.session_id, old)
                        world.assert_settled(old, "claude")
                    # A switch without a fence leaves the regular resume to report the session.
                    self.assertEqual(regular.call_count, point in ("after admission", "after record"))
                self.assertNotIn("", [launch.settings.model for launch in world.launches])
                self.assertEqual(world.stopped.count(old), point not in ("after admission", "after record", "after fence", "stop refused"))

    def test_a_producer_way_back_waits_for_the_proof_of_a_stop(self) -> None:
        saved = models_registry.LaunchSettings("claude", "opus", "high", "")
        world = LiveSwitchWorld(self, "producer", "claude", name="l2400-unproved-stop")
        old = world.member.current_session
        self.write_live_profiles(producer="codex:gpt-test:high")
        with world.connected(), patch.object(member_launch, "saved_launch_settings", return_value=saved):
            self.open_producer_switch(world, "stop refused")
            _ = write_registry(models_registry.registry_path(),
                               {"roles": {f"producer.{world.member.name}": "claude:opus:high"}}, update=True)
            with patch.object(herdr, "read_conversation", return_value=herdr.UnknownConversation("fixture processes unreadable")):
                self.assertEqual(stop_resume.resume(world.member.name),
                                 stop_resume.ResumeFailed(old, "source stop is unproved"))
            self.assertEqual((world.running, world.launches), ({old: "claude"}, []))
            result = stop_resume.resume(world.member.name)
            assert isinstance(result, stop_resume.ClaudeUp), result
            world.assert_settled(old, "claude")
        self.assertEqual((world.launches, world.stopped), ([], []))

    def test_a_producer_way_back_never_starts_without_a_model(self) -> None:
        world = LiveSwitchWorld(self, "producer", "claude", name="l2400-no-model")
        old = world.member.current_session
        self.write_live_profiles(producer="codex:gpt-test:high")
        world.refuse_start.add("codex")
        with world.connected():
            self.assertEqual(stop_resume.resume(world.member.name), stop_resume.ResumeFailed(
                old, f"{world.member.name}: the saved launch of the old session names no model"))
            self.assertEqual(world.launches, [])
            _ = write_registry(models_registry.registry_path(),
                               {"roles": {f"producer.{world.member.name}": "claude:opus:high"}}, update=True)
            result = stop_resume.resume(world.member.name)
            assert isinstance(result, stop_resume.ClaudeUp), result
            world.assert_settled(old, "claude")
        self.assertEqual([launch.settings.model for launch in world.launches], ["opus"])

    def test_a_producer_resume_continues_after_a_refused_stop(self) -> None:
        saved = models_registry.LaunchSettings("claude", "opus", "high", "")
        for case in ("stop refused", "registry changed after selection"):
            with self.subTest(case=case):
                world = LiveSwitchWorld(self, "producer", "claude", name="l2400-stop-" + case.split()[0])
                old = world.member.current_session
                changed = f"producer.{world.member.name}"
                self.write_live_profiles(producer="codex:gpt-test:high")
                with world.connected(), patch.object(member_launch, "saved_launch_settings", return_value=saved):
                    if case == "stop refused":
                        self.open_producer_switch(world, case)
                    else:
                        record_source = staff.record_switch_source

                        def record(*arguments: object, **options: object) -> staff.StaffRow:
                            _ = write_registry(models_registry.registry_path(), {"roles": {changed: "claude:opus:high"}}, update=True)
                            return cast(Callable[..., staff.StaffRow], record_source)(*arguments, **options)

                        with patch.object(staff, "record_switch_source", side_effect=record):
                            self.assertEqual(stop_resume.resume(world.member.name), stop_resume.ResumeFailed(
                                old, f"{world.member.name}: the model row changed before the stop"))
                        _ = write_registry(models_registry.registry_path(), {"roles": {changed: "codex:gpt-test:high"}}, update=True)
                    self.assertEqual((world.running, world.row.current_session, world.launches), ({old: "claude"}, old, []))
                    result = stop_resume.resume(world.member.name)
                    assert isinstance(result, stop_resume.ClaudeUp), result
                    world.assert_settled(result.session_id, "codex")
                self.assertEqual(world.stopped, [old])

    def test_a_producer_resume_uses_the_switch_after_a_changed_row(self) -> None:
        for source, changed in (("claude", "codex:gpt-test:high"), ("codex", "claude:opus:high")):
            with self.subTest(source=source):
                family: staff.NativeFamily = "claude" if source == "claude" else "codex"
                target: staff.NativeFamily = "codex" if source == "claude" else "claude"
                world = LiveSwitchWorld(self, "producer", family, name=f"l2400-row-{source}")
                old = world.member.current_session
                self.write_live_profiles(producer=changed)
                saved = models_registry.LaunchSettings(family, "opus" if source == "claude" else "gpt-test", "high", "")
                world.refuse_start.add(target)
                with world.connected(), patch.object(member_launch, "saved_launch_settings", return_value=saved):
                    self.assertEqual(stop_resume.resume(world.member.name), stop_resume.ResumeFailed(
                        old, "Fixture session remained at its shell."))
                    world.assert_settled(old, family)
                    # The way back gives the producer the row of its old session.
                    row = models_registry.producer_launch_settings(name=world.member.name, staff_id=world.member.id, kind="producer")
                    self.assertEqual(row.kind, family)
                    world.refuse_start.clear()
                    _ = write_registry(models_registry.registry_path(), {"roles": {f"producer.{world.member.name}": changed}},
                                       update=True)
                    result = stop_resume.resume(world.member.name)
                    assert isinstance(result, stop_resume.ClaudeUp), result
                    world.assert_settled(result.session_id, target)
                self.assertEqual(world.stopped, [old, old])

    def test_switch_to_claude_retries_the_title_and_closes_an_unrecorded_source(self) -> None:
        machine = remote.local_machine()
        source = fixture_member("test_producer", name="i1716-switch-title", runtime_id=str(uuid4()),
                                worktree=staff.PresentWorktree(machine, self.root))
        source = staff.set_home(source.id, staff.SessionHome(self.root / ".codex1"))
        source = staff.publish_owner(source, source.current_session, "codex", machine, started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        target = models_registry.LaunchSettings("claude", "opus", "high", "")
        account = accounts.NamedAccount("claude3", self.root / ".claude3")
        operation = sha256(source.name.encode()).hexdigest()[:32]
        old, pane = "w1:p8", "w1:p6"
        self.client.rows.append({"pane_id": old, "label": source.name, "workspace_id": "w1",
                                 "terminal_id": "old", "session_id": source.current_session})
        self.assertNotIn(old, pane_record.read(self.client.session))

        def stop(native: str, _kind: str) -> stop_resume.Stopped:
            self.assertEqual(self.client.rows[-1].pop("session_id"), native)
            return stop_resume.Stopped(native, 123)

        def reserve(launch: restart.ProfileSwitchLaunch, _client: herdr.Herdr) -> str:
            self.client.rows.append({"pane_id": pane, "label": launch.title, "workspace_id": "w1", "terminal_id": "new"})
            return pane

        def start(launch: restart.ProfileSwitchLaunch, selected: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            identity = staff.native_id(launch.arguments[launch.arguments.index("--session-id") + 1])
            self.client.rows[-1]["session_id"] = identity
            return restart.ProvedSwitchDestination(identity, selected, staff.NativeOwnerStart("claude", machine, started_at))

        def switch() -> stop_resume.ProfileSwitchResult:
            current = staff.by_id(source.id)
            assert current is not None
            return stop_resume.switch_profile(current, staff.authority_snapshot(), target, account.label, operation,
                "fixture revision", original, publish_profile=lambda: None, verify_profile=lambda: None,
                restore_profile=lambda: self.fail("Switch rolled back."), legacy_group=True)

        with (self.profile_pane_sessions(), patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "stop", side_effect=stop),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(restart, "profile_switch_pane", side_effect=reserve),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc))) as work):
            with patch.object(self.client, "retitle_row", side_effect=SystemExit), self.assertRaises(SystemExit):
                _ = switch()
            work.assert_called_once()
            self.assertIn(" profile ", str(self.client.rows[-1]["label"]))
            errors = io.StringIO()
            with patch.object(pane_launch, "read_valid_entries", side_effect=OSError("unreadable")), redirect_stderr(errors):
                self.assertIsInstance(switch(), stop_resume.ProfileSwitchConfirmed)
            self.assertIn("cannot read the pane records", errors.getvalue())
            self.assertEqual(self.client.closed, [old])
            self.assertEqual(self.tab_titles[pane + ":tab"], source.name)
            self.assertIsInstance(switch(), stop_resume.ProfileSwitchConfirmed)
            self.assertEqual(self.client.closed, [old])

    def test_profile_switch_without_a_native_id_ends_and_closes_the_old_tab(self) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-l5997-fresh-codex",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine, started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(member.name.encode()).hexdigest()[:32]
        old, pane = "w1:p2", f"pane-{member.id}"
        identity = staff.native_id(fixture_runtime_id(member.name + "-destination"))
        entry = pane_record.launch(old, member.current_session, str(self.root),
                                   {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3")}, ["claude", "--model", "opus"])
        entry["ended"] = True
        pane_record.write(self.client.session, entry)
        director = fixture_member("test_producer", name="i1716-l5997-director",
                                  worktree=staff.PresentWorktree(machine, self.root))
        shared = pane_record.launch("w1:p9", director.current_session, str(self.root),
                                    {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3")}, ["claude", "--model", "opus"])
        pane_record.write(self.client.session, shared)
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "direct.conf",
                                 "worker_first_turn_text=Fixture first turn.\nworker_first_turn_seconds=120\n")
        _ = self.client.rows[0].pop("agent_session")
        self.client.rows[0]["tab_id"] = "w1:t2"
        self.client.rows.append({"pane_id": "w1:p9", "label": "director", "workspace_id": "w1", "tab_id": "w1:t2",
                                 "terminal_id": "director-terminal"})
        self.client.rows.append({"pane_id": pane, "label": "destination", "workspace_id": "w1",
                                 "terminal_id": "fixture-terminal"})
        peer = ProfileSwitchRevision(self)
        real_start = restart.start_profile_destination
        prompts: list[str] = []

        def prompt(selected: str, terminal: str, text: str) -> None:
            self.assertEqual((selected, terminal), (pane, "fixture-terminal"))
            prompts.append(text)
            self.client.rows[-1]["agent_session"] = {"kind": "id", "value": identity}

        def close(selected: str) -> bool:
            self.assertEqual(peer.resumed, [member.id])
            self.assertEqual(staff.by_current_session(identity), staff.by_id(member.id))
            self.client.rows[:] = [row for row in self.client.rows if row["pane_id"] != selected]
            return True

        def start(launch: restart.ProfileSwitchLaunch, selected: str, client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            assert isinstance(launch.start, restart.NewProfileDestination), launch.start
            marker = f'profiles.profile_switch_{launch.start.marker}.model="gpt-test"'

            def foreground(_pane: str, _family: str) -> herdr.ForegroundLaunch:
                if not prompts:
                    raise ValueError("Codex launch identity is unavailable; pane is starting")
                return herdr.ForegroundLaunch(pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", {}),
                                              124, str(self.root), ["codex", "-c", marker])

            peer.foreground[selected] = (identity, "codex", launch.home.path)
            peer.started.append(member.id)
            result = client.result

            def pane_result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                if arguments == ("agent", "get", selected):
                    return {"agent": {"agent_status": "idle"}}
                return result(*arguments, deadline=deadline)

            with (patch.object(client, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
                  patch.object(client, "foreground_launch", side_effect=foreground),
                  patch.object(client, "result", side_effect=pane_result),
                  patch.object(client, "_visible_screen", return_value="› Ask Codex to do anything"),
                  patch.object(client, "prompt_terminal", side_effect=prompt),
                  patch.object(client, "native_session", return_value=identity),
                  patch.object(client, "wait_turn_end"),
                  patch.object(pane_record, "verify_native_profile"),
                  patch.object(restart, "verify_live_pane_profile")):
                return real_start(launch, selected, client, started_at=started_at)

        with (self.profile_pane_sessions(), peer.connected((member,)),
              patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch.object(herdr, "check_target", return_value=False) as at_shell,
              patch.object(self.client, "_close_pane", side_effect=close) as closed):
            for shell, panes in ((False, [old, "w1:p9", pane]), (True, ["w1:p9", pane])):
                with self.subTest(shell=shell):
                    at_shell.return_value = shell
                    if shell:
                        self.tab_titles[pane + ":tab"] = "stale title"
                    record = staff.authority_snapshot()
                    row = record.by_id(member.id)
                    assert row is not None
                    result = stop_resume.switch_profile(row, record, target, account.label, operation,
                        "fixture revision", original, publish_profile=lambda: None, verify_profile=lambda: None,
                        restore_profile=lambda: self.fail("Switch rolled back."))
                    assert isinstance(result, stop_resume.ProfileSwitchConfirmed), result
                    self.assertEqual([row["pane_id"] for row in self.client.rows], panes)
                    self.assertEqual(self.tab_titles[pane + ":tab"], member.name)
                    if not shell:
                        at_shell.return_value = True
                        with patch.dict(self.client.rows[0], terminal_id="replacement"):
                            repeated = stop_resume.switch_profile(result.member, staff.authority_snapshot(), target,
                                account.label, operation, "fixture revision", original, publish_profile=lambda: None,
                                verify_profile=lambda: None, restore_profile=lambda: self.fail("Switch rolled back."))
                            self.assertEqual(repeated, result)
                            self.assertEqual([row["pane_id"] for row in self.client.rows], panes)
        closed.assert_called_once_with(old)
        self.assertEqual(prompts, ["Fixture first turn."])
        records = pane_record.read(self.client.session)
        self.assertNotIn(old, records)
        self.assertIn("w1:p9", records)
        _ = peer.assert_revision(operation, (member,))

    def test_profile_switch_recovers_the_tab_opened_before_its_pane_was_saved(self) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-reservation-crash",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine, started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(member.name.encode()).hexdigest()[:32]
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        pane = f"pane-{member.id}"
        save = stop_resume.ProfileSwitchJournal.save
        peer = ProfileSwitchRevision(self)
        interrupted = False

        def open_pane(launch: restart.ProfileSwitchLaunch, client: herdr.Herdr, _source: object) -> restart.ProfileSwitchPane:
            self.assertIs(client, self.client)
            saved = stop_resume.ProfileSwitchJournal.read(path, member)
            self.assertIs(saved.step, stop_resume.ProfileSwitchStep.PANE_RESERVED)
            self.assertEqual((saved.pane, saved.herdr_session), ("", client.session))
            self.assertTrue(saved.launch_marker)
            self.assertTrue(launch.title.endswith(saved.launch_marker))
            self.client.rows.append({"pane_id": pane, "label": launch.title, "workspace_id": "w1",
                                     "terminal_id": "fixture-terminal"})
            return restart.ProfileSwitchPane(client.session, pane, "fixture-terminal")

        def interrupt(journal: stop_resume.ProfileSwitchJournal, target_path: Path) -> None:
            nonlocal interrupted
            if journal.step is stop_resume.ProfileSwitchStep.PANE_RESERVED and journal.pane and not interrupted:
                interrupted = True
                raise SystemExit("Fixture exit before the open pane was saved.")
            save(journal, target_path)

        def switch() -> stop_resume.ProfileSwitchResult:
            record = staff.authority_snapshot()
            row = record.by_id(member.id)
            assert row is not None
            return stop_resume.switch_profile(row, record, target, account.label, operation, "fixture revision", original,
                publish_profile=lambda: None, verify_profile=lambda: None, restore_profile=lambda: self.fail("Switch rolled back."))

        with (self.profile_pane_sessions(), peer.connected((member,)),
              patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(restart, "open_profile_switch_pane", side_effect=open_pane) as opened,
              patch.object(stop_resume.ProfileSwitchJournal, "save", new=interrupt),
              patch.object(self.client, "close_tab_confirmed") as closed):
            with self.assertRaisesRegex(SystemExit, "before the open pane was saved"):
                _ = switch()
            self.assertEqual(stop_resume.ProfileSwitchJournal.read(path, member).pane, "")
            self.assertEqual(peer.started, [])
            with patch.object(self.client, "command_terminal", side_effect=AssertionError("Retry selected a new terminal.")):
                confirmed = switch()
                self.assertIsInstance(confirmed, stop_resume.ProfileSwitchConfirmed)
            self.assertEqual(self.tab_titles[pane + ":tab"], member.name)
            errors = io.StringIO()
            with patch.object(herdr, "Herdr", side_effect=herdr_types.HerdrFailure("unavailable")), redirect_stderr(errors):
                self.assertEqual(switch(), confirmed)
            self.assertEqual(len(errors.getvalue().splitlines()), 1)
            self.assertIn("cannot open Herdr", errors.getvalue())
        opened.assert_called_once()
        closed.assert_not_called()
        self.assertEqual(peer.stopped, [member.current_session])
        self.assertEqual([row["pane_id"] for row in self.client.rows], ["w1:p2", pane])
        self.assertEqual(stop_resume.ProfileSwitchJournal.read(path, member).pane, pane)
        _ = peer.assert_revision(operation, (member,))

    def test_profile_switch_rolls_back_when_an_unbound_pane_is_missing(self) -> None:
        self.check_unbound_reservation_rolls_back(legacy=False)

    def test_profile_switch_settles_an_old_reservation_without_a_destination(self) -> None:
        self.check_unbound_reservation_rolls_back(legacy=True)

    def check_unbound_reservation_rolls_back(self, *, legacy: bool) -> None:
        machine = remote.local_machine()
        member = fixture_member("test_producer", name="i1716-gomez-8-unbound-reservation",
                                worktree=staff.PresentWorktree(machine, self.root))
        member = staff.set_home(member.id, staff.SessionHome(self.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine, started_at=datetime.now(timezone.utc))
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        account = accounts.CodexWorkersAccount("codex1", self.root / ".codex1")
        operation = sha256(member.name.encode()).hexdigest()[:32]
        path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
        pane = "w1:p6"
        real_start = restart.start_profile_destination

        def start(launch: restart.ProfileSwitchLaunch, pane: str, client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            if launch.settings.kind == "codex":
                return real_start(launch, pane, client, started_at=started_at)
            self.assertIsInstance(launch.start, restart.ProfileSourceRecovery)
            self.assertEqual((pane, launch.home, launch.settings), ("w1:p2", member.home, original))
            return restart.ProvedSwitchDestination(member.current_session, pane,
                staff.NativeOwnerStart("claude", machine, started_at))

        with (patch.object(accounts, "check_profile_switch_account", return_value=account),
              patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(member.current_session, 123)) as stop,
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()) as conversation):
            stopped = stop_resume.stop_profile_switch(member, staff.authority_snapshot(), target, account.label,
                operation, "fixture revision", original, publish_profile=lambda: None, verify_profile=lambda: None,
                restore_profile=lambda: self.fail("Switch rolled back before the retry."), pin_account=False,
                retain_claim=False, legacy_group=True)
            self.assertIsInstance(stopped, stop_resume.ProfileSwitchStopped)
            stop.assert_called_once_with(member.current_session, "claude")
            stop.reset_mock()
            conversation.reset_mock()
            saved = stop_resume.ProfileSwitchJournal.read(path, member)
            journal = replace(saved, step=stop_resume.ProfileSwitchStep.PANE_RESERVED, pane=pane,
                              herdr_session=self.client.session, terminal_id="fixture-terminal", launch_marker="fixture")
            if legacy:
                self.client.rows.append({"pane_id": pane, "label": "old reservation", "workspace_id": "w1",
                                         "terminal_id": "fixture-terminal"})
                save_main_switch_journal(path, replace(journal, version=0, herdr_session="", terminal_id="", launch_marker=""))
            else:
                journal.save(path)

            with (patch.object(restart, "profile_switch_pane", return_value="w1:p2") as reserve,
                  patch.object(restart, "start_profile_destination", side_effect=start),
                  patch.object(herdr, "launch_prepared_agent") as launch,
                  patch.object(herdr, "check_target", return_value=True) as check_shell,
                  patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(saved.started))):
                current = staff.authority_snapshot()
                fenced = current.by_id(member.id)
                assert fenced is not None
                restored: list[bool] = []
                result = stop_resume.switch_profile(fenced, current, target, account.label, operation, "fixture revision", original,
                    publish_profile=lambda: self.fail("Retry published the profile."),
                    verify_profile=lambda: self.fail("Retry checked the source profile."),
                    restore_profile=lambda: restored.append(True), legacy_group=True)
            stop.assert_not_called()
            conversation.assert_not_called()
            reserve.assert_called_once()
            launch.assert_not_called()
            if legacy:
                check_shell.assert_called_once()
                self.assertIn(pane, [row["pane_id"] for row in self.client.rows])
            else:
                check_shell.assert_not_called()
        assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
        self.assertIn("no saved launch marker" if legacy else "saved pane is missing", result.reason)
        self.assertEqual(restored, [True])
        self.assertEqual(result.member.current_session, member.current_session)
        self.assertIs(moves.read_member_move_claims(member.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertIs(stop_resume.ProfileSwitchJournal.read(path, member).step, stop_resume.ProfileSwitchStep.ROLLED_BACK)

    def test_a_definite_destination_failure_recovers_the_original_profile_owner_once(self) -> None:
        for failure in ("start-refused", "source-quota", "profile-mismatch", "model-mismatch", "effort-mismatch",
                        "account-mismatch", "permissions-mismatch", "pane-closed", "rollback-fence",
                        "registry-rollback", "checkpoint-override", "checkpoint-inherited"):
            with self.subTest(failure=failure):
                self.check_profile_source_recovery(failure)

    def test_profile_switch_rolls_back_to_the_configured_test_account(self) -> None:
        self.check_profile_source_recovery("start-refused", test_claude="claude9")

    def test_a_failed_profile_switch_closes_only_the_empty_panes(self) -> None:
        self.client.rows.append({"pane_id": "w1:p9", "label": "old", "workspace_id": "w1", "terminal_id": "old-terminal"})
        with self.profile_pane_sessions():
            self.check_profile_source_recovery("start-refused", old_pane="w1:p9")
        self.assertCountEqual(self.client.closed, ["w1:p6", "w1:p9"])
        self.assertNotIn("w1:p9", pane_record.read(self.client.session))

    def check_profile_source_recovery(self, failure: str, *, test_claude: str = "claude3", old_pane: str = "") -> None:
        from scripts.lib.conf_fixture import APPROVED_MODEL_PROFILES

        self.set_test_accounts(claude=test_claude)
        member = fixture_member("test_producer", name=f"i1716-gomez-8-rollback-{failure}",
                                worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        home = staff.SessionHome(self.root / ".claude3")
        rollback_home = staff.SessionHome(self.root / f".{test_claude}")
        member = staff.set_home(member.id, home)
        member = staff.publish_owner(member, member.current_session, "claude", remote.local_machine(),
                                     started_at=datetime.now(timezone.utc))
        if old_pane:
            self.client.rows[-1]["session_id"] = member.current_session
            entry = pane_record.launch(old_pane, member.current_session, str(self.root),
                                       {"CLAUDE_CONFIG_DIR": str(home.path)}, ["claude", "--model", "opus"])
            entry["ended"] = True
            pane_record.write(self.client.session, entry)
        original = models_registry.LaunchSettings("claude", "opus", "high", "")
        target = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        operation = sha256(member.name.encode()).hexdigest()[:32]
        failed_destination = staff.native_id(fixture_runtime_id(member.name + "-destination"))
        peer = ProfileSwitchPeer(self.root)
        events: list[str] = []
        pane_closed = False
        destination_running = False
        current_foreground: herdr.ForegroundLaunch | None = None
        closes_pane = failure in ("pane-closed", "rollback-fence")
        rejection_reasons = {
            "profile-mismatch": "live profile does not match",
            "model-mismatch": "the native process uses gpt-other:high",
            "effort-mismatch": "the native process uses gpt-test:low",
            "account-mismatch": "the native process uses another account home",
            "permissions-mismatch": "the destination has different role permissions",
        }
        rejected_profile = failure in rejection_reasons
        checkpoint = failure.startswith("checkpoint-")
        real_start = restart.start_profile_destination
        verify_native = pane_record.verify_native_profile
        real_fence = staff.fence_switch_owner
        save = stop_resume.ProfileSwitchJournal.save
        journal_exits: list[stop_resume.ProfileSwitchStep] = []
        fence_exits: list[staff.StaffId] = []

        def account_for_switch(family: staff.NativeFamily, label: str) -> accounts.AccountSelection:
            if family == "codex":
                self.assertEqual(label, "codex1")
                return accounts.CodexWorkersAccount(label, self.root / ".codex1")
            self.assertEqual(label, test_claude)
            if failure == "source-quota":
                raise accounts.AccountsError("Fixture source quota is exhausted.")
            return accounts.NamedAccount(label, rollback_home.path)

        def stop_source(native: str, kind: str, *, exact_native: bool = False) -> stop_resume.Stopped:
            nonlocal destination_running
            if native == failed_destination:
                self.assertEqual(kind, "codex")
                self.assertTrue(exact_native)
                self.assertTrue(destination_running)
                self.assertIsNone(staff.by_current_session(failed_destination))
                events.append("stop destination")
                if failure == "profile-mismatch":
                    failed = pane_record.launch("w1:p6", native, str(self.root),
                                                {"CODEX_HOME": str(self.root / ".codex1")}, ["codex"], kind="codex")
                    pane_record.write(self.client.session, failed)
                    self.assertEqual(pane_launch.reference_id(pane_record.read(self.client.session)["w1:p6"]), native)
                destination_running = False
                return stop_resume.Stopped(native, 124)
            self.assertEqual((native, kind), (member.current_session, "claude"))
            if old_pane:
                self.assertEqual(self.client.rows[-1].pop("session_id"), native)
            self.assertIsInstance(staff.resolve_owner(staff.snapshot(), member.id), staff.OwnerFenced)
            events.append("stop")
            return stop_resume.Stopped(native, 123)

        def start(launch: restart.ProfileSwitchLaunch, pane: str, client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertIs(client, self.client)
            if launch.settings.kind == "codex":
                if rejected_profile or closes_pane:
                    with (patch.object(herdr, "prepare_session_environment",
                                       return_value=herdr.PreparedAgentEnvironment(launch.directory, launch.environment)),
                          patch.object(herdr, "launch_prepared_agent", side_effect=launch_fixture),
                          patch.object(self.client, "native_pane_process", side_effect=native_process),
                          patch.object(self.client, "command_footer", return_value=(
                              "gpt-other high" if failure == "profile-mismatch" else "gpt-test high",)),
                          patch.object(pane_record, "verify_native_profile", side_effect=verify_binding)):
                        return real_start(launch, pane, client, started_at=started_at)
                if checkpoint and "interrupt" not in events:
                    events.append("interrupt")
                    raise SystemExit("Fixture checkpoint after profile publication.")
                events.append("refuse")
                raise restart.ProfileDestinationNotStarted("Fixture destination remained at its shell.")
            self.assertEqual(launch.settings, original)
            self.assertEqual(launch.home, rollback_home)
            self.assertIn(member.current_session, launch.arguments)
            self.assertFalse(destination_running)
            if old_pane:
                self.client.rows[0]["agent_session"] = {"kind": "id", "value": member.current_session}
            events.append("resume")
            return restart.ProvedSwitchDestination(member.current_session, pane,
                staff.NativeOwnerStart("claude", remote.local_machine(), started_at))

        def launch_fixture(_name: str, location: herdr.ExistingPane, prepared: herdr.PreparedAgentEnvironment,
                           kind: str, arguments: list[str], *_args: object, **_options: object) -> herdr.AgentLaunched:
            nonlocal current_foreground, destination_running
            if closes_pane:
                self.assertFalse(pane_closed, "Retry attempted to start in the closed pane.")
            path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
            reserved = stop_resume.ProfileSwitchJournal.read(path, member)
            self.assertEqual((reserved.pane, reserved.herdr_session, reserved.terminal_id),
                             (location.pane, self.client.session, location.terminal))
            self.assertTrue(reserved.launch_marker)
            self.assertIn(f'profiles.profile_switch_{reserved.launch_marker}.model="gpt-test"', arguments)
            self.assertNotIn(reserved.launch_marker, prepared.env.values())
            self.assertEqual(reserved.destination, "")
            destination_running = True
            events.append("start")
            environment = prepared.env.copy()
            if failure == "account-mismatch":
                environment["CODEX_HOME"] = str(self.root / ".codex2")
            unexpected = {
                "model-mismatch": ["--model", "gpt-other"],
                "effort-mismatch": ["-c", 'model_reasoning_effort="low"'],
                "permissions-mismatch": ["--sandbox", "danger-full-access"],
            }
            native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(failed_destination), "fixture", environment)
            current_foreground = herdr.ForegroundLaunch(native, 124, str(prepared.directory),
                                                        [kind, *arguments, *unexpected.get(failure, ())])
            if closes_pane:
                proof = staff.NativeOwnerStart("codex", remote.local_machine(), reserved.started)
                peer.prove(member.id, restart.ProvedSwitchDestination(failed_destination, location.pane, proof),
                           staff.SessionHome(self.root / ".codex1"))
            return herdr.AgentLaunched(location.pane, herdr.PromptSubmissionNotRequired())

        def foreground(*_args: object) -> herdr.ForegroundLaunch:
            assert destination_running and current_foreground is not None
            return current_foreground

        def native_process(*_args: object) -> pane_reader.NativeAgentProcess:
            return foreground().process

        def verify_binding(settings: models_registry.LaunchSettings, arguments: Sequence[str],
                           environment: Mapping[str, str], home: Path) -> None:
            path = shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member.id)
            bound = stop_resume.ProfileSwitchJournal.read(path, member)
            self.assertEqual((bound.pane, bound.destination), ("w1:p6", failed_destination))
            verify_native(settings, arguments, environment, home)

        def accept_work(launch: restart.ProfileSwitchLaunch, published: staff.StaffRow, pane: str,
                        source: staff.StaffRow, source_family: staff.NativeFamily, request: str,
                        since: datetime, client: herdr.Herdr
                        ) -> herdr.PromptSubmitted | herdr.PromptNotSubmitted:
            nonlocal pane_closed, destination_running
            self.assertIs(client, self.client)
            self.assertEqual((source.current_session, source_family), (member.current_session, "claude"))
            admitted = moves.read_member_move_claims(member.id).admitted
            assert isinstance(admitted, moves.MemberMoveClaim), admitted
            self.assertEqual(request, admitted.request.operation)
            if launch.settings.kind == "codex":
                self.assertEqual((published.current_session, pane), (failed_destination, "w1:p6"))
                pane_closed = True
                destination_running = False
                self.client.rows = [row for row in self.client.rows if row["pane_id"] != pane]
                return herdr.PromptNotSubmitted("Fixture destination pane closed.")
            self.assertEqual(pane, "w1:p2")
            self.assertEqual(staff.by_current_session(member.current_session), published)
            generation = 3 if closes_pane else 2
            self.assertEqual(published.ownership, staff.RecordedOwnership(generation, "claude", remote.local_machine()))
            events.append("accept")
            return herdr.PromptSubmitted(since)

        def reserve(launch: restart.ProfileSwitchLaunch, _client: herdr.Herdr) -> str:
            if launch.settings.kind == "claude":
                return "w1:p2"
            self.client.rows.append({"pane_id": "w1:p6", "label": "switch",
                                     "terminal_id": "fixture-terminal", "workspace_id": "w1"})
            return "w1:p6"

        def conversation(native: str, kind: str) -> herdr.LiveConversation | herdr.StoppedConversation:
            if native == failed_destination and destination_running:
                self.assertEqual(kind, "codex")
                return herdr.LiveConversation("codex", (124,))
            return herdr.StoppedConversation()

        def fence(row: staff.StaffRow) -> staff.StaffRow:
            fenced = real_fence(row)
            if failure == "rollback-fence" and row.current_session == failed_destination and not fence_exits:
                fence_exits.append(row.id)
                raise SystemExit("Fixture exit after the rollback fence.")
            return fenced

        def save_journal(journal: stop_resume.ProfileSwitchJournal, path: Path) -> None:
            save(journal, path)
            if failure == "rollback-fence" and journal.step in (
                    stop_resume.ProfileSwitchStep.ROLLBACK_RESERVED, stop_resume.ProfileSwitchStep.ROLLED_BACK):
                if journal.step not in journal_exits:
                    journal_exits.append(journal.step)
                    raise SystemExit(f"Fixture exit after {journal.step.value}.")

        with (peer.connected(), patch.object(accounts, "check_profile_switch_account", side_effect=account_for_switch),
              patch.object(stop_resume, "stop", side_effect=stop_source),
              patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(restart, "profile_switch_pane", side_effect=reserve),
              patch.object(restart, "start_profile_destination", side_effect=start),
              patch("scripts.herdr.worker_panes.codex_start_session", return_value=failed_destination),
              patch.object(restart, "resume_profile_work", side_effect=accept_work),
              patch.object(staff, "fence_switch_owner", side_effect=fence),
              patch.object(stop_resume.ProfileSwitchJournal, "save", new=save_journal),
              patch.object(self.client, "foreground_launch", side_effect=foreground),
              patch.object(self.client, "rows", [dict(row) for row in self.client.rows])):
            if checkpoint or failure == "registry-rollback":
                self.check_rejected_profile_restores_registry(member, APPROVED_MODEL_PROFILES, failure)
                interruption = ["interrupt"] if checkpoint else []
                self.assertEqual(events, ["stop", *interruption, "refuse", "resume", "accept"])
                self.assertIs(moves.read_member_move_claims(member.id).admitted, moves.NoAdmittedMemberMove.NONE)
                return

            def switch() -> stop_resume.ProfileSwitchConfirmed | stop_resume.ProfileSwitchPending | stop_resume.ProfileSwitchRolledBack:
                current = staff.by_id(member.id)
                assert current is not None
                return stop_resume.switch_profile(current, staff.snapshot(), target, "codex1", operation,
                    "fixture revision", original, publish_profile=lambda: events.append("publish"),
                    verify_profile=lambda: events.append("verify"),
                    restore_profile=lambda: events.append("restore"), pin_account=False)

            if closes_pane:
                pending = switch()
                assert isinstance(pending, stop_resume.ProfileSwitchPending), pending
                self.assertIn("continuation unconfirmed", pending.reason)
                self.assertEqual(staff.by_current_session(failed_destination), staff.by_id(member.id))
            if failure == "rollback-fence":
                for point in ("rollback reserved", "the rollback fence", "rolled back"):
                    with self.assertRaisesRegex(SystemExit, f"Fixture exit after {point}"):
                        _ = switch()
            if old_pane:
                with patch.object(self.client, "read", return_value="natedev .claude% unfinished"):
                    result = switch()
                self.assertEqual(self.client.closed, [])
                self.assertIn(old_pane, pane_record.read(self.client.session))
                self.assertEqual(self.tab_titles["w1:t9"], member.name)
                self.tab_titles["w1:t9"] = "stale title"
            else:
                result = switch()
            assert isinstance(result, stop_resume.ProfileSwitchRolledBack), result
            if failure == "start-refused":
                self.assertIn("Fixture destination remained at its shell.", result.reason)
            if rejected_profile:
                self.assertIn(rejection_reasons[failure], result.reason)
            if failure == "profile-mismatch":
                self.assertNotIn("w1:p6", [row["pane_id"] for row in self.client.rows])
                self.assertNotIn("w1:p6", pane_record.read(self.client.session))
            self.assertEqual(switch(), result)
            if old_pane:
                self.assertEqual(self.tab_titles["w1:t9"], member.name)
                self.assertEqual([row["pane_id"] for row in self.client.rows], ["w1:p2"])
        attempt = ["start", "stop destination"] if rejected_profile else ["start" if closes_pane else "refuse"]
        self.assertEqual(events, ["publish", "verify", "stop", *attempt, "restore", "resume", "accept"])
        self.assertEqual(staff.by_id(member.id), result.member)
        self.assertIs(moves.read_member_move_claims(member.id).admitted, moves.NoAdmittedMemberMove.NONE)
        if failure == "account-mismatch":
            self.set_test_accounts(claude="claude4")
            _ = checked_groups_file(role_map.groups_file())
            role_map.write_role_map(role_map.RoleMapChange("producers", "claude3", "Fixture account selection.",
                                                         datetime.now(timezone.utc).isoformat()))
            revision = moves.member_move_revision("producers", member=member.id, test_member=True)
            later_operation = sha256((member.name + "-later-account").encode()).hexdigest()[:32]
            account_move = moves.MemberMoveRequest(later_operation, revision, "claude4",
                                                    moves.NativeGroupMove(member.id, member.current_session))
            generation = moves.admit_authority_member_move(member.id, moves.AccountSelectionAdmission("producers", test_member=True),
                                                           account_move, "claude3")
            self.assertGreater(generation, 0)
            self.assertTrue(moves.finish_authority_member_move(member.id, later_operation, generation))

    def check_rejected_profile_restores_registry(self, member: staff.StaffRow, approved_profiles: str,
                                                 failure: str) -> None:
        from scripts.agents import set_model

        registry = models_registry.registry_path()
        key = f"producer.{member.name}"
        profiles = {"producer.other": "claude:sonnet:medium"}
        profiles["producer" if failure == "checkpoint-inherited" else key] = "claude:opus:high"
        _ = write_registry(registry, {"roles": profiles},
                           base_text=registry.read_text() + approved_profiles)
        before = models_registry.parse_registry(registry.read_text())["roles"]
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.",
                                                     datetime.now(timezone.utc).isoformat()))
        scope = set_model.ProfileMoveScope("producers", member.id)
        target = set_model.ProfileMoveTarget("gpt-test", "high", "codex1")
        request = member.name + "-request"
        preview = accounts.preview_move(scope, target, request)
        self.assertTrue(preview["eligible"], preview)
        if failure.startswith("checkpoint-"):
            with self.assertRaisesRegex(SystemExit, "Fixture checkpoint after profile publication"):
                _ = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
            self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"][key],
                             "codex:gpt-test:high, claude:opus:high")
            request_key = sha256(request.encode()).hexdigest()
            submission = moves.store_file().parent / "profile-move-requests" / f"{request_key}.json"
            fields = cast(dict[str, object], json.loads(submission.read_text()))
            self.assertEqual(fields["request_id"], request)
            _ = fields.pop("progress", None)
            atomic_file.write_text_atomic(submission, json.dumps(fields))
        result = accounts.apply_move(preview["preview_id"], request, scope=scope, target=target)
        self.assertEqual((result.exit_code, result.report.get("status")), (1, "rolled back"), result.report)
        self.assertIn("Fixture destination remained at its shell.", result.report["reason"])
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"], before)
        self.assertEqual(accounts.apply_move(preview["preview_id"], request, scope=scope, target=target), result)
        resolved = staff.resolve_owner(staff.snapshot(), member.id)
        assert isinstance(resolved, staff.StaffOwner), resolved
        self.assertEqual((resolved.native_session, resolved.family, resolved.generation), (member.current_session, "claude", 2))

    def test_profile_destination_requires_director_permissions_and_the_visible_profile(self) -> None:
        producer = fixture_member("test_producer", name="i1716-gomez-2-proof-producer")
        showrunner = fixture_member("test_showrunner", name="i1716-gomez-2-proof-showrunner")
        unit = fixture_member("test_unit", name="i1716-gomez-2-proof-unit", parent=showrunner.id)
        settings = models_registry.LaunchSettings("codex", "gpt-test", "high", "")
        home = self.root / ".codex2"
        account = accounts.CodexWorkersAccount("codex2", home)
        environment = {"CODEX_HOME": str(home)}
        permissions = ("--sandbox", "danger-full-access")
        started_at = datetime.now(timezone.utc)
        for member in (producer, showrunner, unit):
            with self.subTest(role=member.kind):
                identity = staff.native_id(fixture_runtime_id(member.name + "-destination"))
                native = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "fixture", environment)
                arguments = ("--model", "gpt-test", "-c", 'model_reasoning_effort="high"')
                pane = "w1:p2"
                launch = restart.ProfileSwitchLaunch(member, settings, account, self.root, "w1", member.name,
                    environment, arguments, restart.DirectorSwitchAdmission(),
                    start=restart.SavedProfileDestination(
                        restart.ProfileSwitchPane(self.client.session, pane, "fixture-terminal"), identity))
                foreground = herdr.ForegroundLaunch(native, 123, str(self.root), ["codex", *arguments])
                with (patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
                      patch.object(self.client, "foreground_launch", return_value=foreground) as observed,
                      patch.object(self.client, "native_pane_process", return_value=native),
                      patch.object(self.client, "command_terminal", return_value="fixture-terminal"),
                      patch.object(self.client, "command_footer", return_value=("gpt-other high",)) as footer):
                    with self.assertRaisesRegex(ValueError, "live profile does not match"):
                        _ = restart.start_profile_destination(launch, pane, self.client, started_at=started_at)
                    footer.return_value = ("gpt-test high",)
                    observed.return_value = replace(foreground, arguments=[*foreground.arguments, *permissions])
                    with self.assertRaisesRegex(ValueError, "permissions"):
                        _ = restart.start_profile_destination(launch, pane, self.client, started_at=started_at)
                    observed.return_value = foreground
                    proved = restart.start_profile_destination(launch, pane, self.client, started_at=started_at)
                self.assertEqual(proved, restart.ProvedSwitchDestination(
                    identity, pane, staff.NativeOwnerStart("codex", remote.local_machine(), started_at)))

    def test_source_release_keeps_unavailable_backend_evidence_unproved(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "worker", "alpha", staff.STAFF_ROOT, current_session=identity)
        with patch.object(herdr, "read_conversation", return_value=herdr.UnknownConversation("source identity unreadable")):
            result = stop_resume.release_source(row, staff.BACKEND_UNAVAILABLE)
        self.assertIsInstance(result, SourceReleaseUnknown)
        assert isinstance(result, SourceReleaseUnknown)
        self.assertIn("source identity unreadable", result.reason)
        self.kill.assert_not_called()

    def test_codex_release_refuses_a_hosted_thread_without_a_signal_target(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "worker", "alpha", staff.STAFF_ROOT, current_session=identity)
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[]),
              patch.object(runtime_sessions, "session_liveness", return_value=runtime_sessions.SessionNotLive()),
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({identity: ()}, ()))):
            result = stop_resume.release_source(row, staff.CodexBackend(self.root / "codex"))
        self.assertIsInstance(result, SourceReleaseUnknown)
        assert isinstance(result, SourceReleaseUnknown)
        self.assertIn("no unique signal target", result.reason)
        self.kill.assert_not_called()

    def test_claude_release_ignores_unrelated_unknown_codex_processes(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "worker", "alpha", staff.STAFF_ROOT, current_session=identity)
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[]),
              patch.object(runtime_sessions, "session_liveness", return_value=runtime_sessions.SessionNotLive()) as claude,
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations(
                  {}, ("pid 998071 (Codex thread unknown)",))) as codex):
            result = stop_resume.release_source(row, staff.ClaudeBackend())
        self.assertIsInstance(result, SourceReleased)
        claude.assert_called_once_with(identity)
        codex.assert_not_called()
        self.kill.assert_not_called()

    def test_codex_release_does_not_read_an_unreadable_claude_registry(self) -> None:
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "worker", "alpha", staff.STAFF_ROOT, current_session=identity)
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[]),
              patch.object(runtime_sessions, "session_liveness", side_effect=OSError("Claude registry unreadable")) as claude,
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, ()))):
            result = stop_resume.release_source(row, staff.CodexBackend(self.root / "codex"))
        self.assertIsInstance(result, SourceReleased)
        claude.assert_not_called()
        self.kill.assert_not_called()

    def test_direct_stop_keeps_shared_unknown_evidence_failed_and_preserves_the_prompt(self) -> None:
        identity = self.entry["session_id"]
        self.entry["kind"] = "codex"
        pane_record.write("agents", self.entry)
        prompt = stall_watch.STATE_DIR / "selected.prompt.json"
        with prompt.open("w") as output:
            json.dump({"session_id": identity, "key": "selected-prompt"}, output)
        before = {path: path.read_bytes() for path in stall_watch.STATE_DIR.iterdir()}
        with (patch.object(herdr, "_scan_herdr_processes", return_value=[]),
              patch.object(runtime_sessions, "session_liveness", return_value=runtime_sessions.SessionNotLive()),
              patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations(
                  {}, ("pid 998071 (Codex thread unknown)",)))):
            result = stop_resume.stop(identity)
        self.assertIsInstance(result, stop_resume.StopFailed)
        self.assertIsInstance(result, stop_resume.StopUnproved)
        self.assertEqual({path: path.read_bytes() for path in stall_watch.STATE_DIR.iterdir()}, before)
        self.kill.assert_not_called()

    def test_stop_proves_an_idle_restarted_codex_process_with_the_staff_current_session(self) -> None:
        identity = self.entry["session_id"]
        self.entry["kind"] = "codex"
        pane_record.write("agents", self.entry)
        self.client.rows.insert(0, {"pane_id": "w1:p1", "workspace_id": "w1", "label": "unnamed"})
        row = staff.StaffRow(staff.StaffId("stable-row"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(identity))
        self.process.side_effect = self.alive_until_kill
        self.client.process_info = {"foreground_processes": [
            {"pid": 123, "argv": ["codex", "resume", identity], "cwd": str(self.root)}]}
        def native_process(pid: int, kind: str,
                           reported: str | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> pane_reader.NativeAgentProcess:
            del reported
            self.assertEqual((pid, kind), (123, "codex"))
            processes = pane_reader.json_items(self.client.process_info["foreground_processes"], "fixture foreground processes")
            if pane_reader.json_object(processes[0], "fixture Codex process")["argv"] != ["codex", "resume", identity]:
                raise ValueError(f"pid {pid}: Codex launch identity is unavailable")
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "generation-1", {})
        def pane_activity(pane: str) -> herdr.PaneRunning:
            self.assertEqual(pane, "w1:p2")
            return herdr.PaneRunning(("codex",))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "pane_activity", side_effect=pane_activity),
              patch.object(self.client, "result", side_effect=self.client_result),
              patch.object(herdr, "codex_conversations", side_effect=self.codex_until_signal),
              patch.object(pane_reader, "native_process", side_effect=native_process) as native):
            self.assertEqual(stop_resume.stop("stable-row"), stop_resume.Stopped(identity, 123))
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
        self.assertEqual(native.call_args_list, [
            call(123, "codex", identity),
            call(123, "codex"),
            call(123, "codex"),
            call(123, "codex"),
        ])

    def test_stop_finds_an_unnamed_resumed_codex_pane(self) -> None:
        identity = self.entry["session_id"]
        self.entry["kind"] = "codex"
        pane_record.write("agents", self.entry)
        row = staff.StaffRow(staff.StaffId("stable-row"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(identity))
        _ = self.client.rows[0].pop("agent_session")
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.client.process_info = {"foreground_processes": [
            {"pid": 123, "argv": ["codex", "resume", identity], "cwd": str(self.root)}]}
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "pane_activity", return_value=herdr.PaneRunning(("codex",))),
              patch.object(self.client, "result", side_effect=self.client_result),
              patch.object(herdr, "codex_conversations", side_effect=self.codex_until_signal)):
            self.assertEqual(stop_resume.stop("stable-row"), stop_resume.Stopped(identity, 123))
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])

    def test_stop_skips_an_unnamed_pane_without_the_selected_codex_conversation(self) -> None:
        identity = self.entry["session_id"]
        self.entry["kind"] = "codex"
        pane_record.write("agents", self.entry)
        row = staff.StaffRow(staff.StaffId("stable-row"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(identity))
        _ = self.client.rows[0].pop("agent_session")
        observations: list[tuple[dict[str, tuple[int, ...]], list[str]]] = [
            ({"other-thread": (987,)}, []), ({}, []), ({}, ["test-tab (Codex thread unknown)"])]
        for observed in observations:
            with (self.subTest(observed=observed),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                  patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations(observed[0], tuple(observed[1])))):
                result = stop_resume.stop("stable-row")
                self.assertIsInstance(result, stop_resume.StopFailed if observed[1] else stop_resume.NotRunning)
                self.kill.assert_not_called()

    def test_registry_removal_does_not_resume_until_the_saved_process_exits(self) -> None:
        self.live.side_effect = [sessions.LiveSessionProcess(123), sessions.LiveSessionProcess(123),
                                 sessions.SessionNotLive(), sessions.SessionNotLive()]
        self.process.side_effect = self.alive_until_kill
        def start(*_command: str) -> str:
            self.assertGreater(self.process.call_count, 4, "registry deletion is not process exit")
            self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
            return ""
        self.start.side_effect = start
        self.assertEqual(stop_resume.move("alpha", "claude4", why="limit"),
                         stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4"))

    def test_stop_confirms_exit_after_kill(self) -> None:
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped("019b3a40-4250-7000-8000-000000000102", 123))
        self.assertGreater(self.process.call_count, 4)
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])

    def test_account_move_releases_the_director_group_after_the_process_exits(self) -> None:
        identity = self.entry["session_id"]
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill

        def release(session: str, *, force: bool = False, stopped: bool = False) -> send.Result:
            self.assertEqual(session, identity)
            self.assertTrue(force)
            self.assertTrue(stopped)
            self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM), call(123, signal.SIGKILL)])
            self.start.assert_not_called()
            return send.Result("queued", "fixture offline queue")

        with patch.object(send, "release_director_batch", side_effect=release) as flush:
            result = stop_resume.move("alpha", "claude4", why="limit")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        flush.assert_called_once_with(identity, force=True, stopped=True)

    def test_stop_queues_the_director_group_after_exit(self) -> None:
        identity = self.entry["session_id"]
        director = fixture_member("showrunner", name="selected", runtime_id=identity)
        key = review_hold.BatchRecipientKey.director(identity)
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill
        relay_state = self.root / "message-state"
        with (patch.object(review_hold, "_run_timer", return_value=True),
              patch.object(send, "STATE", relay_state),
              patch.object(send, "relay") as relay, redirect_stderr(io.StringIO()) as errors):
            _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", 1, "Saved report."),
                                                  urgent=False, wait=review_hold.BatchWait.DIRECTOR,
                                                  director_owner=director.id)
            address = send.staff_queue_key(director.id)
            queue = send.queue_path(address)

            def signal_process(_pid: int, _number: int) -> None:
                self.assertFalse(queue.exists())

            self.kill.side_effect = signal_process
            self.assertEqual(stop_resume.stop(identity), stop_resume.Stopped(identity, 123))
            self.assertTrue(queue.exists(), errors.getvalue())
            entry, = send.read_queue(queue)
        relay.assert_not_called()
        self.assertEqual(entry["to"], address)
        self.assertIn("Saved report.", entry["text"])
        self.assertFalse(review_hold.has_producer_batch(key))

        with self.subTest(timer_holds_group=True):
            self.kill.reset_mock()
            self.clock.elapsed = 0
            _ = write_config_fixture(self.root / "configuration/send.conf")
            timer_has_lock, stop_finished = Event(), Event()
            results: list[send.Result] = []
            mailbox = send.ConversationRecipient(send.machine(), identity)
            replacement = send.ClaudeDeliveryAttempt(mailbox, 124, "generation-2", str(self.root / "replacement.sock"))
            plan = send.RelayAttempt(send.Message(f"uds:{replacement.socket}", "", "", "", None,
                                                  claude_attempt=replacement))
            replacement_record: sessions.SessionRecord = {
                "sessionId": identity, "pid": replacement.pid, "procStart": replacement.started,
                "name": "selected", "messagingSocketPath": replacement.socket, "updatedAt": 1,
                "tmux": "", "formerNames": [],
            }

            def process_started(pid: int) -> str:
                return replacement.started if pid == replacement.pid else "generation-1"

            with (patch.object(send, "STATE", relay_state), patch.object(send, "relay") as relay,
                  patch.object(send, "relay_plan", return_value=plan) as selected_plan,
                  patch.object(send, "resolve_recipient", return_value=send.ClaudeRecipient(mailbox.address)),
                  patch.object(sessions, "live_sessions", return_value=[replacement_record]),
                  patch.object(sessions, "process_start", side_effect=process_started),
                  patch.object(unit_lookup, "current_claude_record", return_value=replacement_record),
                  patch.object(review_hold, "_run_timer", return_value=True),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(send.pending(mailbox.address).count("Saved report."), 1)
                _ = review_hold.keep_producer_message(
                    key, review_hold.ReviewMessage("fixture", 1, "Report for the original process."),
                    urgent=False, wait=review_hold.BatchWait.DIRECTOR,
                    generation=review_hold.DirectorBatchGeneration(123, "generation-1"), director_owner=director.id)

                def timer() -> None:
                    with review_hold.pause_lock(staff.StaffId(key.value)):
                        timer_has_lock.set()
                        if stop_finished.wait(5):
                            results.append(send.release_director_batch(identity, force=True))

                thread = Thread(target=timer)
                thread.start()
                try:
                    self.assertTrue(timer_has_lock.wait(2))
                    began = time.monotonic()
                    self.assertEqual(stop_resume.stop(identity, deadline=began + 0.5),
                                     stop_resume.Stopped(identity, 123))
                    self.assertLess(time.monotonic() - began, 0.5)
                    self.assertEqual(errors.getvalue().count(f"director group for {identity}:"), 1)
                    self.assertFalse(queue.exists())
                finally:
                    stop_finished.set()
                    thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
                self.assertEqual([result.outcome for result in results], ["queued"], results)
                selected_plan.assert_called_once()
                relay.assert_not_called()
                self.assertEqual(send.pending(mailbox.address).count("Report for the original process."), 1)
                self.assertEqual(send.pending(mailbox.address), "")

    def test_failed_director_release_does_not_block_stop_resume_or_account_move(self) -> None:
        identity = self.entry["session_id"]
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill
        failure = send.Result("failed", "fixture director release failed")
        with (patch.object(send, "release_director_batch", return_value=failure) as release,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped(identity, 123))
            self.assertIsInstance(stop_resume.resume("alpha"), stop_resume.ClaudeUp)
            self.kill.reset_mock()
            self.launched.clear()
            self.assertIsInstance(stop_resume.move("alpha", "claude4", why="limit"), stop_resume.ClaudeUp)
        self.assertEqual(release.call_args_list, [
            call(identity, force=True, stopped=True), call(identity, force=True), call(identity, force=True, stopped=True),
        ])
        self.assertEqual(errors.getvalue().count(f"director group for {identity}: {failure.detail}"), 3)
        self.kill.assert_any_call(123, signal.SIGTERM)

    def test_stop_continues_when_a_sender_holds_the_director_lock(self) -> None:
        identity = self.entry["session_id"]
        key = review_hold.BatchRecipientKey.director(identity)
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill
        locked, release = Event(), Event()

        def sender() -> None:
            with review_hold.pause_lock(staff.StaffId(key.value)):
                locked.set()
                _ = release.wait(5)

        thread = Thread(target=sender)
        thread.start()
        try:
            self.assertTrue(locked.wait(2))
            began = time.monotonic()
            with patch.object(send, "release_director_batch") as flush:
                result = stop_resume.stop("alpha", deadline=began + 0.5)
            self.assertLess(time.monotonic() - began, 0.5)
            self.assertEqual(result, stop_resume.Stopped(identity, 123))
            self.kill.assert_any_call(123, signal.SIGTERM)
            flush.assert_not_called()
        finally:
            release.set()
            thread.join(timeout=2)

    def test_stop_keeps_the_group_when_the_batch_state_or_key_state_lock_is_busy(self) -> None:
        identity = self.entry["session_id"]
        _ = fixture_member("showrunner", name="selected", runtime_id=identity)
        key = review_hold.BatchRecipientKey.director(identity)
        state = self.root / "message-state"
        state.mkdir()
        _ = write_config_fixture(self.root / "configuration/send.conf")
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill
        release_batch = send.release_director_batch

        def release(session: str, *, force: bool, stopped: bool) -> send.Result:
            result = release_batch(session, force=force, stopped=stopped)
            self.assertIsInstance(result, send.DirectorBatchLockBusy)
            self.assertEqual(result.outcome, "kept")
            self.assertIn(lock_path.name, result.detail)
            return result

        with patch.object(review_hold, "_run_timer", return_value=True):
            _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", 1, "Saved report."),
                                                  urgent=False, wait=review_hold.BatchWait.DIRECTOR)
            for lock_path in (key.state_path.with_suffix(".lock"), state / ".lock"):
                with (self.subTest(lock=lock_path.name), lock_path.open("a") as lock,
                      patch.object(send, "STATE", state),
                      patch.object(send, "release_director_batch", side_effect=release) as flush):
                    self.kill.reset_mock()
                    self.clock.elapsed = 0
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    began = time.monotonic()
                    self.assertEqual(stop_resume.stop(identity, deadline=began + 0.5),
                                     stop_resume.Stopped(identity, 123))
                    self.assertLess(time.monotonic() - began, 1)
                    flush.assert_called_once_with(identity, force=True, stopped=True)
                    self.kill.assert_any_call(123, signal.SIGTERM)
                self.assertTrue(review_hold.has_producer_batch(key))
                self.assertIn("Saved report.", key.state_path.read_text())
        self.assertFalse((state / "queue").exists())

    def test_stop_locks_out_the_first_director_group_until_after_the_signal(self) -> None:
        identity = self.entry["session_id"]
        key = review_hold.BatchRecipientKey.director(identity)
        self.assertFalse(key.state_path.exists())
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = self.alive_until_kill
        admitted: list[bool] = []

        def send_report() -> None:
            with review_hold.try_pause_lock(staff.StaffId(key.value)) as acquired:
                admitted.append(acquired)
                if acquired:
                    _ = review_hold.keep_producer_message(key, review_hold.ReviewMessage("fixture", 1, "New report."),
                                                          urgent=False, wait=review_hold.BatchWait.DIRECTOR)

        def signal_process(_pid: int, number: int) -> None:
            if number == signal.SIGTERM:
                sender = Thread(target=send_report)
                sender.start()
                sender.join(timeout=5)
                self.assertFalse(sender.is_alive())

        with patch.object(review_hold, "_run_timer", return_value=True):
            self.kill.side_effect = signal_process
            self.assertEqual(stop_resume.stop("alpha"), stop_resume.Stopped(identity, 123))
        self.assertEqual(admitted, [False])
        self.assertFalse(key.state_path.exists())

    def test_move_waits_for_exit_when_term_removes_the_registry_before_cleanup_finishes(self) -> None:
        identity = self.entry["session_id"]
        parent = fixture_member("showrunner", name="move-parent", doc=staff.LiveDoc(remote.local_machine(), self.root / "production.md"))
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        _ = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
        for exits, error in ((True, pane_reader.NativeRegistryUnavailable("pid 123: native registry identity is unavailable")),
                             (True, PermissionError("process read denied during exit")),
                             (False, pane_reader.NativeRegistryUnavailable("pid 123: native registry identity is unavailable"))):
            with self.subTest(exits=exits, error=error):
                self.clock.elapsed = 0
                self.launched.clear()
                self.kill.reset_mock()
                self.start.reset_mock()
                def registry(_session: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                    return sessions.SessionNotLive() if self.kill.called else sessions.LiveSessionProcess(123)

                self.live.side_effect = registry

                def process(_pid: int, _started: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                    return sessions.SessionNotLive() if exits and self.clock.elapsed >= 3 else sessions.LiveSessionProcess(123)

                def native(_pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
                    if self.kill.called:
                        raise error
                    return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "generation-1", {})

                def start(*_command: str) -> str:
                    self.assertGreaterEqual(self.clock.elapsed, 3)
                    return ""

                self.process.side_effect = process
                self.start.side_effect = start
                with patch.object(pane_reader, "native_process", side_effect=native), redirect_stderr(io.StringIO()) as output:
                    result = stop_resume.move("alpha", "claude4", why="limit")
                self.kill.assert_called_once_with(123, signal.SIGTERM)
                if isinstance(error, pane_reader.NativeRegistryUnavailable):
                    self.assertEqual(output.getvalue(), "")
                else:
                    self.assertIn("stop identity anomaly after SIGTERM:", output.getvalue())
                if exits:
                    self.assertEqual(result, stop_resume.ClaudeUp(identity, "w1:p2", "claude4"))
                    self.start.assert_called_once()
                else:
                    self.assertEqual(result, stop_resume.StopFailed(identity, "pid 123 is still running after SIGTERM"))
                    self.start.assert_not_called()

    def test_a_process_still_alive_after_kill_fails_and_never_resumes(self) -> None:
        self.live.return_value = sessions.LiveSessionProcess(123)
        result = stop_resume.move("alpha", "claude4", why="limit")
        self.assertIsInstance(result, stop_resume.StopFailed)
        assert isinstance(result, stop_resume.StopFailed)
        self.assertIn("123", result.reason)
        self.assertIn("SIGKILL", result.reason)
        self.start.assert_not_called()

    def test_self_move_hands_off_the_whole_batch_without_signalling(self) -> None:
        from scripts.production.staff_test_support import fixture_member, isolated_staff_file

        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        alpha = fixture_member("producer", name="alpha", runtime_id=self.entry["session_id"])
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(self.root / "sessions")})))
        self.add_beta()

        def confirm_start(argv: list[str], **_options: object) -> None:
            descriptor = os.dup(int(argv[argv.index("--ready-fd") + 1]))
            self.addCleanup(os.close, descriptor)
            _ = os.write(descriptor, b"1")

        caller = self.entry["session_id"]
        for platform, session, thread in (("linux", caller, ""), ("darwin", caller, ""), ("linux", "inherited", caller)):
            with (self.subTest(platform=platform, thread=thread),
                  patch.object(moves, "store_file", return_value=self.root / f"{platform}-{session}" / "moves.jsonl"),
                  patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session, "CODEX_THREAD_ID": thread}),
                  patch.object(stop_resume, "_detach", wraps=self.real_detach),
                  patch.object(models_registry, "producer_launch_settings",
                               return_value=models_registry.LaunchSettings("claude", "opus", "high", "")),
                  patch.object(sys, "platform", platform),
                  patch.object(subprocess, "run", return_value=subprocess.CompletedProcess[str]([], 0, "", "")) as run,
                  patch.object(subprocess, "Popen", side_effect=confirm_start) as popen):
                self.client.rows[0]["agent_session"] = None
                result = stop_resume.move_sessions(["beta", "alpha"], "claude4", why="limit", warn_seconds=3, cause="auto")
                self.assertEqual(moves.read_moves(), [])
                self.assertEqual(result, [stop_resume.MoveHandedOff("sid-beta"), stop_resume.MoveHandedOff("019b3a40-4250-7000-8000-000000000102")])
                invocation = run.call_args if platform == "linux" else popen.call_args
                self.assertIsNotNone(invocation)
                assert invocation is not None
                argv = cast(list[str], invocation.args[0])
                if platform == "linux":
                    self.assertEqual(argv[:5], ["systemd-run", "--user", "--collect", "--quiet", "--service-type=notify"])
                    self.assertIn("--property=UnsetEnvironment=CLAUDE_CODE_SESSION_ID", argv)
                    self.assertIn("--property=UnsetEnvironment=CODEX_THREAD_ID", argv)
                    self.assertLess(argv.index("--notify-systemd"), argv.index("--"))
                else:
                    self.assertTrue(cast(bool, invocation.kwargs["start_new_session"]))
                    self.assertLess(argv.index("--ready-fd"), argv.index("--"))
                self.assertNotIn("CLAUDE_CODE_SESSION_ID", cast(dict[str, str], invocation.kwargs["env"]))
                self.assertNotIn("CODEX_THREAD_ID", cast(dict[str, str], invocation.kwargs["env"]))
                self.assertEqual(cast(object, invocation.kwargs["stdin"]), subprocess.DEVNULL)
                self.assertIn("batch", argv)
                self.assertEqual(argv[argv.index("--cause") + 1], "auto")
                self.assertEqual(argv[argv.index("--target") + 1], "claude4")
                self.assertEqual(argv[argv.index("--") + 1:], ["sid-beta", alpha.id])
        self.kill.assert_not_called()
        self.start.assert_not_called()

    def test_self_move_uses_the_current_session_of_a_saved_staff_reference(self) -> None:
        current = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(current))
        saved = self.entry.copy()
        saved["session_id"] = row.id
        pane_record.save("agents", {saved["pane_id"]: saved})
        self.client.rows[0]["agent_session"] = None
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": current}),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,)))):
            result = stop_resume.move_sessions(["alpha"], "claude4", why="limit")
        self.assertEqual(result, [stop_resume.MoveHandedOff(current)])
        self.detach.assert_called_once()
        self.kill.assert_not_called()
        self.start.assert_not_called()

    def test_detached_self_move_respects_a_newer_move_of_the_same_session(self) -> None:
        identity = self.entry["session_id"]
        initial = datetime(2030, 1, 1, tzinfo=timezone.utc)
        for newer_runs_first, clock_reversed in ((True, False), (False, False), (True, True)):
            with self.subTest(newer_runs_first=newer_runs_first, clock_reversed=clock_reversed):
                self.detach.reset_mock()
                moves.store_file().unlink(missing_ok=True)
                log = self.root / f"ordered-move-{newer_runs_first}-{clock_reversed}.log"
                account_label = "claude2"
                now = Mock(return_value=initial)
                seed: moves.RequestedMove = {"kind": "requested", "tool": "claude", "at": initial.isoformat(),
                    "subject": "unrelated", "move_id": "earlier", "why": "earlier", "window": "unknown",
                    "from": "claude2", "to": "claude3", "scope": "session"}
                if clock_reversed:
                    moves.append_move(seed)

                def resumed(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
                    nonlocal account_label
                    account_label = target
                    return stop_resume.ClaudeUp(session, "w1:p2", target)

                with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}),
                      patch.object(stop_resume, "datetime", wraps=datetime, now=now),
                      patch.object(stop_resume, "_tab_of", return_value=herdr.TabSession("w1:p2", "alpha", "w1", identity)),
                      patch.object(stop_resume, "_record_launches"),
                      patch.object(stop_resume, "_load_batch_modules"),
                      patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
                      patch.object(stop_resume, "_resume_move", side_effect=resumed),
                      patch.object(stop_resume, "_send_move_push") as send):
                    self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
                    self.detach.assert_called_once()
                    argv = cast(list[str], self.detach.call_args.args[0])
                    _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
                    stopped.assert_not_called()
                    if newer_runs_first:
                        now.return_value = initial + timedelta(seconds=-1 if clock_reversed else 1)
                        self.assertIsInstance(stop_resume.move(identity, "claude3", why="second"), stop_resume.ClaudeUp)
                        if clock_reversed:
                            moves.append_move(moves.ConfirmedMove(kind="confirmed", tool="claude", at=initial.isoformat(),
                                subject=seed["subject"], move_id=seed["move_id"]))
                        now.return_value = initial + timedelta(seconds=2)
                        self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
                        stopped.assert_called_once_with(identity)
                        self.assertEqual(log.read_text().count("not moved: a newer move ran"), 1)
                    else:
                        self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 0)
                        self.assertEqual(account_label, "claude4")
                        now.return_value = initial + timedelta(seconds=1)
                        self.assertIsInstance(stop_resume.move(identity, "claude3", why="second"), stop_resume.ClaudeUp)
                        self.assertEqual(stopped.call_args_list, [call(identity), call(identity)])
                    send.assert_not_called()
                self.assertEqual(account_label, "claude3")
                self.assertFalse(moves.latest_request_path(identity).exists())
                self.assertEqual([entry["to"] for entry in moves.read_moves()
                                  if entry["kind"] == "requested" and entry["move_id"] != seed["move_id"]],
                                 ["claude3"] if newer_runs_first else ["claude4", "claude3"])
                with self.assertRaises(FileNotFoundError):
                    _ = moves.read_batch_result(argv[argv.index("--request-id") + 1])

    def test_same_account_move_supersedes_an_older_handoff(self) -> None:
        from scripts.agents import inventory

        identity = self.entry["session_id"]
        account_label = "claude3"
        log = self.root / "older-move.log"

        def listing() -> list[inventory.ListedSession]:
            return [inventory.ListedSession(identity, 123, "generation-1", "alpha", "top-level",
                                            self.root / f".{account_label}", "", "", "")]

        def resumed(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            nonlocal account_label
            account_label = target
            return stop_resume.ClaudeUp(session, "w1:p2", target)

        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}),
              patch.object(inventory, "listing", side_effect=listing),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", side_effect=resumed)):
            self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            latest = moves.read_latest_request(identity)
            self.assertIsInstance(latest, moves.LatestMoveRequest)
            _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

            holder = ExitStack()
            _ = holder.enter_context(staff.slot_operation(moves.native_row_key(identity), "alpha", join=False))

            waits: list[float] = []

            def operation_ends(deadline: float) -> bool:
                # Under load a later pass can find the row lock busy for a moment and wait again.
                waits.append(deadline)
                if len(waits) > 1:
                    time.sleep(0.05)
                    return time.monotonic() < deadline
                # The move by hand claims the busy row before it waits, so the older handoff cannot win.
                claim = moves.read_latest_request(identity)
                assert isinstance(claim, moves.LatestMoveRequest)
                self.assertNotEqual(claim, latest)
                self.assertEqual(claim.target, "claude3")
                holder.close()
                return True

            # alpha is on claude3, so the busy move skips the quota check, the same as on a free row.
            # Only the batch checks the target, before it resumes the stopped session.
            with (patch.object(stop_resume, "_await_row_operation", side_effect=operation_ends),
                  patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                      accounts.NamedAccount("claude3", self.root / ".claude3"))) as checked):
                moved = accounts.move("alpha", "claude3")
            self.assertTrue(waits)
            checked.assert_called_once()
            # The fixture has no live process for alpha, so the move by hand resumes it on claude3.
            self.assertEqual(moved, accounts.MoveStarted(
                identity, "claude3", f"{identity}: Claude is up on claude3 in w1:p2 (0.0 s)\n", "", 0))

            self.assertEqual(accounts.move("alpha", "claude3"),
                             accounts.MoveStarted(identity, "claude3", "alpha: already on claude3\n", "", 0))
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stopped.assert_called_once_with(identity)
        self.assertEqual(account_label, "claude3")
        self.assertFalse(moves.latest_request_path(identity).exists())
        self.assertEqual(log.read_text().count("not moved: a newer move ran"), 1)


    def test_group_move_clears_an_older_handoff_for_a_member_on_target(self) -> None:
        from scripts.agents import inventory

        identity = self.entry["session_id"]
        row = fixture_member("showrunner", name="alpha", runtime_id=identity)
        member = accounts.LiveGroupMember(identity, row.name, "showrunners", self.root / ".claude3")
        group = accounts.GroupMoveMembers((accounts.LiveStaffMoveMember(row, member),), (), False, frozenset({identity}))
        live = stop_resume.ClaudeUp(identity, "w1:p2", "claude3")
        log = self.root / "older-move.log"
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}),
              patch.object(inventory, "listing", return_value=[]),
              patch.object(inventory, "showrunner_registrations", return_value=inventory.ShowrunnerRegistrations(())),
              patch.object(accounts, "group_move_members", return_value=group),
              patch.object(accounts, "claude_account_dir", return_value=self.root / ".claude3"),
              patch.object(accounts, "set_group_account"),
              patch.object(accounts, "group_transition", return_value=accounts.NoGroupTransition()),
              patch.object(accounts, "current_move_account", return_value="claude3"),
              patch.object(stop_resume, "running_on_account", return_value=stop_resume.LiveMoveSource(live, 123, "test")),
              patch.object(member_account, "repair_home"),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=live) as resumed):
            self.assertEqual(stop_resume.move(row.id, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertIsInstance(accounts.move_group("showrunners", "claude3"), accounts.GroupMoveStarted)
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stopped.assert_not_called()
            resumed.assert_not_called()
        self.assertFalse(moves.latest_request_path(identity).exists())
        self.assertEqual(log.read_text().count("not moved: a newer move ran"), 1)

    def test_busy_member_gets_a_command_when_a_peer_handoff_is_superseded(self) -> None:
        identity = self.entry["session_id"]
        busy = fixture_member("producer", name="busy")
        log = self.root / "older-move.log"
        moved = stop_resume.ClaudeUp(identity, "w1:p2", "claude3")
        with (patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=moved) as resumed):
            with (staff.slot_operation(moves.native_row_key(busy.current_session), busy.name, join=False),
                  stop_resume.detached_moves()):
                a, other = stop_resume.move_sessions([busy.id, identity], "claude4", why="first")
            assert isinstance(a, moves.MoveWaitingForRow)
            self.assertIn("Run again:", accounts.move_result_line(a))
            self.assertEqual(a.command, moves.batch_move_command(busy.current_session, "claude4"))
            self.assertEqual(other, stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            self.assertEqual(stop_resume.move(identity, "claude3", why="second"), moved)
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stopped.assert_called_once_with(identity)
            self.assertEqual(resumed.call_args.args[:2], (identity, "claude3"))
        self.assertEqual(moves.pending_move_requests(), ())
        self.assertEqual(log.read_text().count("not moved: a newer move ran"), 1)

    def test_older_child_pane_read_failure_cannot_restore_a_completed_request(self) -> None:
        identity = self.entry["session_id"]
        log = self.root / "older-move.log"
        moved = stop_resume.ClaudeUp(identity, "w1:p2", "claude3")
        with (patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_send_move_push") as send,
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=moved)):
            with stop_resume.detached_moves():
                self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            self.assertEqual(stop_resume.move(identity, "claude3", why="second"), moved)
            with patch.object(pane_record, "read_strict", side_effect=OSError("pane read failed")):
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stalled = argv[argv.index("--request-id") + 1]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(stop_resume.main(["retry", stalled]), 0)
            self.assertEqual(output.getvalue().strip(), "No sessions need a move.")
            send.assert_not_called()
            stopped.assert_called_once_with(identity)
        self.assertEqual(moves.pending_move_requests(), ())

    def test_new_staff_membership_does_not_split_the_request_key(self) -> None:
        identity = self.entry["session_id"]
        log = self.root / "older-move.log"
        write = moves.write_latest_request

        def crash_after_write(native: str, request: moves.LatestMoveRequest, *, name: str = "") -> None:
            write(native, request, name=name)
            raise KeyboardInterrupt

        with (patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=stop_resume.ClaudeUp(identity, "pane", "claude4"))):
            with stop_resume.detached_moves():
                self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            _ = fixture_member("showrunner", name="alpha")
            row = fixture_member("showrunner", name="alpha", runtime_id=identity)
            self.assertNotEqual(row.id, identity)
            self.assertEqual(row.current_session, identity)
            with patch.object(moves, "write_latest_request", side_effect=crash_after_write), self.assertRaises(KeyboardInterrupt):
                _ = stop_resume.move(row.id, "claude3", why="second")
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stopped.assert_not_called()
        self.assertIn("not moved: a newer move ran", log.read_text())
        request, = moves.pending_move_requests()
        self.assertEqual(request.member.reference, identity)
        self.assertEqual(request.request.target, "claude3")
        self.assertEqual(list(moves.latest_request_path(identity).parent.iterdir()), [moves.latest_request_path(identity)])

    def test_superseded_child_reports_no_command_while_a_newer_move_holds_the_lock(self) -> None:
        identity = self.entry["session_id"]
        log = self.root / "older-move.log"
        with (patch.object(stop_resume, "_load_batch_modules"), patch.object(stop_resume, "_stop") as stopped):
            with stop_resume.detached_moves():
                self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            with staff.session_operation(identity, native_key=moves.native_row_key(identity)):
                moves.write_latest_request(identity, moves.LatestMoveRequest("b" * 32, "claude3"), name="alpha")
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stopped.assert_not_called()
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.assertIn("not moved: a newer move ran", log.read_text())
        self.assertNotIn("Run again", log.read_text())
        self.assertNotIn("batch --target", log.read_text())

    def test_retry_keeps_the_request_when_the_second_pane_read_fails(self) -> None:
        identity = self.entry["session_id"]
        path = moves.latest_request_path(identity)
        moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude4"), name="alpha")
        before = path.read_bytes()
        read = pane_record.read_strict
        panes = pane_record.record_path("agents")

        def read_damaged(owner: str) -> dict[str, pane_record.PaneLaunch]:
            _ = panes.write_text("{")
            return read(owner)

        with (patch.object(pane_record, "read_strict", side_effect=read_damaged) as second_read,
              patch.object(stop_resume, "_stop") as stopped, redirect_stderr(io.StringIO()) as error):
            self.assertEqual(stop_resume.main(["retry"]), 1)
        second_read.assert_called_once_with("agents")
        stopped.assert_not_called()
        self.assertEqual(len(error.getvalue().splitlines()), 1)
        self.assertIn("could not check the pending move", error.getvalue())
        self.assertEqual(path.read_bytes(), before)

    def test_retry_keeps_the_request_when_the_fresh_registry_process_start_is_unreadable(self) -> None:
        identity = fixture_runtime_id("appears-after-source-read")
        path = moves.latest_request_path(identity)
        moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude4"), name="late-session")
        before = path.read_bytes()
        pid = 994813

        def read_source(*_args: object, **_options: object) -> sessions.SessionNotLive:
            self.assertEqual(session_records.session_liveness(identity), sessions.SessionNotLive())
            _ = (sessions.sessions_dir() / f"{pid}.json").write_text(json.dumps({
                "sessionId": identity, "pid": pid, "name": "late-session", "messagingSocketPath": "",
                "procStart": "fixture-start", "updatedAt": 1,
            }))
            return sessions.SessionNotLive()

        def read_process(_pid: int, signum: int) -> None:
            self.assertEqual(signum, 0)

        with (patch.object(stop_resume, "running_on_account", side_effect=read_source),
              patch.object(session_records, "process_start", return_value=None),
              patch.object(os, "kill", side_effect=read_process),
              patch.object(stop_resume, "_stop") as stopped, redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.main(["retry"])

        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(result, 1)
        stopped.assert_not_called()
        self.assertEqual(errors.getvalue().splitlines(), [
            f"late-session: could not check the pending move: process identity unreadable for pid {pid}.",
        ])

    def test_legacy_result_and_retry_include_only_members_off_target(self) -> None:
        identity = self.entry["session_id"]
        self.add_beta()
        beta = pane_launch.reference_id(pane_record.read_strict("agents")["w1:p4"])
        legacy = moves.store_file().parent / "move-results" / f"{'a' * 32}.json"
        legacy.parent.mkdir(parents=True)
        report = json.dumps({"target": "claude4", "pending": [
            {"reference": identity, "name": "alpha"}, {"reference": beta, "name": "beta"}]})
        _ = legacy.write_text(report)
        self.launched.add(beta)
        advice = f"alpha: start a new move with {moves.batch_move_command(identity, 'claude4')}\n"
        for corrupt_claim in (False, True):
            with self.subTest(corrupt_claim=corrupt_claim):
                if corrupt_claim:
                    owner = fixture_member("test_producer", name="i1716-gomez-4-corrupt-legacy-producer")
                    claim = moves.store_file().parent / "member-move-claims" / moves.native_row_key(owner.id)
                    atomic_file.write_text_atomic(claim, '{"generation": "invalid"}')
                for command in ("result", "retry", "result"):
                    with (self.subTest(command=command), redirect_stdout(io.StringIO()) as shown,
                          redirect_stderr(io.StringIO()) as errors,
                          patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped):
                        self.assertEqual(stop_resume.main([command]), 0, errors.getvalue())
                        self.assertEqual(shown.getvalue(), advice)
                        stopped.assert_not_called()
                self.assertEqual(legacy.read_text(), report)
                self.assertEqual(moves.pending_move_requests(), ())

    def test_legacy_group_result_and_retry_preserve_the_group(self) -> None:
        identity = self.entry["session_id"]
        batch_id = "a" * 32
        legacy = moves.store_file().parent / "move-results" / f"{batch_id}.json"
        legacy.parent.mkdir(parents=True)
        report = json.dumps({"group": "showrunners", "target": "claude3",
                             "pending": [{"reference": identity, "name": "alpha"}]})
        _ = legacy.write_text(report)
        advice = f"alpha: start a new move with {moves.MOVE_COMMAND} batch --group showrunners -- {identity}\n"

        with (patch.object(accounts, "current_move_account", return_value="claude4"),
              patch.object(stop_resume, "_stop") as stopped):
            for command in ("result", "retry"):
                with self.subTest(command=command), redirect_stdout(io.StringIO()) as shown:
                    self.assertEqual(stop_resume.main([command, batch_id]), 0)
                    self.assertEqual(shown.getvalue(), advice)
        stopped.assert_not_called()
        self.assertEqual(legacy.read_text(), report)

    def test_retry_refuses_an_empty_native_id_before_reading_requests(self) -> None:
        alpha = self.entry["session_id"]
        self.add_beta()
        beta = pane_launch.reference_id(pane_record.read_strict("agents")["w1:p4"])
        request_id = "a" * 32
        for identity in (alpha, beta):
            moves.write_latest_request(identity, moves.LatestMoveRequest(request_id, "claude4"), name="alpha")
        paths = [moves.latest_request_path(identity) for identity in (alpha, beta)]
        requests = [path.read_bytes() for path in paths]
        legacy = moves.store_file().parent / "move-results" / f"{request_id}.json"
        legacy.parent.mkdir(parents=True)
        report = json.dumps({"target": "claude4", "pending": [{"reference": alpha, "name": "alpha"}]})
        _ = legacy.write_text(report)

        for arguments in (["result", request_id, alpha], ["retry", request_id, ""]):
            with (self.subTest(arguments=arguments), redirect_stderr(io.StringIO()) as errors,
                  patch.object(moves, "pending_move_requests", wraps=moves.pending_move_requests) as read_pending,
                  patch.object(moves, "read_pending_move_request", wraps=moves.read_pending_move_request) as read_one,
                  patch.object(moves, "read_batch_result", wraps=moves.read_batch_result) as read_legacy,
                  patch.object(self.client, "prompt") as prompt):
                with self.assertRaises(SystemExit) as rejected:
                    _ = stop_resume.main(arguments)
                self.assertEqual(rejected.exception.code, 2)
                self.assertIn("usage:", errors.getvalue())
                self.assertIn(arguments[0], errors.getvalue())
                read_pending.assert_not_called()
                read_one.assert_not_called()
                read_legacy.assert_not_called()
                prompt.assert_not_called()
                self.start.assert_not_called()
                self.assertEqual(self.client.prompts, [])
                self.assertEqual([path.read_bytes() for path in paths], requests)
                self.assertEqual(legacy.read_text(), report)

    def test_result_and_retry_skip_an_unavailable_staff_authority_without_claims(self) -> None:
        identity = self.entry["session_id"]
        batch = "a" * 32
        claims = moves.store_file().parent / "member-move-claims"
        for claim_state in ("absent", "empty", "finished"):
            if claim_state == "empty":
                claims.mkdir(parents=True)
            elif claim_state == "finished":
                test_member = fixture_member("test_showrunner", name="i1716-gomez-7-finished")
                atomic_file.write_text_atomic(claims / moves.native_row_key(test_member.id), '{"generation": 1}')
            for command, exact in (("result", False), ("retry", False), ("retry", True)):
                with (self.subTest(claim_state=claim_state, command=command, exact=exact),
                      patch.object(staff, "initial_snapshot", side_effect=OSError("Fixture authority is unavailable.")) as initial,
                      patch.object(staff, "local_snapshot", wraps=staff.local_snapshot) as local,
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                    arguments = [command, batch, identity] if exact else [command]
                    self.assertEqual(stop_resume.main(arguments), int(exact), errors.getvalue())
                    self.assertEqual(output.getvalue(), "" if exact else "No sessions need a move.\n")
                    self.assertEqual(errors.getvalue(), f"{identity}: no matching pending move request\n" if exact else "")
                    initial.assert_not_called()
                    local.assert_not_called()

    def test_live_result_and_retry_use_only_the_base_staff_reads(self) -> None:
        identity = self.entry["session_id"]
        owner = fixture_member("showrunner", name="alpha", runtime_id=identity)
        batch = "a" * 32
        path = moves.latest_request_path(identity)
        legacy = json.dumps({"request_id": batch, "target": "claude4", "name": owner.name, "native_session": identity})
        atomic_file.write_text_atomic(path, legacy)
        cases = (("result", batch, "claude3"), ("retry", "b" * 32, "claude4"), ("retry", batch, "claude4"))
        for command, requested, account in cases:
            mismatch = requested != batch
            arguments = [command, requested]
            if command == "retry":
                arguments.append(identity)
                (moves.store_file().parent / "member-move-claims").mkdir(exist_ok=True)
            up = stop_resume.ClaudeUp(identity, "w1:p2", account)
            with (self.subTest(command=command, mismatch=mismatch),
                  patch.object(staff, "initial_snapshot", wraps=staff.initial_snapshot) as initial,
                  patch.object(staff, "local_snapshot", wraps=staff.local_snapshot) as local,
                  patch.object(stop_resume, "_read_move_source", return_value=stop_resume.LiveMoveSource(up, 123, "fixture")),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(stop_resume.main(arguments), int(mismatch), errors.getvalue())
                self.assertEqual(output.getvalue(), "alpha: claude4\n" if command == "result" else "")
                self.assertEqual(errors.getvalue(), f"{identity}: no matching pending move request\n" if mismatch else "")
                self.assertEqual(initial.call_count, 0 if mismatch else 2)
                local.assert_not_called()
                if command == "result" or mismatch:
                    self.assertEqual(path.read_text(), legacy)
                else:
                    self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)

    def test_live_group_retry_resumes_a_pending_request_without_an_extra_staff_read(self) -> None:
        identity = self.entry["session_id"]
        owner = fixture_member("showrunner", name="alpha", runtime_id=identity)
        batch, target = "a" * 32, "claude4"
        moves.write_latest_request(identity, moves.LatestMoveRequest(batch, target, explicit_group_scope=True),
                                   name=owner.name)
        destination = stop_resume.ClaudeUp(identity, "w1:p2", target)
        with (patch.object(staff, "local_snapshot", wraps=staff.local_snapshot) as local,
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
              patch.object(stop_resume, "_resume_move", return_value=destination) as resume,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry", batch, identity]), 0, errors.getvalue())
        self.assertEqual(output.getvalue(), "The retry starts a new move request.\n")
        self.assertEqual(resume.call_count, 1)
        self.assertEqual(resume.call_args.args[:2], (identity, target))
        self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
        local.assert_not_called()

    def test_retry_names_an_invalid_file_and_moves_the_valid_member(self) -> None:
        identity = self.entry["session_id"]
        moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude4"), name="alpha")
        invalid = moves.latest_request_path("invalid")
        _ = invalid.write_text("{")
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry"]), 0)
        self.assertEqual([line for line in errors.getvalue().splitlines() if "Could not read move request" in line],
                         [f"Could not read move request {invalid.name}."])
        stopped.assert_called_once_with(identity)
        self.assertFalse(moves.latest_request_path(identity).exists())
        self.assertEqual(invalid.read_text(), "{")

    def test_retry_names_a_deeply_nested_file_and_moves_the_valid_member(self) -> None:
        identity = self.entry["session_id"]
        moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude4"), name="alpha")
        invalid = moves.latest_request_path(identity).with_name("native-" + "0" * 64)
        nested = "[" * 10_000 + "]" * 10_000
        _ = invalid.write_text(nested)
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.main(["retry"]), 0)
        self.assertEqual([line for line in errors.getvalue().splitlines() if "Could not read move request" in line],
                         [f"Could not read move request {invalid.name}."])
        stopped.assert_called_once_with(identity)
        self.assertFalse(moves.latest_request_path(identity).exists())
        self.assertEqual(invalid.read_text(), nested)

    def test_two_overlapping_retries_keep_one_request_when_the_first_fails(self) -> None:
        identity = self.entry["session_id"]
        moves.write_latest_request(identity, moves.LatestMoveRequest("a" * 32, "claude4"), name="alpha")
        retry_output = io.StringIO()
        overlap: list[int] = []

        def resumed(session: str, target: str, *_args: object) -> stop_resume.ResumeFailed | stop_resume.ClaudeUp:
            if not overlap:
                with redirect_stdout(retry_output):
                    overlap.append(stop_resume.main(["retry"]))
                return stop_resume.ResumeFailed(session, "fixture start failed")
            return stop_resume.ClaudeUp(session, "w1:p2", target)

        with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", side_effect=resumed),
              redirect_stderr(io.StringIO())):
            self.assertEqual(stop_resume.main(["retry"]), 1)
            self.assertEqual(overlap, [1])
            self.assertIn("Run again:", retry_output.getvalue())
            saved, = moves.pending_move_requests()
            self.assertEqual(saved.member.reference, identity)
            self.assertNotEqual(saved.request.request_id, "a" * 32)
            self.assertEqual(list((moves.store_file().parent / "move-results").glob("*.json")), [])
            stopped.assert_called_once_with(identity)
            self.assertEqual(stop_resume.main(["retry"]), 0)
        self.assertEqual(moves.pending_move_requests(), ())

    def test_staff_read_before_lock_leaves_the_request_for_retry(self) -> None:
        row = fixture_member("showrunner", name="fixture-runner")
        record = staff.initial_snapshot()
        log = self.root / "move.log"
        result = stop_resume.ClaudeUp(row.current_session, "w1:p2", "claude4")
        with (patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(row.current_session)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=result)):
            with stop_resume.detached_moves():
                self.assertIsInstance(stop_resume.move(row.id, "claude4", why="move"), stop_resume.MoveHandedOff)
            argv = cast(list[str], self.detach.call_args.args[0])
            saved = moves.read_latest_request(row.current_session)
            with patch.object(staff, "initial_snapshot", side_effect=[record, staff.StaffUnreadable("failed")]):
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
            stopped.assert_not_called()
            self.assertEqual(moves.read_latest_request(row.current_session), saved)
            self.assertEqual(stop_resume.main(["retry"]), 0)
            stopped.assert_called_once_with(row.id)
        self.assertFalse(moves.latest_request_path(row.current_session).exists())

    def test_retry_removes_a_request_for_a_missing_session(self) -> None:
        missing = "missing-record"
        moves.write_latest_request(missing, moves.LatestMoveRequest("a" * 32, "claude4"))
        with (patch.object(stop_resume, "stop_target", return_value=stop_resume.SessionNotFound(missing)),
              patch.object(stop_resume, "_stop") as stopped, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(stop_resume.main(["retry"]), 0)
        self.assertIn("session that no longer exists", output.getvalue())
        stopped.assert_not_called()
        self.assertEqual(moves.pending_move_requests(), ())

    def test_latest_request_wins_in_either_child_execution_order(self) -> None:
        identity = self.entry["session_id"]
        for newer_runs_first in (False, True):
            with self.subTest(newer_runs_first=newer_runs_first):
                self.detach.reset_mock()
                moves.store_file().unlink(missing_ok=True)
                account = "claude2"
                log = self.root / f"handoff-order-{newer_runs_first}.log"

                def resumed(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
                    nonlocal account
                    account = target
                    return stop_resume.ClaudeUp(session, "w1:p2", target)

                with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}),
                      patch.object(stop_resume, "_load_batch_modules"),
                      patch.object(stop_resume, "_record_launches"),
                      patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
                      patch.object(stop_resume, "_resume_move", side_effect=resumed),
                      patch.object(stop_resume, "_send_move_push") as send):
                    self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
                    self.assertEqual(stop_resume.move(identity, "claude3", why="second"), stop_resume.MoveHandedOff(identity))
                    older, newer = (cast(list[str], child.args[0]) for child in self.detach.call_args_list)
                    latest = moves.LatestMoveRequest(newer[newer.index("--request-id") + 1], "claude3")
                    self.assertEqual(moves.read_latest_request(identity), latest)
                    self.assertFalse(moves.store_file().exists())
                    _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
                    stopped.assert_not_called()
                    executions = ((newer, 0), (older, 1)) if newer_runs_first else ((older, 1), (newer, 0))
                    for argv, expected in executions:
                        self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), expected)
                        if argv is older and not newer_runs_first:
                            self.assertEqual(moves.read_latest_request(identity), latest)
                    stopped.assert_called_once_with(identity)
                    send.assert_not_called()
                self.assertEqual(account, "claude3")
                self.assertEqual(log.read_text().count("not moved: a newer move ran"), 1)
                self.assertFalse(moves.latest_request_path(identity).exists())
                self.assertEqual([row["kind"] for row in moves.read_journal()], ["requested", "confirmed"])
                self.assertEqual(list((moves.store_file().parent / "move-results").glob("*.json")), [])

    def test_move_handoff_does_not_read_or_change_a_corrupt_journal(self) -> None:
        self.add_beta()
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        before = (b'{"kind":"requested","at":"2026-01-01T00:00:00Z","tool":"claude",'
                  + b'"subject":"older","move_id":"older","from":"claude2","to":"claude3","why":"\xff","window":"unknown"}\n')
        _ = path.write_bytes(before)
        with (stop_resume.detached_moves(), patch.object(stop_resume, "_stop") as stopped,
              patch.object(stop_resume, "_send_move_push") as send):
            results = stop_resume.move_sessions([self.entry["session_id"], "sid-beta"], "claude4", why="move")
        self.detach.assert_called_once()
        stopped.assert_not_called()
        self.assertEqual(list((path.parent / "move-results").glob("*.json")), [])
        send.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(results, [stop_resume.MoveHandedOff(identity) for identity in (self.entry["session_id"], "sid-beta")])

    def test_retry_of_a_legacy_result_cannot_reverse_a_newer_move(self) -> None:
        identity = self.entry["session_id"]
        state = shutdown_state_root()
        state.mkdir()
        child_log = state / "first.log"
        request_ids: list[str] = []

        def resumed(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp | stop_resume.ResumeFailed:
            latest = moves.read_latest_request(session)
            assert isinstance(latest, moves.LatestMoveRequest)
            self.assertEqual(latest.target, target)
            request_ids.append(latest.request_id)
            if resume.call_count == 1:
                return stop_resume.ResumeFailed(session, "fixture start failed")
            return stop_resume.ClaudeUp(session, "w1:p2", target)

        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_send_move_push") as send,
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
              patch.object(stop_resume, "_resume_move", side_effect=resumed) as resume):
            self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            batch_id = argv[argv.index("--request-id") + 1]
            _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

            self.assertEqual(stop_resume.main(["batch", "--log", str(child_log), *argv[1:]]), 1)
            send.assert_called_once()
            self.assertIn("stop_resume.py retry", cast(RenderedPush, send.call_args.args[0]).values["action"])
            self.assertTrue(moves.latest_request_path(identity).exists())
            legacy = moves.store_file().parent / "move-results" / f"{batch_id}.json"
            legacy.parent.mkdir()
            before = json.dumps({"target": "claude4", "order_mark": None,
                                 "pending": [{"reference": identity, "name": "alpha"}]})
            _ = legacy.write_text(before)
            with redirect_stdout(io.StringIO()) as shown:
                self.assertEqual(stop_resume.main(["result", batch_id]), 0)
            self.assertIn("alpha", shown.getvalue())
            self.assertEqual(stop_resume.move(identity, "claude3", why="second"),
                             stop_resume.ClaudeUp(identity, "w1:p2", "claude3"))
            with redirect_stdout(io.StringIO()) as retry:
                self.assertEqual(stop_resume.main(["retry", batch_id]), 0)
            self.assertEqual([received.args[1] for received in resume.call_args_list], ["claude4", "claude3"])
            self.assertEqual(retry.getvalue().splitlines(), [
                f"alpha: start a new move with {moves.batch_move_command(identity, 'claude4')}",
            ])
            self.assertEqual(request_ids[0], argv[argv.index("--request-id") + 1])
            self.assertEqual(len(set(request_ids)), 2)
            self.assertEqual(legacy.read_text(), before)
            self.assertFalse(moves.latest_request_path(identity).exists())

    def test_fresh_group_command_moves_a_member_after_an_individual_move(self) -> None:
        identity = self.entry["session_id"]
        intent = moves.FollowGroupAccount("showrunners")
        log = self.root / "group-move.log"

        def resumed(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            return stop_resume.ClaudeUp(session, "w1:p2", target)

        with (patch.object(accounts, "current_move_account", return_value="claude4"),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
              patch.object(stop_resume, "_resume_move", side_effect=resumed) as resume):
            child_requests: list[str] = []
            for prior_move in (False, True):
                if prior_move:
                    self.assertIsInstance(stop_resume.move(identity, "claude3", why="individual"), stop_resume.ClaudeUp)
                with stop_resume.detached_moves():
                    self.assertEqual(stop_resume.move_sessions([identity], "claude4", why="group", intent=intent), [stop_resume.MoveHandedOff(identity)])
                argv = cast(list[str], self.detach.call_args.args[0])
                child_requests.append(argv[argv.index("--request-id") + 1])
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 0)
                self.assertFalse(moves.latest_request_path(identity).exists())
            self.assertNotEqual(child_requests[0], child_requests[1])
            self.assertEqual([received.args[1] for received in resume.call_args_list], ["claude4", "claude3", "claude4"])

    def test_attachment_and_native_move_refuse_when_the_other_holds_the_session(self) -> None:
        from scripts.production import add_unit
        from scripts.production.production_doc import Production, Refusal

        identity = self.entry["session_id"]
        owner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "fixture", staff.StaffRoot(),
                               current_session=staff.StaffId("runner-session"))
        production = Production(self.root / "production.md", "fixture", "main", self.root,
                                self.root / "unit-log.md", ZoneInfo("UTC"), owner)
        request = add_unit.RequestedUnitLaunch(production=production, branch="fixture-unit", worktree=self.root,
            plan=add_unit.Standby(), port=add_unit.OmittedCell(), timeout=1.0, requested_name="unit", unit="unit",
            session=add_unit.ResumedSession(identity, self.root, add_unit.AttachRunningSession()))
        arguments = ["--production", "fixture", "unit", "--attach", identity, "--cwd", str(self.root)]
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude4")
        for move_first in (True, False):
            with self.subTest(move_first=move_first):
                self.kill.reset_mock()
                moves.store_file().unlink(missing_ok=True)
                competed: list[stop_resume.MoveResult] = []
                attachment_errors = io.StringIO()

                def attach_account(*_args: object, **_options: object) -> Never:
                    if not move_first:
                        competed.append(stop_resume.move(identity, "claude4", why="move"))
                    raise Refusal("fixture reached attachment account selection")

                def prove_signal_target(pid: int, kind: str, process: pane_reader.NativeAgentProcess) -> bool:
                    self.assertEqual((pid, kind, process.current_identity), (123, "claude", identity))
                    self.assertEqual(add_unit.main(arguments), 2)
                    return True

                self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
                with (redirect_stderr(attachment_errors),
                      patch.object(add_unit, "read_production", return_value=production),
                      patch.object(add_unit, "launch_request", return_value=request),
                      patch.object(add_unit, "account_for_launch", side_effect=attach_account) as select_account,
                      patch.object(stop_resume, "_record_launches"),
                      patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
                      patch.object(stop_resume, "stop_target", return_value=identity),
                      patch.object(stop_resume, "running_on_account", return_value=stop_resume.LiveMoveSource(
                          replace(up, account="claude3", pid=123), 123, "generation-1")),
                      patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))),
                      patch.object(herdr, "check_native_target", side_effect=prove_signal_target if move_first else None,
                                   return_value=True),
                      patch.object(stop_resume, "_resume_move", return_value=up) as resumed):
                    if move_first:
                        self.assertEqual(stop_resume.move(identity, "claude4", why="move"), up)
                        self.assertIn("another operation holds this row", attachment_errors.getvalue())
                        select_account.assert_not_called()
                        self.kill.assert_called_once_with(123, signal.SIGTERM)
                        resumed.assert_called_once()
                    else:
                        self.assertEqual(add_unit.main(arguments), 2)
                        self.assertEqual(len(competed), 1)
                        self.assertIsInstance(competed[0], moves.MoveWaitingForRow)
                        self.kill.assert_not_called()
                        resumed.assert_not_called()
                        self.assertEqual(moves.read_moves(), [])

    def test_detached_batch_uses_the_same_moves_and_logs_each_member(self) -> None:
        log = self.root / "batch.log"

        def liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if identity == self.entry["session_id"] and not self.kill.called:
                return sessions.LiveSessionProcess(123)
            return sessions.SessionNotLive()

        self.live.side_effect = liveness
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "019b3a40-4250-7000-8000-000000000102"}), patch.object(subprocess, "run") as run, patch.object(subprocess, "Popen") as popen:
            result = stop_resume.main(["batch", "--target", "claude4", "--why", "limit", "--cause", "auto", "--log", str(log), "alpha", "missing"])
        self.assertEqual(result, 1)
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertIn('"result": "ClaudeUp"', log.read_text())
        self.assertIn('"result": "SessionNotFound"', log.read_text())
        self.assertEqual([entry.get("cause") for entry in moves.read_moves() if entry["kind"] == "requested"], ["auto", "auto"])
        self.start.assert_called_once()
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])
        self.seed.assert_called_once()
        run.assert_not_called()
        popen.assert_not_called()

    def test_batch_restarts_once_when_module_preload_fails(self) -> None:
        for second_failure in (False, True):
            with self.subTest(second_failure=second_failure):
                log = self.root / "preload.log"
                log.unlink(missing_ok=True)
                args = ["batch", "--target", "claude4", "--log", str(log), "alpha", "beta"]
                preload = [ImportError("mixed modules"), AttributeError("missing symbol") if second_failure else None]
                results = [stop_resume.ClaudeUp("alpha", "w1:p2", "claude4"),
                           stop_resume.ClaudeUp("beta", "w1:p4", "claude4")]

                def restart_batch(executable: str, command: list[str]) -> Never:
                    self.assertEqual(executable, sys.executable)
                    self.assertEqual(command[:2], [sys.executable, stop_resume.__file__])
                    self.assertEqual(log.read_text(),
                                     "batch startup: module preload failed (ImportError); restarting in a new interpreter\n")
                    raise SystemExit(stop_resume.main(command[2:]))

                with (patch.object(stop_resume, "_load_batch_modules", side_effect=preload) as load_modules,
                      patch.object(os, "execv", side_effect=restart_batch) as execv,
                      patch.object(stop_resume, "move_sessions", return_value=results) as move_sessions):
                    if second_failure:
                        with self.assertRaisesRegex(AttributeError, "missing symbol"):
                            _ = stop_resume.main(args)
                        move_sessions.assert_not_called()
                    else:
                        with self.assertRaises(SystemExit) as exited:
                            _ = stop_resume.main(args)
                        self.assertEqual(exited.exception.code, 0)
                        self.assertEqual(move_sessions.call_args.args, (["alpha", "beta"], "claude4"))
                        entries = [cast(dict[str, object], json.loads(line)) for line in log.read_text().splitlines()[1:]]
                        self.assertEqual([entry["session_id"] for entry in entries], ["alpha", "beta"])
                    execv.assert_called_once()
                    self.assertEqual(load_modules.call_count, 2)
                self.assertEqual(log.read_text().count("restarting in a new interpreter"), 1)

    def check_batch_moves_across_main_change(self) -> None:
        """Run the batch in a fresh interpreter with fake sessions."""
        from importlib import import_module

        from scripts.production import session_staff, worker

        production = import_module("scripts.production")
        self.add_beta()
        identity = self.entry["session_id"]
        third = pane_record.launch("w1:p6", "sid-gamma", str(self.root),
            {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3")}, ["claude", "-n", "gamma"])
        pane_record.write("agents", third)
        self.client.rows.append({"pane_id": "w1:p6", "terminal_id": "gamma-terminal", "label": "gamma",
                                 "workspace_id": "w1", "agent_session": {"kind": "id", "value": "sid-gamma"}})
        expected = [(identity, "w1:p2"), ("sid-beta", "w1:p4"), ("sid-gamma", "w1:p6")]
        members = [member for member, _pane in expected]
        checkout = self.root / "checkout/scripts/production"
        checkout.mkdir(parents=True)
        dependency = checkout / "session_staff.py"
        dependent = checkout / "worker.py"
        old_dependency = Path(session_staff.__file__).read_bytes()
        old_dependent = Path(worker.__file__).read_bytes()
        _ = dependency.write_bytes(old_dependency)
        _ = dependent.write_bytes(old_dependent)

        def publish_main(*_args: object) -> None:
            self.assertFalse(self.launched)
            _ = dependency.write_bytes(old_dependency + b"\nBatchRevision = 2\n")
            _ = dependent.write_bytes(old_dependent + b"\nfrom scripts.production.session_staff import BatchRevision\n")

        def stop_member(member: str) -> stop_resume.Stopped:
            return stop_resume.Stopped(member, 123)

        log = self.root / "batch.log"
        with (patch.object(production, "__path__", [str(checkout), str(Path(session_staff.__file__).parent)]),
              patch.object(stop_resume, "_stop", side_effect=stop_member),
              patch.object(stop_resume, "_warn_moves", side_effect=publish_main) as published):
            # The test fixtures import worker. Let the batch load it from the fixture checkout.
            del sys.modules[worker.__name__]
            delattr(production, "worker")
            status = stop_resume.main(["batch", "--target", "claude4", "--cause", "auto", "--warn-seconds", "1",
                                       "--log", str(log), *members])

        rows = [cast(dict[str, object], json.loads(line)) for line in log.read_text().splitlines()
                if line.startswith("{")]
        self.assertEqual([(row["result"], row["session_id"], row.get("pane_id"), row.get("account")) for row in rows],
                         [("ClaudeUp", member, pane, "claude4") for member, pane in expected])
        self.assertEqual(status, 0)
        self.assertEqual(self.launched, set(members))
        self.assertEqual(sys.modules[worker.__name__].__file__, str(dependent))
        published.assert_called_once()


    def test_reused_pid_generation_is_checked_before_each_signal(self) -> None:
        for changed_before_term in (True, False):
            with self.subTest(before_term=changed_before_term):
                self.kill.reset_mock()
                self.live.return_value = sessions.LiveSessionProcess(123)
                self.process.side_effect = ([sessions.SessionNotLive()] if changed_before_term else
                                           [sessions.LiveSessionProcess(123), sessions.SessionNotLive()])
                result = stop_resume.stop("alpha")
                self.assertIsInstance(result, stop_resume.NotRunning if changed_before_term else stop_resume.Stopped)
                self.assertEqual(self.kill.call_args_list, [] if changed_before_term else [call(123, signal.SIGTERM)])

    def test_absent_and_unknown_sessions_are_distinct_and_unsignalled(self) -> None:
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        self.live.return_value = sessions.SessionLivenessUnknown("registry unreadable")
        identity = "019b3a40-4250-7000-8000-000000000102"
        reason = f"{identity} is not proved live or stopped: 1 processes unknown, first: "\
            + f"{identity} (Claude session unknown: registry unreadable)"
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.StopUnproved(identity, reason))
        self.assertEqual(stop_resume.stop("elsewhere"), stop_resume.SessionNotFound("elsewhere"))
        self.assertEqual(stop_resume.resume("elsewhere", why="maintenance"), stop_resume.ResumeFailed("elsewhere", "unknown name"))
        self.kill.assert_not_called()
        self.start.assert_not_called()

    def test_stop_without_a_target_keeps_a_denied_registry_unknown(self) -> None:
        registry = sessions.sessions_dir()
        iterdir = Path.iterdir

        def list_folder(path: Path) -> Iterator[Path]:
            if path == registry:
                raise PermissionError(path)
            return iterdir(path)

        with patch.object(Path, "iterdir", new=list_folder):
            self.assertEqual(stop_resume.stop("elsewhere"),
                             stop_resume.StopUnproved("elsewhere", "session registry unreadable"))
        self.kill.assert_not_called()

    def test_tab_labels_are_exact_and_unidentified_or_ambiguous_tabs_never_signal(self) -> None:
        self.assertEqual(stop_resume.stop("alph"), stop_resume.SessionNotFound("alph"))
        self.client.rows.append({"pane_id": "w1:p4", "label": "empty", "workspace_id": "w1"})
        self.assertEqual(stop_resume.stop("empty"), stop_resume.SessionNotFound("empty"))
        self.client.rows.append({"pane_id": "w1:p5", "label": "alpha", "workspace_id": "w1",
                                 "agent_session": {"kind": "id", "value": "sid-other"}})
        self.assertEqual(stop_resume.stop("alpha"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        self.assertEqual(stop_resume.stop("019b3a40-4250-7000-8000-000000000102"), stop_resume.NotRunning("019b3a40-4250-7000-8000-000000000102"))
        self.kill.assert_not_called()
        self.start.assert_not_called()

    def test_resume_leaves_a_live_session_on_its_account_without_starting(self) -> None:
        self.client.native_ids["w1:p2"] = self.entry["session_id"]
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.assertEqual(stop_resume.resume("alpha", why="maintenance"), stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude3"))
        self.start.assert_not_called()

    def test_resume_proves_the_native_id_before_submitting_the_opening_work(self) -> None:
        def observe(pane: str, kind: str, timeout: float) -> str:
            self.assertEqual((pane, kind), ("w1:p2", "claude"))
            self.assertGreater(timeout, 0)
            self.assertEqual(self.client.prompts, [])
            self.start.assert_called_once()
            arguments = self._typed(cast(tuple[str, ...], self.start.call_args.args))
            self.assertNotIn("Continue where you stopped", " ".join(arguments))
            self.assertNotIn("STAFF_ID=", " ".join(arguments))
            return self.entry["session_id"]

        with patch.object(self.client, "native_session", side_effect=observe):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(len(self.client.prompts), 1)
        pane, opening = self.client.prompts[0]
        self.assertEqual(pane, "w1:p2")
        assert isinstance(opening.transcript, herdr.SessionTranscript)
        self.assertEqual(opening.transcript.session_id, self.entry["session_id"])
        self.assertIn("maintenance", opening.text)
        self.assertIn("Continue where you stopped", opening.text)


    def test_resume_identity_mismatch_or_missing_proof_dispatches_no_work(self) -> None:
        for proof in ("019b3a40-4250-7000-8000-000000000199", herdr_types.HerdrFailure("registry unavailable")):
            with self.subTest(proof=proof):
                self.launched.clear()
                self.client.prompts.clear()
                self.start.reset_mock()
                errors = io.StringIO()
                identity = staff.StaffId(self.entry["session_id"])
                row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             home=staff.SessionHome(self.root / ".claude3"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
                with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
                      patch.object(self.client, "native_session", return_value=proof if isinstance(proof, str) else "",
                                   side_effect=None if isinstance(proof, str) else proof),
                      redirect_stderr(errors)):
                    result = stop_resume.resume("alpha", why="maintenance")
                self.assertIsInstance(result, stop_resume.ClaudeUp)
                self.assertEqual(self.client.prompts, [])
                self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())
                self.assertIn("prompt identity anomaly:", errors.getvalue())
                self.detach.assert_called()

    def test_resume_retries_identity_until_proved_and_submits_one_prompt(self) -> None:
        errors = io.StringIO()
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             home=staff.SessionHome(self.root / ".claude3"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "native_session", side_effect=[
                  herdr_types.HerdrFailure("registry unavailable"), self.entry["session_id"]]) as observed,
              redirect_stderr(errors)):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(observed.call_count, 2)
        self.assertEqual(self.clock.elapsed, 0.5)
        self.assertEqual(len(self.client.prompts), 1)
        self.assertEqual(errors.getvalue(), "")

    def test_resume_retries_a_timed_out_identity_read_and_submits_one_prompt(self) -> None:
        errors = io.StringIO()
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             home=staff.SessionHome(self.root / ".claude3"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "native_session", side_effect=[
                  subprocess.TimeoutExpired("herdr pane process-info", 0.1), self.entry["session_id"]]) as observed,
              redirect_stderr(errors)):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(observed.call_count, 2)
        self.assertEqual(self.clock.elapsed, 0.5)
        self.assertEqual(len(self.client.prompts), 1)
        self.assertEqual(errors.getvalue(), "")

    def test_resume_rereads_another_sessions_registry_write(self) -> None:
        directory = sessions.sessions_dir()
        rewriting = directory / "4242.json"
        _ = rewriting.write_text("{")
        other = fixture_runtime_id("another registry session")
        _ = (directory / "4243.json").write_text(json.dumps({
            "pid": 4243, "sessionId": other, "procStart": "generation-1",
        }))
        finished = json.dumps({"pid": 4242, "sessionId": other, "procStart": "generation-1",
                               "name": "other", "messagingSocketPath": "", "updatedAt": 1})
        policy = sessions.retry_policy()
        read_text = Path.read_text
        reads = 0

        def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            nonlocal reads
            if path == rewriting:
                reads += 1
                if reads == policy.registry_reads + 1:
                    _ = rewriting.write_text(finished)
            return read_text(path, encoding=encoding, errors=errors)

        identity = self.entry["session_id"]

        def start(*_command: str) -> str:
            _ = (directory / "456.json").write_text(json.dumps({
                "pid": 456, "sessionId": identity, "procStart": "generation-1",
                "name": "alpha", "messagingSocketPath": "", "updatedAt": 2,
            }))
            return ""

        self.start.side_effect = start
        with (patch.object(time, "monotonic", lambda: self.clock.elapsed),
              patch.object(Path, "read_text", read),
              patch.object(sessions, "session_liveness", session_records.session_liveness)):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertEqual(result, stop_resume.ClaudeUp(identity, "w1:p2", "claude3"))
        self.assertGreater(reads, policy.registry_reads)
        self.start.assert_called_once()

    def test_resume_refuses_an_unreadable_possible_target_record(self) -> None:
        identity = self.entry["session_id"]
        path = sessions.sessions_dir() / "4242.json"
        for contents in ("{", json.dumps({"pid": 4242, "sessionId": identity, "procStart": "generation-1"})):
            with (self.subTest(contents=contents),
                  patch.object(sessions, "session_liveness", session_records.session_liveness)):
                _ = path.write_text(contents)
                result = stop_resume.resume("alpha", why="maintenance")
                self.assertEqual(result, stop_resume.ResumeFailed(identity, f"session registry unreadable: {path}"))
        self.start.assert_not_called()

    def test_resume_keeps_the_first_registry_error_when_the_retry_reaches_the_deadline(self) -> None:
        identity = self.entry["session_id"]
        first_file = sessions.sessions_dir() / "4242.json"
        reason = f"session registry unreadable: {first_file}"
        _ = first_file.write_text("{")
        first = sessions.SessionLivenessUnknown(reason, (first_file,))
        policy = sessions.SessionRetryPolicy(4, 0.125)
        for limit, extra_delay, reads in ((0.125, 0.0, 0), (0.25, 0.125, 0), (0.25, 0.0, 1)):
            self.clock.elapsed = 0

            def sleep(delay: float) -> None:
                self.advance(delay + extra_delay)

            with (self.subTest(limit=limit, extra_delay=extra_delay),
                  patch.object(time, "monotonic", lambda: self.clock.elapsed),
                  patch.object(time, "sleep", side_effect=sleep),
                  operation_deadline.within(limit),
                  patch.object(sessions, "session_liveness", return_value=first) as observe,
                  patch.object(sessions, "retry_policy", return_value=policy),
                  patch.object(session_records, "retry_policy", return_value=policy),
                  patch.object(sessions, "read_registry", wraps=sessions.read_registry) as read):
                result = stop_resume.resume("alpha")
            self.assertEqual(result, stop_resume.ResumeFailed(identity, reason))
            observe.assert_called_once_with(identity)
            self.assertEqual(read.call_count, reads)
            self.assertLessEqual(self.clock.elapsed, limit)
        self.start.assert_not_called()

    def test_resume_keeps_the_first_registry_error_when_startup_cannot_fit_a_retry(self) -> None:
        identity = self.entry["session_id"]
        unreadable = sessions.sessions_dir() / "4242.json"
        reason = f"session registry unreadable: {unreadable}"
        read_text = Path.read_text
        for poll_first, registry_reads, deadline, retry_delay, read_seconds in (
                (False, 1, 0.625, 0.75, 0.0),
                (False, 4, 0.625, 0.75, 0.0),
                (True, 1, 0.625, 0.75, 0.0),
                (True, 4, 0.625, 0.75, 0.0),
                (False, 1, 0.4, 0.1, 0.3)):
            _ = write_config_fixture(self.root / "configuration/shutdown.conf",
                                     f"start_seconds={deadline}\nstop_grace_seconds=2\n")
            self.clock.elapsed = 0
            self.launched.clear()
            unreadable.unlink(missing_ok=True)
            reads = 0

            def start(*_command: str) -> str:
                if not poll_first:
                    _ = unreadable.write_text("{")
                return ""

            def sleep(delay: float) -> None:
                if poll_first and self.clock.elapsed == 0 and delay == 0.5:
                    _ = unreadable.write_text("{")
                self.advance(delay)

            def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
                nonlocal reads
                if path == unreadable:
                    reads += 1
                    if reads == 1:
                        self.advance(read_seconds)
                return read_text(path, encoding=encoding, errors=errors)

            self.start.side_effect = start
            policy = sessions.SessionRetryPolicy(registry_reads, retry_delay)
            with (self.subTest(poll_first=poll_first, registry_reads=registry_reads, deadline=deadline),
                  patch.object(time, "monotonic", lambda: self.clock.elapsed),
                  patch.object(time, "sleep", side_effect=sleep),
                  patch.object(Path, "read_text", read),
                  patch.object(sessions, "session_liveness", session_records.session_liveness),
                  patch.object(sessions, "retry_policy", return_value=policy),
                  patch.object(session_records, "retry_policy", return_value=policy),
                  patch.object(sessions, "read_registry", wraps=sessions.read_registry) as retry):
                result = stop_resume.resume("alpha")
                self.assertEqual(result, stop_resume.ResumeFailed(identity, reason))
                self.assertEqual(reads, 2)
                self.assertEqual(self.clock.elapsed, deadline)
                retry.assert_not_called()

    def test_resume_reports_identity_failure_once_at_the_deadline(self) -> None:
        errors = io.StringIO()
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             home=staff.SessionHome(self.root / ".claude3"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "native_session", side_effect=herdr_types.HerdrFailure(
                  "registry unavailable")) as observed,
              redirect_stderr(errors)):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertGreater(observed.call_count, 1)
        self.assertEqual(self.clock.elapsed, conf.read("shutdown").number("start_seconds"))
        self.assertEqual(self.client.prompts, [])
        self.assertEqual(errors.getvalue().splitlines(), [
            f"{self.entry['session_id']}: prompt identity anomaly: registry unavailable"])
        self.detach.assert_called()

    def test_resume_prepares_the_transcript_cursor_before_launch(self) -> None:
        path = Path(str(cast(staff.SessionHome, pane_launch.config_home(self.entry)).path)) / "projects" / worktree_links.project_folder(Path(self.entry["cwd"])) / f"{self.entry['session_id']}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text('{"type":"assistant","message":{"content":"old context"}}\n')
        before = path.stat().st_size

        def start(*_command: str) -> str:
            with path.open("a") as stream:
                _ = stream.write(json.dumps({
                    "type": "user",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "message": {"role": "user", "content": "launch-time work"},
                }) + "\n")
            return ""

        self.start.side_effect = start
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity, worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(len(self.client.prompts), 1)
        cursor = self.client.prompts[0][1].cursor
        assert isinstance(cursor, herdr.TranscriptCursor)
        self.assertEqual(cursor.offsets[path], before)
        self.assertEqual(len(cursor.read_turns()), 1)

    def test_resume_identity_mismatch_dispatches_no_work_without_retry(self) -> None:
        proof = "019b3a40-4250-7000-8000-000000000199"
        errors = io.StringIO()
        identity = staff.StaffId(self.entry["session_id"])
        row = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity,
                             home=staff.SessionHome(self.root / ".claude3"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(self.client, "native_session", return_value=proof) as observed,
              redirect_stderr(errors)):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(self.client.prompts, [])
        self.assertEqual(errors.getvalue().splitlines(), [
            f"{identity}: prompt identity anomaly: observed {proof}"])
        observed.assert_called_once()
        self.assertEqual(self.clock.elapsed, 0)
        self.detach.assert_called()

    def test_resume_worker_uses_its_own_busy_pass_and_leaves_idle_workers_without_input(self) -> None:
        from scripts.direct import progress_history
        from scripts.production import worker

        parent = staff.StaffRow(staff.StaffId("director"), "unit", "director", staff.STAFF_ROOT,
                                current_session=staff.StaffId("native-director"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "alpha", staff.ReportsTo(parent.id),
                             current_session=staff.StaffId(self.entry["session_id"]),
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root),
                             role=staff.KnownWorkerRole("impl"))
        record = staff.StaffSnapshot((parent, row))
        for active in (progress_history.ActiveDispatch("own-dispatch", ("assign.sh",)), progress_history.NoActiveDispatch()):
            with (self.subTest(active=active),
                  patch.object(staff, "initial_snapshot", return_value=record),
                  patch.object(worker_panes, "worker_run", return_value=self.root) as run,
                  patch.object(progress_history, "active_dispatch", return_value=active) as read,
                  patch.object(worker, "resume_receipt", return_value=worker.DispatchSubmitted())):
                self.launched.clear()
                self.client.prompts.clear()
                result = stop_resume.resume(str(row.id), why="maintenance")
                self.assertIsInstance(result, stop_resume.ClaudeUp)
                if isinstance(active, progress_history.ActiveDispatch):
                    self.assertEqual(len(self.client.prompts), 1)
                    self.assertIn("Continue pass own-dispatch in this conversation", self.client.prompts[0][1].text)
                    self.assertNotIn("Worker ", self.client.prompts[0][1].text)
                else:
                    self.assertEqual(self.client.prompts, [])
                run.assert_called_once_with(row, record=record)
                read.assert_called_once_with(row.id, self.root)

    def test_named_resume_keeps_the_saved_assignment_when_the_worker_never_received_it(self) -> None:
        from scripts.direct import progress_history
        from scripts.production import worker

        parent = staff.StaffRow(staff.StaffId("director"), "unit", "director", staff.STAFF_ROOT,
                                current_session=staff.StaffId("native-director"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "alpha", staff.ReportsTo(parent.id),
                             current_session=staff.StaffId(self.entry["session_id"]),
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root),
                             role=staff.KnownWorkerRole("impl"))
        record = staff.StaffSnapshot((parent, row))
        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(worker_panes, "worker_run", return_value=self.root),
              patch.object(progress_history, "active_dispatch", return_value=progress_history.ActiveDispatch(
                  "own-dispatch", ("bash", "assign.sh", "saved prompt.md"))),
              patch.object(worker, "resume_receipt", return_value=worker.DispatchNotSubmitted())):
            result = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        text = "\n".join(prompt.text for _pane, prompt in self.client.prompts)
        self.assertIn("bash assign.sh 'saved prompt.md'", text)
        self.assertNotIn("Continue pass", text)

    def test_resume_director_submits_an_opening_prompt_with_idle_pane_workers(self) -> None:
        from scripts.lib.resume_message import IdleWorker, PaneWorkerResume, ResumeWorkers
        from scripts.production import worker

        row = staff.StaffRow(staff.StaffId("director"), "unit", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.entry["session_id"]), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("merge"))
        workers = ResumeWorkers(panes=[PaneWorkerResume(staff.StaffId("idle-worker"), IdleWorker())])
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(worker, "resume_workers", return_value=workers)):
            result = stop_resume.resume(str(row.id), why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.assertEqual(len(self.client.prompts), 1)
        text = self.client.prompts[0][1].text
        self.assertIn("You were stopped and resumed because maintenance.", text)
        self.assertIn("for messages kept while you were down", text)
        self.assertIn("Worker idle-worker: idle", text)
        self.assertIn("/unit:merge", text)
        self.assertIn("~/.claude/commands/unit/merge.md", text)

    def test_no_worker_mode_resumes_the_director_alone_with_the_notice(self) -> None:
        from scripts.lib.resume_message import IdleWorker, PaneWorkerResume, ResumeWorkers
        from scripts.production import worker
        from scripts.whoami import quota_state

        row = staff.StaffRow(staff.StaffId("director"), "unit", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(self.entry["session_id"]), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        workers = ResumeWorkers(panes=[PaneWorkerResume(staff.StaffId("idle-worker"), IdleWorker())])
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(quota_state, "no_worker_mode", return_value=True),
              patch.object(quota_state, "no_worker_notice", return_value="Codex workers have no capacity. Send no assign."),
              patch.object(worker, "resume_workers", return_value=workers) as listed):
            result = stop_resume.resume(str(row.id), why="maintenance")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        listed.assert_not_called()
        self.assertEqual(len(self.client.prompts), 1)
        text = self.client.prompts[0][1].text
        self.assertIn("You were stopped and resumed because maintenance.", text)
        self.assertIn("Codex workers have no capacity. Send no assign.", text)
        self.assertNotIn("Worker idle-worker", text)

    def test_no_worker_mode_refuses_a_codex_worker_before_any_launch(self) -> None:
        from scripts.message import session_records as sessions
        from scripts.whoami import quota_state

        parent = staff.StaffRow(staff.StaffId("director"), "unit", "director", staff.STAFF_ROOT,
                                current_session=staff.StaffId("native-director"), worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        row = staff.StaffRow(staff.StaffId("fixed-worker"), "worker", "alpha", staff.ReportsTo(parent.id),
                             current_session=staff.StaffId(self.entry["session_id"]), worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        for kind, held in (("codex", True), ("claude", True), ("codex", False)):
            with (self.subTest(kind=kind, held=held),
                  patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((parent, row))),
                  patch.object(pane_launch, "saved_kind", return_value=kind),
                  patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
                  patch.object(quota_state, "no_worker_mode", return_value=held)):
                self.launched.clear()
                result = stop_resume.resume(str(row.id), why="maintenance")
                if kind == "codex" and held:
                    self.assertEqual(result, stop_resume.ResumeFailed(self.entry["session_id"],
                                                                      "no-worker mode keeps Codex workers stopped"))
                    self.assertEqual(self.launched, set())
                else:
                    self.assertNotEqual(result, stop_resume.ResumeFailed(self.entry["session_id"],
                                                                         "no-worker mode keeps Codex workers stopped"))

    def test_empty_resume_message_adds_no_argument_in_the_current_pane(self) -> None:
        tab = herdr.TabSession("w1:p2", "alpha", "w1", self.entry["session_id"])
        with (fake_current_scope(self.root / "memory", "target.scope", conf_dir=self.root / "configuration") as updates,
              patch.object(os, "chdir"), patch.object(os, "execvpe", side_effect=SystemExit) as execute):
            with self.assertRaises(SystemExit):
                stop_resume._exec_in_own_pane(tab, self.entry, "claude3", "")  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(updates.read_text().splitlines(), [" ".join(
                ["--user", "set-property", "--runtime", "target.scope", *agent_scope.agent_memory_properties(runtime=True)])])
        self.assertNotIn("", cast(list[str], execute.call_args.args[1]))

    def test_resume_runs_account_exec_in_its_own_pane_with_one_message(self) -> None:
        self.entry["environment"].update(HERDR_PANE_ID="w9:p9", HERDR_WORKSPACE_ID="w9")
        pane_record.write("agents", self.entry)
        def run(*arguments: str) -> str:
            run_scope_preamble(arguments[3])
            return ""

        self.start.side_effect = run
        with fake_current_scope(self.root / "memory", "target.scope", conf_dir=self.root / "configuration") as updates:
            result = stop_resume.resume("alpha", why="maintenance")
            self.assertEqual(updates.read_text().splitlines(), [" ".join(
                ["--user", "set-property", "--runtime", "target.scope", *agent_scope.agent_memory_properties(runtime=True)])])
        self.assertEqual(result, stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude3"))
        self.start.assert_called_once()
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertEqual(command[:4], ("pane", "run", "w1:p2", "env"))
        self.assertFalse(any(part.startswith("SHOWRUNNER_") for part in command))
        self.assertIn("HERDR_PANE_ID=w1:p2", command)
        self.assertEqual(command[4:6], ("-u", "HERDR_TAB_ID"))
        self.assertIn("HERDR_WORKSPACE_ID=w1", command)
        self.assertLess(self.clock.elapsed, 1.0)
        self.detach.assert_called_once()
        index = command.index("exec")
        self.assertTrue(command[index - 1].endswith("accounts/accounts.py"))
        self.assertEqual(command[index + 1:], ("claude3", "--resume", "019b3a40-4250-7000-8000-000000000102", "-n", "alpha",
            "--remote-control", "alpha", "--settings", '{"disableAgentView": true}'))
        self.assertEqual(len(self.client.prompts), 1)
        pane, opening = self.client.prompts[0]
        self.assertEqual(pane, "w1:p2")
        self.assertIn("stopped and resumed", opening.text)
        self.assertIn("maintenance", opening.text)
        self.assertIn("Continue where you stopped", opening.text)
        self.assertEqual(self.client.closed, [])
        self.assertEqual(self.client.started, [])

    def test_resume_uses_code_mode_from_the_transcript_and_prepares_the_account(self) -> None:
        account_home = self.root / ".claude3"
        transcript = account_home / "projects" / "fixture" / f"{self.entry['session_id']}.jsonl"
        _ = transcript.write_text('{"type":"repl-mode","replMode":true}\n', encoding="utf-8")
        settings = account_home / ".claude.json"
        original = cast(dict[str, object], json.loads(settings.read_text(encoding="utf-8")))

        result = stop_resume.resume("alpha", why="maintenance")

        self.assertEqual(result, stop_resume.ClaudeUp(self.entry["session_id"], "w1:p2", "claude3"))
        self.start.assert_called_once()
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertIn(f"{code_mode.CODE_MODE_ENV}=1", command)
        self.assertEqual(command[command.index("-n") + 1], "alpha")
        self.assertEqual(command[command.index("--remote-control") + 1], "alpha")
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")),
                         {**original, "codeModeCaveatsAcceptedV1": True,
                          "codeModeAutoModeCaveatAcceptedV1": True})

    def test_resume_checks_the_new_session_after_a_code_mode_takeover(self) -> None:
        source = self.entry["session_id"]
        fresh = staff.native_id(fixture_runtime_id("resumed-code-mode-takeover"))
        account_home = self.root / ".claude3"
        transcript = account_home / "projects" / "fixture" / f"{source}.jsonl"
        _ = transcript.write_text('{"type":"repl-mode","replMode":false}\n', encoding="utf-8")
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        document = self.root / "production.md"
        _ = document.write_text("# Fixture production\n")
        stored = fixture_member("showrunner", name="alpha", runtime_id=source,
                                doc=staff.LiveDoc(remote.local_machine(), document))
        _ = staff.set_home(stored.id, staff.SessionHome(account_home))

        marked = staff.set_code_mode(stored.id)

        def start(row: staff.StaffRow, _record: staff.StaffSnapshot, _client: herdr.Herdr, *,
                  source_switch: code_mode.CodeModeSwitch, **_options: object) -> str:
            self.assertEqual(row, marked)
            self.assertEqual(source_switch.transcript, transcript)
            _ = staff.update_current_session(staff.native_id(source), fresh)
            return "w1:p9"

        def running(identity: str, pane: str, *, kind: str) -> stop_resume.ClaudeUp | sessions.SessionNotLive:
            self.assertEqual(kind, "claude")
            if identity == source:
                return sessions.SessionNotLive()
            self.assertEqual((identity, pane), (fresh, "w1:p9"))
            return stop_resume.ClaudeUp(identity, pane, "claude3")

        with (patch.object(restart, "start_row", side_effect=start) as started,
              patch.object(stop_resume, "running_on_account", side_effect=running)):
            result = stop_resume.resume("alpha", keep_workers=True)
            self.assertEqual(result, stop_resume.ClaudeUp(fresh, "w1:p9", "claude3"), repr(result))
        started.assert_called_once()
        self.start.assert_not_called()

    def test_resume_in_normal_mode_clears_the_key_and_keeps_remote_control(self) -> None:
        account_home = self.root / ".claude3"
        transcript = account_home / "projects" / "fixture" / f"{self.entry['session_id']}.jsonl"
        _ = transcript.write_text('{"type":"repl-mode","replMode":false}\n', encoding="utf-8")
        settings = account_home / ".claude.json"
        original = cast(object, json.loads(settings.read_text(encoding="utf-8")))

        with patch.dict(os.environ, {code_mode.CODE_MODE_ENV: "1"}):
            result = stop_resume.resume("alpha", why="maintenance")

        self.assertEqual(result, stop_resume.ClaudeUp(self.entry["session_id"], "w1:p2", "claude3"))
        self.start.assert_called_once()
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertEqual(command[command.index(code_mode.CODE_MODE_ENV) - 1], "-u")
        self.assertFalse(any(part.startswith(f"{code_mode.CODE_MODE_ENV}=") for part in command))
        self.assertEqual(command[command.index("--remote-control") + 1], "alpha")
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), original)

    def test_resume_standalone_claude_preserves_its_implicit_home(self) -> None:
        home = self.root / "source-home"
        home.mkdir()
        session = self.entry["session_id"]
        row = staff.create_session("alpha", session, staff.SessionLaunchFolder(remote.local_machine(), self.root),
                                   staff.SessionHome(home / ".claude"))
        entry = pane_record.launch("w1:p2", session, str(self.root), {"HOME": str(home)}, ["claude", "-n", "alpha"])
        pane_record.write("agents", entry)
        resumed = stop_resume.resume("alpha", why="maintenance")
        self.assertIsInstance(resumed, stop_resume.ClaudeUp, resumed)
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertIn(f"HOME={home}", command)
        self.assertEqual(command[command.index("CLAUDE_CONFIG_DIR") - 1], "-u")
        self.assertFalse(any(part.startswith("CLAUDE_CONFIG_DIR=") for part in command))
        self.assertEqual(command[command.index("exec") + 1], "claude")
        self.assertFalse((home / ".claude.json").exists())
        with (patch.object(accounts, "_launch_member", return_value=member_launch.LaunchWithoutStaff()),
              patch.object(Path, "cwd", return_value=self.root), patch.object(os, "execvpe") as execute):
            _ = accounts.exec_prepared_agent("claude", "claude", ["--resume", session],
                {"HOME": str(home), "RELAUNCH_PROMPT_DELIVERY": "pane"})
        execute.assert_called_once()
        self.assertIsInstance(herdr.claude_trust(self.root, home / ".claude.json"), herdr.Trusted)
        self.assertEqual(staff.snapshot().by_id(row.id), row)

    def test_resume_launches_in_the_saved_move_destination(self) -> None:
        from scripts.worktree import worktrees

        old = self.root / "old checkout"
        new = self.root / "new checkout"
        (old / "crates").mkdir(parents=True)
        self.entry["cwd"] = str(old / "crates")
        pane_record.write("agents", self.entry)
        identity = worktrees.FolderIdentity.read(old)
        _ = old.rename(new)
        move = worktrees.WorktreeMove(old, new, "origin", "alpha", "test", worktrees.MoveOutput.LIVE_UNIT)
        journal = worktrees.MoveJournal(move, identity, identity, "", Path(".git"), (), worktrees.MoveStage.FINISHED)
        with patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktrees")}):
            worktrees.write_move(journal)
            result = stop_resume.resume("alpha", why="worktree move")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.start.assert_called_once()
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertEqual(command[command.index("resume") + 1], str(new / "crates"))

    def test_saved_launch_resume_moves_the_conversation_to_the_moved_folder_project(self) -> None:
        from scripts.worktree import worktrees

        old = self.root / "old checkout"
        new = self.root / "new checkout"
        (old / "crates").mkdir(parents=True)
        self.entry["cwd"] = str(old / "crates")
        pane_record.write("agents", self.entry)
        identity = self.entry["session_id"]
        earlier = self.root / ".claude3" / "projects" / worktree_links.project_folder(old / "crates")
        earlier.mkdir(parents=True)
        for transcript in (self.root / ".claude3" / "projects").glob(f"*/{identity}.jsonl"):
            _ = transcript.rename(earlier / transcript.name)
        folder_identity = worktrees.FolderIdentity.read(old)
        _ = old.rename(new)
        move = worktrees.WorktreeMove(old, new, "origin", "alpha", "test", worktrees.MoveOutput.LIVE_UNIT)
        journal = worktrees.MoveJournal(move, folder_identity, folder_identity, "", Path(".git"), (),
                                        worktrees.MoveStage.FINISHED)
        with patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktrees")}):
            worktrees.write_move(journal)
            result = stop_resume.resume("alpha", why="account move")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        destination = self.root / ".claude3" / "projects" / worktree_links.project_folder(new / "crates")
        self.assertTrue((destination / f"{identity}.jsonl").is_file())
        self.assertFalse((earlier / f"{identity}.jsonl").exists())

    def test_resume_uses_the_saved_folder_with_an_incomplete_move_record(self) -> None:
        from scripts.worktree import worktrees

        saved = self.root / "saved checkout"
        saved.mkdir()
        self.entry["cwd"] = str(saved)
        pane_record.write("agents", self.entry)
        with patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktrees")}):
            record = worktrees.move_file(saved)
            record.parent.mkdir(parents=True)
            _ = record.write_text("{}")
            result = stop_resume.resume("alpha", why="worktree move")
            _ = record.write_text(json.dumps({"old": str(saved)}))
            self.assertEqual(worktrees.moved_launch_folder(saved), saved)
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        self.start.assert_called_once()
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertEqual(command[command.index("resume") + 1], str(saved))

    def test_resume_returns_before_the_stay_window_and_detaches_its_generation(self) -> None:
        result = stop_resume.resume("alpha", why="maintenance")
        self.assertLess(self.clock.elapsed, conf.read("shutdown").number("stay_seconds"))
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        arguments = cast(list[str], self.detach.call_args.args[0])
        self.assertEqual(arguments[:3], ["stay", "--session", "019b3a40-4250-7000-8000-000000000102"])
        self.assertEqual(arguments[arguments.index("--pid") + 1], "456")
        self.assertIn("generation-1", arguments)
        self.assertEqual(arguments[arguments.index("--why") + 1], "maintenance")
        self.start.assert_called_once()

    def run_stay_child(self, *, requester: str = "", why: str = "usage limit") -> tuple[int, str]:
        def exits_soon(_pid: int, _generation: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            return sessions.LiveSessionProcess(456) if self.clock.elapsed < 0.6 else sessions.SessionNotLive()
        self.process.side_effect = exits_soon
        log = self.root / "stay.log"
        result = stop_resume.main(["stay", "--session", "019b3a40-4250-7000-8000-000000000102", "--pane", "w1:p2",
            "--account", "claude3", "--pid", "456", "--generation", "generation-1",
            "--requester", requester, "--why", why, "--log", str(log)])
        return result, log.read_text(encoding="utf-8")

    def test_detached_stay_check_alerts_on_early_exit_without_restarting(self) -> None:
        with patch.object(stop_resume, "_send_move_push") as push:
            result, log = self.run_stay_child()
        self.assertEqual(result, 1)
        self.assertIn("stopped 0.6 s", log)
        self.assertLess(self.clock.elapsed, conf.read("shutdown").number("stay_seconds"))
        push.assert_called_once()
        failure = shutdown_failures.active(self.entry["session_id"])
        self.assertIsInstance(failure, shutdown_failures.ActiveRestartFailure)
        assert isinstance(failure, shutdown_failures.ActiveRestartFailure)
        text, actual_key = cast(tuple[RenderedPush, str], push.call_args.args)
        self.assertEqual(actual_key, f"resume-ended:{failure.id}")
        self.assertEqual(text.title, "alpha did not start on claude3")
        self.assertEqual(text.message, "Action: In the natedev session, run: /agents resume alpha --to claude3")
        self.start.assert_not_called()

    def test_restart_failure_reuses_the_send_key_for_the_same_session(self) -> None:
        from scripts.accounts import unit_watchdog

        keys: list[str] = []

        def send(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            keys.append(command[command.index("--key") + 1])
            return subprocess.CompletedProcess(command, 0, "SENT: fixture\n", "")

        identity = self.entry["session_id"]
        notice = unit_watchdog.RestartFailureNotice(account="claude3", generation="first",
                                                    session="alpha", reference="alpha")
        with (patch.object(stop_resume, "_send_move_push", SEND_MOVE_PUSH),
              patch.object(subprocess, "run", side_effect=send)):
            for generation in ("first", "second", "third"):
                self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": generation}))
            self.assertTrue(stop_resume.send_restart_failure("other-session", notice))
            self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "account": "claude4"}))
        self.assertEqual(len(keys), 2)
        self.assertEqual(len(set(keys)), 2)

    def test_only_a_test_session_tells_the_producer_and_sends_no_phone_push(self) -> None:
        identity = self.entry["session_id"]
        holder = duty_holder_fixture(staff.Duty.ACCOUNT_FAULTS)
        empty = accounts.ExhaustedAccount("claude3", datetime.now(timezone.utc) + timedelta(days=2))
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="first",
                                                        session="alpha", reference="alpha")
        cases: tuple[tuple[staff.Kind, accounts.ExhaustedAccount | accounts.AccountHasQuota], ...] = (
            ("test_producer", empty), ("test_unit", accounts.AccountHasQuota()), ("producer", empty))
        for kind, quota in cases:
            row = staff.StaffRow(staff.StaffId("fixture-row"), kind, "alpha", staff.STAFF_ROOT,
                                 current_session=staff.StaffId(identity))
            with (self.subTest(kind=kind),
                  patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / f"shutdown-{kind}")}),
                  patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row, holder))),
                  patch.object(accounts, "exhausted_account", return_value=quota),
                  patch.object(stop_resume, "_send_move_push", return_value=True) as push,
                  patch.object(unrouted_alert, "send_message") as message):
                for generation in ("first", "second"):
                    self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": generation}))
                if kind == "producer":
                    push.assert_called_once()
                    message.assert_not_called()
                    continue
                push.assert_not_called()
                message.assert_called_once()
                address, sender, text = cast(tuple[str, str, str], message.call_args.args)
                self.assertEqual((address, sender), (f"staff:{holder.id}", "accounts"))
                self.assertIn("alpha did not start on claude3.", text)
                self.assertEqual(empty.until in text, quota is empty)

    def test_a_refused_test_notice_stays_open_and_sends_no_phone_push(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixture-row"), "test_unit", "alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="first",
                                                        session="alpha", reference="alpha")
        snapshot = staff.StaffSnapshot((row, duty_holder_fixture(staff.Duty.ACCOUNT_FAULTS)))
        with (patch.object(staff, "snapshot", return_value=snapshot),
              patch.object(stop_resume, "_send_move_push") as push,
              patch.object(unrouted_alert, "send_message", side_effect=(RuntimeError("refused"), None)) as message,
              redirect_stderr(io.StringIO()) as errors):
            self.assertFalse(stop_resume.send_restart_failure(identity, notice))
            self.assertTrue(stop_resume.send_restart_failure(identity, notice))
        self.assertIn("accounts: could not send the test session notice: refused", errors.getvalue())
        self.assertEqual(message.call_count, 2)
        push.assert_not_called()

    def test_a_removed_test_session_keeps_its_route_by_name(self) -> None:
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="first",
                                                        session="i1716-gone", reference="i1716-gone")
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((duty_holder_fixture(staff.Duty.ACCOUNT_FAULTS),))),
              patch.object(stop_resume, "_send_move_push") as push,
              patch.object(unrouted_alert, "send_message") as message):
            self.assertTrue(stop_resume.send_restart_failure("removed-session", notice))
        message.assert_called_once()
        push.assert_not_called()

    def test_failed_restart_can_send_again_after_a_confirmed_stay(self) -> None:
        from scripts.accounts import unit_watchdog

        outcomes: list[str] = []

        def sender(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            result = send.send(send.parse(["--here", *command[2:]]))
            outcomes.append(result.outcome)
            return subprocess.CompletedProcess(command, send.EXIT[result.outcome],
                                               f"{result.outcome.upper()}: {result.detail}\n", "")

        identity = self.entry["session_id"]
        notice = unit_watchdog.RestartFailureNotice(account="claude3", generation="first",
                                                    session="alpha", reference="alpha")
        self.process.return_value = sessions.LiveSessionProcess(456)
        with (patch.object(stop_resume, "_send_move_push", SEND_MOVE_PUSH),
              patch.object(subprocess, "run", side_effect=sender),
              patch.object(send, "run", return_value=(0, "pushover: sent\n", "")) as channel,
              patch.object(send, "now", return_value=datetime(2026, 11, 1, tzinfo=timezone.utc))):
            for generation in ("first", "second", "third"):
                self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": generation}))
            self.assertEqual(outcomes, ["sent"])
            self.assertEqual(_REAL_CHECK_STAY(identity, "w1:p2", "claude3", 456, "fourth"), "")
            self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": "fifth"}))
        self.assertEqual(outcomes, ["sent", "sent"])
        self.assertEqual(channel.call_count, 2)

    def test_restart_key_write_failure_does_not_fail_a_confirmed_stay(self) -> None:
        self.process.return_value = sessions.LiveSessionProcess(456)
        identity = self.entry["session_id"]
        _ = shutdown_failures.prepare(identity, shutdown_failures.RestartFailureNotice(
            account="claude3", generation="first", session="alpha", reference="alpha"))
        with (patch.object(shutdown_failures, "close", side_effect=OSError("fixture write failed")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(_REAL_CHECK_STAY(identity, "w1:p2", "claude3", 456, "first"), "")
        lines = errors.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("fixture write failed", lines[0])

    def test_move_detects_an_exit_after_the_failure_stay_deadline(self) -> None:
        identity = self.entry["session_id"]
        account_label = "claude4"
        generation = "generation-1"
        up = stop_resume.ClaudeUp(identity, "w1:p2", account_label, pid=456)
        live = sessions.LiveSessionProcess(456, generation)
        required = conf.read(self.root / "configuration" / "shutdown.conf").number("stay_seconds")
        began = datetime.now(timezone.utc) - timedelta(seconds=required / 2)
        exit_at = required * 0.75

        def process(_pid: int, _started: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if self.clock.elapsed < exit_at:
                return live
            return sessions.SessionNotLive()

        self.process.side_effect = process
        _ = shutdown_failures.prepare(identity, shutdown_failures.RestartFailureNotice(
            account=account_label, generation="previous", session="alpha", reference="alpha"))
        with (patch.object(accounts, "session_started_at", return_value=began),
              patch.object(stop_resume, "resume", return_value=up),
              patch.object(stop_resume, "_resume_liveness", return_value=live),
              patch.object(stop_resume, "_confirm_move_start", _REAL_CONFIRM_MOVE_START)):
            result = stop_resume._resume_move(  # pyright: ignore[reportPrivateUsage]
                identity, account_label, "", "account move", self.clock.elapsed, self.client, math.inf)
        self.assertIsInstance(result, stop_resume.ResumeFailed)
        self.assertGreaterEqual(self.clock.elapsed, exit_at)
        self.assertIsInstance(shutdown_failures.active(identity), shutdown_failures.ActiveRestartFailure)

    def test_an_exit_in_the_stay_window_sends_no_second_notice(self) -> None:
        identity = self.entry["session_id"]
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="previous",
                                                        session="alpha", reference="alpha")
        required = conf.read(self.root / "configuration" / "shutdown.conf").number("stay_seconds")
        began = datetime.now(timezone.utc) - timedelta(seconds=required / 2)
        with (patch.object(accounts, "session_started_at", return_value=began),
              patch.object(stop_resume, "_send_move_push", return_value=True) as push):
            self.assertTrue(stop_resume.send_restart_failure(identity, notice))
            self.assertIsInstance(stop_resume.resume("alpha", why="maintenance"), stop_resume.ClaudeUp)
            args = cast(list[str], self.detach.call_args.args[0])
            exit_at = self.clock.elapsed + required * 0.75

            def process(pid: int, started: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                return sessions.LiveSessionProcess(pid, started) if self.clock.elapsed < exit_at else sessions.SessionNotLive()

            self.process.side_effect = process
            self.assertEqual(stop_resume.main([*args, "--log", str(self.root / "stay.log")]), 1)
        push.assert_called_once()
        _, key = cast(tuple[RenderedPush, str], push.call_args.args)
        active = shutdown_failures.active(identity)
        assert isinstance(active, shutdown_failures.ActiveRestartFailure)
        self.assertEqual(key, f"resume-ended:{active.id}")

    def test_one_outage_sends_one_message_until_a_start_stays_with_quota(self) -> None:
        identity = self.entry["session_id"]
        required = conf.read(self.root / "configuration" / "shutdown.conf").number("stay_seconds")
        empty = accounts.ExhaustedAccount("claude3", datetime.now(timezone.utc) + timedelta(days=2))
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="first",
                                                        session="alpha", reference="alpha")

        def start(account_label: str, lifetime: float) -> str:
            exit_at = self.clock.elapsed + lifetime

            def process(pid: int, started: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                return sessions.LiveSessionProcess(pid, started) if self.clock.elapsed < exit_at else sessions.SessionNotLive()

            self.process.side_effect = process
            return _REAL_CHECK_STAY(identity, "w1:p2", account_label, 456, f"generation-{exit_at}")

        with (patch.object(stop_resume, "_send_move_push", return_value=True) as push,
              patch.object(accounts, "exhausted_account", return_value=empty) as quota):
            self.assertTrue(stop_resume.send_restart_failure(identity, notice))
            for lifetime in (required / 3, required * 1.2, required * 0.8, required * 2.5):
                early = lifetime < required
                self.assertEqual(bool(start("claude3", lifetime)), early)
                self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": str(lifetime)}))
            self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "account": "claude4"}))
            push.assert_called_once()
            failure = shutdown_failures.active(identity)
            assert isinstance(failure, shutdown_failures.ActiveRestartFailure)
            self.assertEqual(failure.latest_end, empty.reset.timestamp())

            quota.return_value = accounts.AccountHasQuota()
            self.assertEqual(start("claude3", required * 2), "")
            self.assertEqual(shutdown_failures.active(identity), shutdown_failures.NoActiveRestartFailure())
            self.assertTrue(stop_resume.send_restart_failure(identity, notice))
            self.assertEqual(push.call_count, 2)

            # The reset of the account ends an outage with no quota.
            failure = shutdown_failures.active(identity)
            assert isinstance(failure, shutdown_failures.ActiveRestartFailure)
            shutdown_failures.end_at(identity, failure.id, datetime.now(timezone.utc) - timedelta(seconds=1))
            self.assertEqual(shutdown_failures.active(identity), shutdown_failures.NoActiveRestartFailure())

    def test_upgrade_starts_without_failures_from_legacy_sender_receipts(self) -> None:
        identity = self.entry["session_id"]
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="failure",
                                                        session="alpha", reference="alpha")
        legacy_key = "resume-ended:" + sha256(f"{identity}\0claude3".encode()).hexdigest()
        now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        for case, hours in (("new failure after a stay", 25), ("uninterrupted failure", 1)):
            with (self.subTest(case=case),
                  patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / f"shutdown-{hours}")}),
                  patch.object(send, "now", return_value=now),
                  patch.object(stop_resume, "_send_move_push", return_value=True) as push):
                send.write_key_states({legacy_key: {"last": {"user": (now - timedelta(hours=hours)).isoformat()}}})
                self.assertTrue(stop_resume.send_restart_failure(identity, notice))
                self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": "retry"}))
                push.assert_called_once()
                _, key = cast(tuple[RenderedPush, str], push.call_args.args)
                self.assertNotEqual(key, legacy_key)
                self.assertIn(legacy_key, send.read_key_states(require_readable=True))

    def test_restart_stay_uses_the_process_deadline_before_the_next_watchdog_pass(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory())) / "configuration"
        stop_resume_configuration().copy_to(configuration)
        identity = self.entry["session_id"]
        notice = shutdown_failures.RestartFailureNotice(account="claude3", generation="first",
                                                        session="alpha", reference="alpha")
        with patch.dict(os.environ, {"CONF_DIR": str(configuration)}):
            required = conf.read("shutdown").number("stay_seconds")
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude3", pid=456)
        with patch.object(stop_resume, "_send_move_push", return_value=True) as push:
            self.assertTrue(stop_resume.send_restart_failure(identity, notice))
            for generation, exit_at in (("young", required / 2), ("stayed", required * 1.1)):
                def process(pid: int, started: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                    self.assertEqual((pid, started), (456, generation))
                    return sessions.LiveSessionProcess(pid, started) if self.clock.elapsed < exit_at else sessions.SessionNotLive()

                self.clock.elapsed = required * 0.4
                self.process.side_effect = process
                began = datetime.now(timezone.utc) - timedelta(seconds=self.clock.elapsed)
                self.detach.reset_mock()
                with (patch.object(accounts, "session_started_at", return_value=began),
                      patch.object(stop_resume, "running_on_account",
                                   return_value=stop_resume.LiveMoveSource(up, 456, generation))):
                    stop_resume.observe_restart_stay(identity, up.pane_id, "claude")
                self.detach.assert_called_once()
                args = cast(list[str], self.detach.call_args.args[0])
                self.clock.elapsed = required * 0.7
                self.assertEqual(stop_resume.main([*args, "--log", str(self.root / "confirm-stay.log")]), 0)
                self.assertAlmostEqual(self.clock.elapsed, required, delta=0.05)
                self.clock.elapsed = required * 2
                self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": generation}))
                self.assertEqual(push.call_count, 1 if generation == "young" else 2)
                if generation == "stayed":
                    self.clock.elapsed = required
                    self.assertEqual(stop_resume.main([*args, "--log", str(self.root / "confirm-stay.log")]), 0)
                    self.assertTrue(stop_resume.send_restart_failure(identity, {**notice, "generation": "later-retry"}))
                    self.assertEqual(push.call_count, 2)
            first = cast(tuple[RenderedPush, str], push.call_args_list[0].args)
            second = cast(tuple[RenderedPush, str], push.call_args_list[1].args)
            self.assertNotEqual(first[1], second[1])

    def test_early_exit_tells_showrunner_and_pushes_on_unsuccessful_unit_recovery(self) -> None:
        from scripts.production import showrunners, staff_sources
        from scripts.accounts import unit_watchdog
        identity = staff.StaffId(self.entry["session_id"])
        owner = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity, unit_type=staff.UnitDetails("direct"))
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))))
        cases = [
            (False, "watchdog: alpha: restarted on claude3", None, True),
            (False, "watchdog: alpha was down since 06:05 AST; restarted on claude4", None, True),
            (False, "watchdog: alpha-other: restarted on claude3", None, False),
            (False, "watchdog: demo/alpha: restart failed", None, False),
            (False, "watchdog: alpha was down since 06:05 AST; restarted on claude4; "
             + "retry from claude3's pane launch", None, True),
            (False, "", None, True),
            (False, "", None, False),
            (False, "", herdr_types.HerdrFailure("unreadable state"), False),
            (False, "", herdr_types.HerdrFailure("incomplete discovery"), True),
            (True, "", None, False),
            (True, "watchdog: demo/alpha: restart failed", None, False),
        ]
        for probe, outcome, error, managed in cases:
            def run_watchdog(_now: datetime, *, dry_run: bool, exited: unit_watchdog.ExitRecovery) -> list[str]:
                self.assertFalse(dry_run)
                self.assertEqual(exited.identity, identity)
                self.assertEqual(exited.notice is None, probe)
                exited.managed = managed
                if error is not None:
                    raise error
                return [outcome] if outcome else []

            with self.subTest(probe=probe, outcome=outcome, error=error, managed=managed):
                self.entry["environment"]["CLAUDE_PROBE_SESSION"] = "1" if probe else "0"
                pane_record.write("agents", self.entry)
                with (patch.object(staff_sources, "unit_parent", return_value=staff_sources.UnitProduction("demo", str(self.root / "production.md"))),
                      patch.object(showrunners, "tell", return_value="told demo") as tell,
                      patch.object(stop_resume, "_send_move_push", return_value=False) as push,
                      patch.object(unit_watchdog, "run", side_effect=run_watchdog) as recovery):
                    result, log = self.run_stay_child(requester="other")
                self.assertEqual(result, 1)
                recovery.assert_called_once()
                next_step = outcome or ("watchdog reported no recovery action" if error is None else
                                        f"watchdog could not recover it: {error}")
                line = f"alpha stopped 0.6 s after its move or resume to claude3; {next_step}"
                tell.assert_called_once()
                self.assertEqual(tell.call_args.args[0], "demo")
                self.assertEqual(tell.call_args.args[2], line)
                self.assertIn(line, log)
                self.assertEqual(push.call_count, int(not probe and not managed))
                if not probe and not managed:
                    self.assertEqual(cast(RenderedPush, push.call_args.args[0]).title, "alpha did not start on claude3")
                self.clock.elapsed = 0.0

    def test_early_exit_uses_the_session_id_for_units_with_the_same_name(self) -> None:
        from scripts.accounts import unit_watchdog

        identity = staff.StaffId(self.entry["session_id"])
        owner = staff.StaffRow(identity, "unit", "alpha", staff.StaffRoot(), current_session=identity, unit_type=staff.UnitDetails("direct"))
        other = staff.native_id(fixture_runtime_id("other-alpha"))
        other_owner = replace(owner, id=other, current_session=other,
                              parent=staff.ReportsTo(staff.native_id(fixture_runtime_id("other-parent"))))
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner, other_owner))),
              patch.object(staff_sources, "unit_parent", return_value=staff_sources.UnitProduction("demo", str(self.root / "production.md"))),
              patch.object(showrunners, "tell"),
              patch.object(stop_resume, "_send_move_push") as push,
              patch.object(unit_watchdog, "run", return_value=["watchdog: alpha: restarted on claude3"])):
            result, _log = self.run_stay_child()
        self.assertEqual(result, 1)
        push.assert_called_once()
        text = cast(RenderedPush, push.call_args.args[0])
        self.assertEqual(text.title, "alpha did not start on claude3")
        self.assertEqual(text.message, f"Action: In the natedev session, run: /agents resume {identity} --to claude3")

    def test_named_probe_reports_rounded_time_account_retry_and_shutdown_sender(self) -> None:
        from scripts.production import showrunners
        self.entry["environment"]["CLAUDE_PROBE_SESSION"] = "1"
        pane_record.write("agents", self.entry)
        with (patch.object(showrunners, "tell", _REAL_TELL),
              patch.object(showrunners, "current_address", return_value="session:requester"),
              patch.object(showrunners, "send_to_address", return_value=showrunners.NoticeDelivery(("told requester",))) as send,
              patch.object(stop_resume, "_send_move_push") as push):
            result, log = self.run_stay_child(requester="requester")
        self.assertEqual(result, 1)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], "session:requester")
        self.assertEqual(send.call_args.kwargs, {"recipient": "requester", "sender": "shutdown"})
        line = cast(str, send.call_args.args[2])
        self.assertEqual(line, "alpha stopped 0.6 s after its move or resume to claude3; resume it: "
                         + "agents resume alpha --to claude3 --why 'usage limit'")
        self.assertIn(line, log)
        push.assert_not_called()

    def test_unnamed_session_uses_its_id_in_alert_and_retry(self) -> None:
        from scripts.production import showrunners
        self.entry["name"] = ""
        self.client.rows[0]["label"] = None
        pane_record.write("agents", self.entry)
        with (patch.object(showrunners, "tell", return_value="told requester") as tell,
              patch.object(stop_resume, "_send_move_push") as push):
            result, log = self.run_stay_child(requester="requester")
        self.assertEqual(result, 1)
        line = cast(str, tell.call_args.args[2])
        self.assertEqual(line, "019b3a40-4250-7000-8000-000000000102 stopped 0.6 s after its move or resume to claude3; resume it: "
                         + "agents resume 019b3a40-4250-7000-8000-000000000102 --to claude3 --why 'usage limit'")
        self.assertIn(line, log)
        push.assert_called_once()
        text = cast(RenderedPush, push.call_args.args[0])
        self.assertEqual(text.title, "A session did not start on claude3")
        self.assertEqual(text.message, "Action: In the natedev session, run: "
                         + "/agents resume 019b3a40-4250-7000-8000-000000000102 --to claude3")

    def test_restart_failure_push_command_parses_a_dash_name_and_account_with_space(self) -> None:
        push = render("accounts.restart_failed", session="--help", identity=self.entry["session_id"], account="claude 4")
        arguments = shlex.split(push.message.partition("/agents ")[2])
        with patch.object(shutdown, "_lifecycle", return_value=0) as lifecycle:
            self.assertEqual(shutdown.main(arguments), 0)
        lifecycle.assert_called_once()
        options = cast(shutdown.CommandLine, lifecycle.call_args.args[0])
        self.assertEqual((options.session, options.to), ("--help", "claude 4"))

    def test_no_requester_or_unit_never_tells_showrunners_and_only_pushes_non_probes(self) -> None:
        from scripts.production import showrunners
        for probe in (False, True):
            with self.subTest(probe=probe):
                self.entry["environment"]["CLAUDE_PROBE_SESSION"] = "1" if probe else "0"
                pane_record.write("agents", self.entry)
                with (patch.object(showrunners, "tell") as tell,
                      patch.object(showrunners, "tell_others") as broadcast,
                      patch.object(stop_resume, "_send_move_push") as push):
                    result, log = self.run_stay_child()
                self.assertEqual(result, 1)
                self.assertIn("alpha stopped 0.6 s", log)
                tell.assert_not_called()
                broadcast.assert_not_called()
                self.assertEqual(push.call_count, 0 if probe else 1)
                self.clock.elapsed = 0.0

    def test_non_unit_early_exit_tells_only_the_requesting_showrunner(self) -> None:
        from scripts.production import showrunners
        requester = fixture_member("showrunner", name="requester",
            runtime_id="019b3a40-4250-7000-8000-000000000201")
        with (patch.object(staff, "runtime_id", return_value=requester.current_session),
              patch.object(stop_resume, "_detach", wraps=self.real_detach) as detach,
              patch.object(subprocess, "run"), patch.object(subprocess, "Popen"),
              patch.object(showrunners, "tell") as tell,
              patch.object(showrunners, "tell_others") as broadcast,
              patch.object(stop_resume, "_send_move_push") as push):
            _ = stop_resume.resume("alpha", why="maintenance")
            invocation = cast(list[str], (detach.call_args.args[0]))
            # Read the actual detached command, after _detach appends the requester.
            platform_call = cast(Mock, subprocess.Popen if sys.platform == "darwin" else subprocess.run)
            command = cast(list[str], platform_call.call_args.args[0])
            arguments = command[command.index("stay"):]
            self.assertEqual(invocation[0], "stay")
            self.assertIn("--requester", arguments)
            self.assertEqual(arguments[arguments.index("--requester") + 1], "requester")
            log = self.root / "stay.log"
            self.process.return_value = sessions.SessionNotLive()
            arguments[arguments.index("--log") + 1] = str(log)
            result = stop_resume.main(arguments)
            self.assertEqual(result, 1)
            tell.assert_called_once()
            self.assertEqual(tell.call_args.args[0], "requester")
            broadcast.assert_not_called()
            push.assert_called_once()

    def test_detached_move_keeps_the_requester_for_its_stay_observation(self) -> None:
        log = self.root / "requested-batch.log"
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sid-requester", "CODEX_THREAD_ID": "sid-requester"}):
            result = stop_resume.main(["batch", "--requester", "requester", "--target", "claude4",
                                       "--why", "limit", "--log", str(log), "alpha"])
            self.assertEqual(staff.caller_identity(), "")
        self.assertEqual(result, 0)
        self.confirm.assert_called_once_with(stop_resume.ClaudeUp(self.entry["session_id"], "w1:p2", "claude4"),
                                             "requester", "limit")
        self.detach.assert_called_once()
        self.assertEqual(self.detach.call_args.args[0][-2:], ["--requester", "requester"])

    def test_saved_entry_finds_an_unlabelled_pane_with_empty_or_stale_herdr_id(self) -> None:
        self.client.rows[0]["label"] = None
        original = self.entry.copy()
        identity = original["session_id"]
        owner = staff.StaffRow(staff.StaffId(fixture_runtime_id("fixed-shell-owner")), "unit", "alpha", staff.StaffRoot(),
                              current_session=staff.StaffId(identity), home=staff.SessionHome(self.root / ".claude3"),
                              worktree=staff.PresentWorktree(remote.local_machine(), self.root), unit_type=staff.UnitDetails("direct"))
        for stale_copy in (False, True):
            for agent in (None, {"kind": "id", "value": "stale-session"}):
                with self.subTest(agent=agent, stale_copy=stale_copy):
                    self.launched.clear()
                    self.client.rows[0]["agent_session"] = agent
                    entry = original.copy()
                    if stale_copy:
                        entry = pane_launch.retained_launch(entry, staff.StaffSnapshot((owner,)))
                    atomic_file.write_text_atomic(pane_record.record_path("agents"), json.dumps({entry["pane_id"]: entry}))
                    with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((owner,)) if stale_copy else staff.StaffSnapshot(())):
                        self.assertEqual(stop_resume.resume("019b3a40-4250-7000-8000-000000000102", why="maintenance"),
                                         stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude3"))

    def test_saved_entry_never_selects_a_different_live_conversation(self) -> None:
        self.client.rows[0]["agent_session"] = {"kind": "id", "value": "another-live-session"}
        self.live.return_value = sessions.LiveSessionProcess(789)
        self.client.process_info = {"shell_pid": 998042, "foreground_process_group_id": 789,
            "foreground_processes": [{"pid": 789, "argv": ["claude"]}]}
        foreground_test_support.write_argv(self.root / "proc", 789, ["claude"])
        _ = self.enterContext(patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
            pane_reader.EnvironmentThread("another-live-session"), "generation-1", {})))
        _ = self.enterContext(patch.object(self.client, "result", side_effect=self.client_result))
        self.assertEqual(stop_resume.resume("019b3a40-4250-7000-8000-000000000102", why="maintenance"), stop_resume.ResumeFailed("019b3a40-4250-7000-8000-000000000102", "unknown name"))
        self.assertEqual(stop_resume.stop("019b3a40-4250-7000-8000-000000000102"), stop_resume.SessionNotFound("019b3a40-4250-7000-8000-000000000102"))
        self.start.assert_not_called()
        self.kill.assert_not_called()

    def test_saved_entries_for_closed_panes_do_not_create_ambiguous_matches(self) -> None:
        missing = self.entry.copy()
        missing["pane_id"] = "w1:p-missing"
        pane_record.write("agents", missing)
        self.assertEqual(stop_resume.resume("019b3a40-4250-7000-8000-000000000102", why="maintenance"),
                         stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude3"))


    def test_move_stops_then_runs_the_target_account_in_the_same_pane(self) -> None:
        identity = "019b3a40-4250-7000-8000-000000000102"
        self.entry["environment"]["STAFF_ID"] = identity
        pane_record.write("agents", self.entry)
        tab = dict(self.client.rows[0])
        self.live.side_effect = [sessions.LiveSessionProcess(123), sessions.LiveSessionProcess(123),
                                 sessions.SessionNotLive(), sessions.SessionNotLive()]
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        result = stop_resume.move("alpha", "claude4", why="weekly limit")
        self.assertEqual(result, stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4"))
        self.assertEqual(self.kill.call_args_list, [call(123, signal.SIGTERM)])
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertEqual(command[command.index("exec") + 1], "claude4")
        self.assertEqual(len(self.client.prompts), 1)
        pane, opening = self.client.prompts[0]
        self.assertEqual(pane, "w1:p2")
        self.assertIn("moved from claude3 to claude4", opening.text)
        self.assertIn("weekly limit", opening.text)
        self.assertNotIn("the herdr server restarted", opening.text)
        self.assertNotIn(f"STAFF_ID={identity}", command)
        self.assertIn(identity, command)
        environment = dict(value.split("=", 1) for value in command[command.index("env") + 1:command.index("exec")] if "=" in value)
        self.assertEqual(environment["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"], "1")
        refresh = pane_record.launch("w1:p2", "019b3a40-4250-7000-8000-000000000102", str(self.root),
                                     environment, ["claude", "--resume", "019b3a40-4250-7000-8000-000000000102"])
        pane_record.write("agents", refresh)
        self.assertEqual(cast(pane_launch.NativePaneLaunch, pane_record.read("agents")["w1:p2"])["session_id"], identity)
        self.assertNotIn("STAFF_ID", pane_record.read("agents")["w1:p2"]["environment"])
        self.assertEqual(self.client.rows[0], tab)
        self.assertEqual(self.client.closed, [])
        self.assertEqual(self.client.started, [])

    def test_move_of_a_stopped_session_resumes_but_unreadable_liveness_refuses(self) -> None:
        self.assertEqual(stop_resume.move("alpha", "claude4", why="limit"), stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4"))
        self.start.reset_mock()
        self.launched.clear()
        self.live.return_value = sessions.SessionLivenessUnknown("identity unreadable")
        identity = "019b3a40-4250-7000-8000-000000000102"
        self.assertEqual(stop_resume.move("alpha", "claude4", why="limit"), stop_resume.StopFailed(identity, "identity unreadable"))
        self.start.assert_not_called()
        self.kill.assert_not_called()

    def _code_mode_move_director(self, name: str = "alpha") -> staff.StaffRow:
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        document = self.root / "production.md"
        _ = document.write_text("# Fixture production\n", encoding="utf-8")
        row = fixture_member("showrunner", name=name, runtime_id=self.entry["session_id"],
                             doc=staff.LiveDoc(remote.local_machine(), document))
        _ = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
        return staff.set_code_mode(row.id)

    def test_move_keeps_the_live_takeover_on_its_account_and_does_not_start_the_source(self) -> None:
        cases = (
            ("active director", False, True, False),
            ("paused director in the source pane", True, True, False),
            ("worker restore fails", False, True, True),
            ("paused director with a stopped replacement", True, False, False),
        )
        for index, (case, same_pane, replacement_live, restore_fails) in enumerate(cases):
            with (self.subTest(case=case),
                  patch.dict(os.environ, {"STAFF_FILE": str(self.root / f"staff-{index}.json"),
                                          "HERDR_PANE_ID": "w1:p2" if same_pane else ""})):
                self._check_move_with_pending_takeover(same_pane=same_pane, replacement_live=replacement_live,
                                                       restore_fails=restore_fails)
        with self.subTest(case="paused unit with a stopped unbound replacement"), ExitStack() as scope:
            case = set_up_fixture(scope.callback, StopResumeTests())
            case.check_paused_move_starts_takeover()
        for state in ("source current", "source advanced", "successor current", "successor advanced",
                      "legacy opening with a recorded owner"):
            with self.subTest(state=state), ExitStack() as scope:
                case = set_up_fixture(scope.callback, StopResumeTests())
                case.check_recorded_takeover(state)

    def check_recorded_takeover(self, state: str) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        row = self._code_mode_move_director(f"{prefix}-director")
        began = datetime.now(timezone.utc)
        host = remote.local_machine()
        legacy_opening = state == "legacy opening with a recorded owner"
        source = row if legacy_opening else staff.publish_owner(
            row, row.current_session, "claude", host, started_at=began)
        replacement = staff.native_id(fixture_runtime_id(f"{prefix}-takeover"))
        home = self.root / ".claude3"
        opening = stop_resume.code_mode_opening(source, staff.initial_snapshot(), self.root, home,
                                                code_mode.CodeModeSwitch(home / "source.jsonl"))
        transcript = herdr.SessionTranscript(home, replacement)
        if state in ("source current", "source advanced") or legacy_opening:
            with (patch.object(staff, "update_current_session", side_effect=InterruptedError("before staff binding")),
                  self.assertRaises(InterruptedError)):
                _ = opening.before_prompt(transcript)
        else:
            _ = opening.before_prompt(transcript)
        current = staff.by_id(row.id)
        assert current is not None
        if state in ("source advanced", "successor advanced"):
            snapshot = staff.snapshot()
            assert isinstance(current.ownership, staff.RecordedOwnership)
            current = replace(current, ownership=replace(current.ownership, generation=current.ownership.generation + 1))
            atomic_file.write_text_atomic(self.root / "staff.json", replace(
                snapshot, rows=tuple(current if member.id == current.id else member for member in snapshot.rows)).encode())
        elif legacy_opening:
            current = staff.publish_owner(current, current.current_session, "claude", host, started_at=began)
        pending = stop_resume.pending_director_opening(current)
        assert isinstance(pending, code_mode.PendingDirectorOpening)
        pane = self.entry["pane_id"]
        live = herdr.LiveConversation("claude", (456,))
        with (patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", pane)),
              patch.object(self.client, "composer", return_value=herdr.ComposerInput(""))):
            if state in ("source current", "successor current"):
                self.assertEqual(stop_resume.confirm_director_opening(current, pending, live, self.client), pane)
                self.assertEqual([(target, prompt.text) for target, prompt in self.client.prompts], [(pane, opening.text)])
            else:
                reason = "owner observation was not supplied" if legacy_opening else "owner changed"
                with self.assertRaisesRegex(staff.StaffRefused, reason):
                    _ = stop_resume.confirm_director_opening(current, pending, live, self.client)
                self.assertEqual(self.client.prompts, [])
        if state == "source current":
            ownership = source.ownership
            assert isinstance(ownership, staff.RecordedOwnership)
            current = replace(source, current_session=replacement, home=staff.SessionHome(home),
                              ownership=replace(ownership, generation=ownership.generation + 1))
        self.assertEqual(staff.by_id(row.id), current)

    def test_confirm_admitted_director_opening_recovers_only_recorded_test_ownership(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        pane = self.entry["pane_id"]
        home = self.root / ".claude3"
        host = remote.local_machine()
        for name, recorded in (("legacy-director", False), (f"{prefix}-director", True)):
            with (self.subTest(name=name),
                  patch.dict(os.environ, {"STAFF_FILE": str(self.root / f"{name}.json")})):
                self.client.prompts.clear()
                source = self._code_mode_move_director(name)
                if recorded:
                    source = staff.publish_owner(source, source.current_session, "claude", host,
                                                 started_at=datetime.now(timezone.utc))
                successor = staff.native_id(fixture_runtime_id(f"{name}-takeover"))
                opening = stop_resume.code_mode_opening(source, staff.initial_snapshot(), self.root, home,
                                                        code_mode.CodeModeSwitch(home / "source.jsonl"))
                _ = opening.before_prompt(herdr.SessionTranscript(home, successor))
                admitted = staff.by_id(source.id)
                assert admitted is not None
                self.assertEqual(admitted.current_session, successor)
                pending = stop_resume.pending_director_opening(admitted)
                assert isinstance(pending, code_mode.PendingDirectorOpening)
                with (patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", pane)),
                      patch.object(self.client, "composer", return_value=herdr.ComposerInput("")),
                      patch.object(staff, "update_current_session", wraps=staff.update_current_session) as update):
                    live = herdr.LiveConversation("claude", (456,))
                    self.assertEqual(stop_resume.confirm_director_opening(admitted, pending, live, self.client), pane)
                if recorded:
                    update.assert_called_once_with(source.current_session, successor,
                        home=staff.SessionHome(home), expected_owner=source,
                        owner_start=staff.NativeOwnerStart("claude", host, pending.since), recover_committed=True)
                else:
                    update.assert_not_called()
                    self.assertEqual(admitted.ownership, staff.LegacyOwnership())
                self.assertEqual(staff.by_id(source.id), admitted)
                self.assertEqual([(target, prompt.text) for target, prompt in self.client.prompts], [(pane, opening.text)])

    def check_paused_move_starts_takeover(self) -> None:
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        home = self.root / ".claude3"
        row = staff.set_code_mode(self.paused_move_unit(home).id)
        source = home / "projects/fixture" / f"{row.current_session}.jsonl"
        _ = source.write_text('{"type":"repl-mode","replMode":false}\n', encoding="utf-8")
        abandoned = staff.native_id(fixture_runtime_id("stopped-paused-move-takeover"))
        replacement = staff.native_id(fixture_runtime_id("started-paused-move-takeover"))
        pane = self.entry["pane_id"]
        opening = stop_resume.code_mode_opening(row, staff.initial_snapshot(), self.root, home,
                                                code_mode.CodeModeSwitch(source))
        with (patch.object(staff, "update_current_session", side_effect=InterruptedError("before staff binding")),
              self.assertRaises(InterruptedError)):
            _ = opening.before_prompt(herdr.SessionTranscript(home, abandoned))

        def launch(session: str, destination: herdr.ExistingPane | herdr.NewTab,
                   prepared: herdr.PreparedAgentEnvironment, kind: str, arguments: list[str],
                   notice: herdr.OpeningPrompt, timeout: int, **options: object) -> herdr.AgentLaunched:
            self.assertEqual((session, kind, options["agent"]), ("agents", "claude", row.current_session))
            self.assertNotIn("--resume", arguments)
            self.assertGreater(timeout, 0)
            self.assertIsInstance(destination, (herdr.ExistingPane, herdr.NewTab))
            selected_home = Path(prepared.env["CLAUDE_CONFIG_DIR"])
            transcript = herdr.SessionTranscript(selected_home, replacement)
            _ = notice.before_prompt(transcript)
            self.advance(1.0)
            self.launched.add(replacement)
            return herdr.AgentLaunched(pane, self.client.submit_opening_prompt(
                pane, notice, datetime.now(timezone.utc), timeout))

        with (patch.dict(os.environ, {"HERDR_PANE_ID": ""}),
              patch.object(moves, "time", Mock(wraps=time, monotonic=lambda: self.clock.elapsed)),
              patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch) as started,
              patch.object(self.client, "remember_row_tab"),
              patch.object(restart, "_restore_workers", return_value=()) as restore,
              patch.object(restart_support, "send_message") as continuation):
            result = stop_resume.move(row.id, "claude4", why="account move")
        self.assertEqual(result, stop_resume.ClaudeUp(replacement, pane, "claude4"), repr(result))
        started.assert_called_once()
        member, = saved_move_progress().members
        self.assertEqual(member.step_times[moves.MoveStep.RESUME_SETUP], 0.0)
        [(opened, confirmed)] = self.client.prompts
        self.assertEqual(opened, pane)
        self.assertEqual(confirmed.text, opening.text)
        self.assertTrue(confirmed.text.endswith("Messages held for the pause stay held."))
        self.assertEqual(staff.by_id(row.id), replace(row, current_session=replacement,
                                                      home=staff.SessionHome(self.root / ".claude4")))
        restore.assert_not_called()
        continuation.assert_not_called()

    def _check_move_with_pending_takeover(self, *, same_pane: bool, replacement_live: bool, restore_fails: bool) -> None:
        moves.store_file().unlink(missing_ok=True)
        self.client.prompts.clear()
        self.launched.clear()
        self.start.reset_mock()
        row = self._code_mode_move_director()
        if same_pane:
            pause = staff.Paused("2026-11-29T21:59:00-05:00", "operator", "maintenance")
            row = staff.set_hold(row.id, pause)
            self.assertIsInstance(row.paused, staff.Paused)
        else:
            self.assertIsInstance(row.paused, staff.Active)

        replacement = staff.native_id(fixture_runtime_id("move-code-mode-takeover"))
        home = self.root / ".claude3"
        pane = "w1:p9"
        opening = stop_resume.code_mode_opening(row, staff.initial_snapshot(), self.root, home,
                                                code_mode.CodeModeSwitch(home / "source.jsonl"))
        with (patch.object(staff, "update_current_session", side_effect=InterruptedError("before staff binding")),
              self.assertRaises(InterruptedError)):
            _ = opening.before_prompt(herdr.SessionTranscript(home, replacement))

        def live(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if replacement_live and identity == replacement:
                return sessions.LiveSessionProcess(456)
            return sessions.SessionNotLive()

        self.live.side_effect = live

        def conversation(identity: str, _kind: str = "") -> herdr.LiveConversation | herdr.StoppedConversation:
            if isinstance(process := live(identity), sessions.LiveSessionProcess):
                return herdr.LiveConversation("claude", (process.pid,))
            return herdr.StoppedConversation()

        restore = (patch.object(restart, "_restore_workers",
                                side_effect=restart.WorkerRestoreIncomplete("worker did not restore"))
                   if restore_fails else nullcontext())
        with (patch.object(herdr, "read_conversation", side_effect=conversation),
              patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", pane)),
              patch.object(self.client, "composer", return_value=herdr.ComposerInput("")),
              patch.object(self.client, "remember_row_tab"),
              patch.object(herdr, "launch_prepared_agent") as launch,
              restore, redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.move(row.name, "claude4", why="maintenance")

        self.start.assert_not_called()
        launch.assert_not_called()
        self.kill.assert_not_called()
        current = staff.by_id(row.id)
        assert current is not None
        if not replacement_live:
            assert isinstance(result, stop_resume.ResumePending), result
            self.assertIn("Resume the director from another pane", result.reason)
            self.assertEqual(current.current_session, row.current_session)
            self.assertEqual(self.client.prompts, [])
            return
        assert isinstance(result, stop_resume.StopFailed), result
        self.assertIn("runs on claude3", result.reason)
        self.assertIn("claude4", result.reason)
        self.assertEqual((current.current_session, current.home), (replacement, staff.SessionHome(home)), repr(result))
        self.assertEqual(stop_resume.pending_director_opening(current), code_mode.DirectorOpeningDelivery.COMPLETE)
        self.assertEqual([target for target, _opening in self.client.prompts], [pane])
        request, outcome = moves.read_moves()
        self.assertEqual(request["kind"], "requested")
        assert outcome["kind"] == "failed"
        self.assertEqual(outcome["reason"], result.reason)
        self.assertEqual(moves.pending_move_requests(), ())
        member, = moves.read_move_progress()[0].members
        assert isinstance(member.state, moves.MemberRetainedOnAccount), member.state
        self.assertEqual((member.state.account, member.state.target, member.state.stopped), ("claude3", "claude4", False))
        if restore_fails:
            self.assertIn("worker restore failed: worker did not restore", errors.getvalue())

    def test_move_resumes_the_director_in_its_saved_pane_when_no_takeover_is_pending(self) -> None:
        row = self._code_mode_move_director()
        result = stop_resume.move(row.name, "claude4", why="maintenance")

        self.assertEqual(result, stop_resume.ClaudeUp(row.current_session, "w1:p2", "claude4"), repr(result))
        self.start.assert_called_once()
        command = self._typed(cast(tuple[str, ...], self.start.call_args.args))
        self.assertEqual(command[command.index("exec") + 1], "claude4")
        self.assertEqual(command[command.index("--resume") + 1], row.current_session)
        self.assertEqual([entry["kind"] for entry in moves.read_moves()], ["requested", "confirmed"])

        for backend, source, target, route in (
                ("claude", "claude3", "claude4", "move"),
                ("claude", "claude3", "claude4", "same pane"),
                ("claude", "claude3", "claude4", "new move with retry reason"),
                ("claude", "claude3", "claude4", "new group move with retry reason"),
                ("claude", "claude3", "claude4", "retry"),
                ("claude", "claude3", "claude4", "retry after exit"),
                ("claude", "claude3", "claude4", "retry after timeout"),
                ("claude", "claude3", "claude4", "retry after target refusal"),
                ("claude", "claude3", "claude4", "retry delivered prompt"),
                ("claude", "claude3", "claude4", "retry from its own session after timeout"),
                ("claude", "claude3", "claude4", "retry a following group from its own session after timeout"),
                ("claude", "claude3", "claude4", "retry an admitted group from its own session after timeout"),
                ("claude", "claude3", "claude4", "retry from its own session after timeout and exit"),
                ("claude", "claude3", "claude4", "retry a following group from its own session after timeout and exit"),
                ("claude", "claude3", "claude4", "retry an admitted group from its own session after timeout and exit"),
                ("claude", "default", "claude4", "move from a custom home"),
                ("claude", "claude2", "claude4", "resume after the parent proves the source"),
                ("claude", "custom-home", "claude4", "resume after the parent proves the source"),
                ("claude", "custom-home", "claude4", "move from a live custom source"),
                ("claude", "custom-home", "claude4", "move after Accounts observes the source"),
                ("claude", "claude3", "claude4", "move from an unknown home with a saved source"),
                ("claude", "", "claude4", "move from an unknown home without a saved source"),
                ("claude", "claude2", "claude4", "new move after the source changes"),
                ("claude", "claude2", "claude4", "new move from a stopped source with the retry reason"),
                ("claude", "claude2", "claude4", "new move from a live source with the retry reason"),
                ("claude", "claude3", "claude4", "new move from a stopped target home"),
                ("claude", "claude4", "claude4", "new move from a stopped target home without a saved source"),
                ("claude", "claude3", "claude3", "move"),
                ("codex", "codex2", "codex1", "move"),
                ("codex", "codex2", "codex1", "retry refused prompt"),
                ("codex", "codex2", "codex1", "retry refused prompt on busy row"),
                ("codex", "codex2", "codex1", "retry after Accounts timeout"),
                ("codex", "codex2", "codex1", "retry delivered prompt"),
                ("codex", "codex2", "codex1", "transcript")):
            with self.subTest(backend=backend, target=target, route=route), ExitStack() as scope:
                case = set_up_fixture(scope.callback, StopResumeTests())
                case.check_paused_move_prompt(backend, source, target, route)

    def paused_move_unit(self, home: Path | staff.HomeUnknown) -> staff.StaffRow:
        parent = fixture_member("showrunner", name="demo")
        row = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=self.entry["session_id"],
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        if isinstance(home, Path):
            _ = staff.set_home(row.id, staff.SessionHome(home))
        return staff.pause(row.id, "review the change")

    def check_paused_move_prompt(self, backend: str, source: str, target: str, route: str) -> None:
        from scripts.lib.script_envelope import script_prompt
        from scripts.production import worker

        destination = self.root / f".{target}"
        stopped_at_target = route.startswith("new move from a stopped target home")
        target_home_without_saved_source = stopped_at_target and route.endswith("without a saved source")
        custom_home = route == "move from a custom home"
        handed_off_source = route == "resume after the parent proves the source"
        accounts_observed = route == "move after Accounts observes the source"
        unknown_home = route.startswith("move from an unknown home")
        home = destination if stopped_at_target else self.root / (source if custom_home else f".{source}")
        refused_prompt_routes = ("retry refused prompt", "retry refused prompt on busy row", "retry after Accounts timeout")
        admitted_group_retry = route.startswith("retry an admitted group from its own session after timeout")
        following_group_retry = route.startswith("retry a following group from its own session after timeout")
        own_session_retry = admitted_group_retry or following_group_retry or route.startswith("retry from its own session after timeout")
        replay_after_exit = own_session_retry and route.endswith("and exit")
        delivered_prompt = own_session_retry or route == "retry delivered prompt"
        new_move_from_live_source = route == "new move from a live source with the retry reason"
        live_custom_source = route == "move from a live custom source"
        new_move_with_retry_reason = new_move_from_live_source or (
            route == "new move from a stopped source with the retry reason")
        live_source = live_custom_source or new_move_from_live_source or route == "retry after target refusal"
        move_reason = "retry account move" if new_move_with_retry_reason else "account move"
        if backend == "codex" and (route in refused_prompt_routes or delivered_prompt):
            runner = self._code_mode_move_director()
            _ = staff.set_home(runner.id, staff.SessionHome(home))
            row = staff.pause(runner.id, "review the change")
        else:
            row = self.paused_move_unit(staff.HomeUnknown() if handed_off_source or accounts_observed or unknown_home else home)
        child = fixture_worker("impl", row.id)
        hold = review_hold.director_pause(row, directory=review_hold.message_state_directory())
        assert isinstance(hold, review_hold.DirectorPauseHold)
        hold.keep_review((review_hold.ReviewMessage("reviewer", 0.0, "Review is ready."),), 0.0)
        held = hold.path.read_bytes()
        pane = "w2:p1" if route == "transcript" else self.entry["pane_id"]
        if backend == "codex":
            write_codex_account(home, self.root / "notes", source)
            fixture_session(row.current_session, staff.CodexBackend(home))
            _ = write_registry(self.root / "configuration/models.conf",
                {"roles": {"showrunner" if row.kind == "showrunner" else "unit": "codex:gpt-test:high"}}, update=True)
            self.entry.update(kind="codex", environment={"CODEX_HOME": str(home)})
            pane_record.write("agents", self.entry)
            if route == "transcript":
                pane_record.save("agents", {})
                _ = (home / "sessions" / f"{row.current_session}.jsonl").rename(
                    home / "sessions" / f"rollout-fixture-{row.current_session}.jsonl")

        def open_tab(space: str, title: str, cwd: str, environment: dict[str, str]) -> str:
            self.assertEqual((space, title, cwd), ("demo", row.name, str(self.root)))
            self.assertEqual(environment["CODEX_HOME"], str(destination))
            self.client.rows.append({"pane_id": pane, "workspace_id": "w2", "tab_id": "w2:t1",
                                     "terminal_id": "recovery-terminal", "label": title})
            return pane

        codex_live = False

        def launch_codex(session: str, start: herdr.ExistingPane, prepared: herdr.PreparedAgentEnvironment,
                         kind: str, arguments: list[str], opening: herdr.NoOpeningPrompt, timeout: int, *,
                         agent: str, client: herdr.Herdr, configured: member_launch.ConfiguredLaunch) -> herdr.AgentLaunched:
            nonlocal codex_live
            self.assertEqual((session, start.pane, kind, agent, client), ("agents", pane, "codex", row.name, self.client))
            self.assertEqual(arguments[arguments.index("resume") + 1], row.current_session)
            self.assertIsInstance(opening, herdr.NoOpeningPrompt)
            self.assertGreater(timeout, 0)
            self.assertEqual(configured.account.label, target)
            self.assertEqual(prepared.env["CODEX_HOME"], str(destination))
            codex_live = True
            return herdr.AgentLaunched(pane, NO_PROMPT_SUBMISSION)

        def observe_conversation(identity: str, kind: str) -> herdr.StoppedConversation | herdr.LiveConversation:
            if codex_live and identity == row.current_session and kind == "codex":
                return herdr.LiveConversation("codex", (456,))
            if live_source and identity == row.current_session and kind == "claude" and not self.kill.called:
                return herdr.LiveConversation("claude", (123,))
            return herdr.StoppedConversation()

        def config_dir(pid: int) -> account.ConfiguredClaudeFolder:
            if (new_move_from_live_source or live_custom_source or handed_off_source) and pid == 123:
                return account.ConfiguredClaudeFolder(home)
            return self.process_account(pid)

        def stop_source(_pid: int, _signal: int) -> None:
            if new_move_from_live_source or live_custom_source:
                saved = moves.read_latest_request(row.current_session)
                assert isinstance(saved, moves.LatestMoveRequest), saved
                self.assertEqual(saved.source_account, source)
            self.live.return_value = sessions.SessionNotLive()
            self.process.return_value = sessions.SessionNotLive()

        def exit_during_stay(result: stop_resume.ClaudeUp, _requester: str, _why: str) -> stop_resume.ResumeFailed:
            self.assertEqual(staff.by_id(row.id), replace(row, home=staff.SessionHome(destination)))
            self.launched.remove(row.current_session)
            return stop_resume.ResumeFailed(result.session_id, "the fixture director exited during the stay check")

        def retry_busy_row(*, times_out: bool, arguments: Sequence[str] = ("retry",)) -> int:
            identity = row.current_session
            with ExitStack() as holder:
                _ = holder.enter_context(staff.slot_operation(moves.native_row_key(identity), row.name, join=False))

                def wait_for_row(deadline: float) -> bool:
                    if times_out:
                        self.clock.elapsed = deadline
                        return False
                    holder.close()
                    return True

                with (patch.object(stop_resume, "_await_row_operation", side_effect=wait_for_row) as wait,
                      patch.object(stop_resume, "_hung_row_holder", return_value=None)):
                    if route == "retry after Accounts timeout":
                        batch, = moves.read_move_progress()
                        with patch.object(accounts, "recorded_move_route", return_value=None):
                            self.assertIsInstance(stop_resume.start_console_retry(batch.batch_id, str(row.id)),
                                                  stop_resume.ConsoleRetryStarted)
                        self.detach.assert_called_once()
                        command = cast(list[str], self.detach.call_args.args[0])
                        with patch.dict(os.environ, {"ACCOUNTS_MOVE_INITIATOR": moves.MoveInitiator.CONSOLE.value}):
                            result = stop_resume.main(command)
                    elif own_session_retry and arguments == ("retry",):
                        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}):
                            self.assertEqual(stop_resume.main(["retry"]), 0)
                        self.detach.assert_called_once()
                        command = cast(list[str], self.detach.call_args.args[0])
                        if admitted_group_retry:
                            self.assertEqual(command[command.index("--target") + 1], target)
                            self.assertIn("--explicit-group-scope", command)
                        if following_group_retry:
                            self.assertEqual(command[command.index("--group") + 1], "showrunners")
                        result = stop_resume.main(command)
                    else:
                        result = stop_resume.main(list(arguments))
                wait.assert_called_once()
                return result

        with (patch.dict(os.environ, {"HERDR_PANE_ID": pane if route == "same pane" else "", "HERDR_SESSION": "agents",
                                     "CLAUDE_CODE_SESSION_ID": ""}),
              patch.object(herdr, "read_conversation", side_effect=observe_conversation),
              patch.object(account, "process_config_dir", side_effect=config_dir),
              patch.object(account, "process_codex_home", return_value=account.ProcessCodexHome(destination)),
              patch.object(unit_lookup, "checked_unit", return_value=unit_lookup.ProvedAbsentUnit()),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch_codex) as launch,
              patch.object(self.client, "open_tab", side_effect=open_tab) as open_pane,
              patch.object(self.client, "prompt") as live_prompt,
              patch.object(accounts, "current_move_account", return_value="claude5") as group_account,
              patch.object(worker, "resume_workers") as workers,
              patch.object(restart_support, "send_message") as continuation):
            if route == "retry":
                self.start.side_effect = herdr_types.HerdrFailure("fixture start failure")
                self.assertIsInstance(stop_resume.move(row.id, target, why="account move"), stop_resume.ResumePending)
                self.start.reset_mock(side_effect=True)
                saved = moves.read_latest_request(row.current_session)
                assert isinstance(saved, moves.LatestMoveRequest), saved
                record = moves.read_tracked_move(saved.request_id)
                failed, = record.progress.members
                failed = replace(failed, source_account=source)
                other = replace(failed, member=moves.MoveMember(str(uuid4()), "other"))
                original = replace(record.progress, members=(failed, other))
                moves.write_move_progress(replace(record, progress=original))
                with redirect_stdout(io.StringIO()) as report:
                    self.assertEqual(stop_resume.main(["retry"]), 0)
                final = moves.read_tracked_move(saved.request_id).progress
                self.assertEqual(final.members[1:], (other,))
                self.assertEqual(final.started, original.started)
                self.assertEqual(final.members[0].source_account, failed.source_account)
                self.assertIsInstance(final.members[0].state, moves.MemberMoved)
                self.assertIn("The retry resumes the original move request.", report.getvalue())
            elif route == "same pane":
                from scripts.agents.restart import SAME_PANE_CONTINUATION_REFUSAL

                self.assertEqual(stop_resume.move(row.id, target, why="account move"),
                    stop_resume.ResumePending(row.current_session, target, SAME_PANE_CONTINUATION_REFUSAL))
                self.start.assert_not_called()
                self.detach.assert_not_called()
                self.assertEqual(self.client.prompts, [])
                self.assertEqual(staff.by_id(row.id), row)
                return
            elif route == "new move with retry reason":
                command = ("batch", "--target", target, "--user-command", "--why", "retry account move", "--", str(row.id))
                self.assertEqual(retry_busy_row(times_out=True, arguments=command), 1)
                self.assertIsInstance(moves.read_latest_request(row.current_session), moves.NoLatestMoveRequest)
                self.start.assert_not_called()
                self.kill.assert_not_called()
                return
            elif route == "new group move with retry reason":
                original = moves.LatestMoveRequest("a" * 32, target, source_account=source)
                moves.write_latest_request(row.current_session, original, name=row.name)
                command = ("batch", "--target", target, "--user-command", "--why", "retry account move",
                           "--explicit-group-scope", "--", str(row.id))
                self.assertEqual(retry_busy_row(times_out=True, arguments=command), 1)
                saved = moves.read_latest_request(row.current_session)
                assert isinstance(saved, moves.LatestMoveRequest), saved
                self.assertEqual(saved, original)
                self.assertEqual(saved.source_account, source)
                self.assertIsNone(saved.owner)
                self.start.assert_not_called()
                self.kill.assert_not_called()
                return
            elif route in ("retry after exit", "retry after timeout"):
                self.confirm.side_effect = exit_during_stay
                self.assertIsInstance(stop_resume.move(row.id, target, why="account move"), stop_resume.ResumePending)
                self.confirm.side_effect = confirmed_fixture_move
                self.start.reset_mock()
                self.client.prompts.clear()
                if route == "retry after timeout":
                    self.assertEqual(retry_busy_row(times_out=True), 1)
                    self.start.assert_not_called()
                    self.assertIsInstance(moves.read_latest_request(row.current_session), moves.LatestMoveRequest)
                self.assertEqual(stop_resume.main(["retry"]), 0)
            elif route == "retry after target refusal":
                self.live.return_value = sessions.LiveSessionProcess(123)
                self.kill.side_effect = stop_source
                reason = "the fixture target is unavailable"
                with patch.object(accounts, "check_move_target", return_value=accounts.MoveRefused(reason)):
                    self.assertEqual(stop_resume.move(row.id, target, why="account move"),
                                     stop_resume.StopFailed(row.current_session, reason))
                self.kill.assert_not_called()
                self.start.assert_not_called()
                saved = moves.read_latest_request(row.current_session)
                assert isinstance(saved, moves.LatestMoveRequest), saved
                self.assertEqual(saved.source_account, "")
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(stop_resume.main(["retry"]), 0, errors.getvalue())
                self.kill.assert_called_once_with(123, signal.SIGTERM)
            elif route in refused_prompt_routes:
                live_prompt.side_effect = [herdr_types.HerdrFailure("fixture prompt refusal"), None]
                self.assertEqual(stop_resume.move(row.id, target, why="account move"),
                    stop_resume.ResumePending(row.current_session, target, "fixture prompt refusal"))
                self.assertIsInstance(moves.read_latest_request(row.current_session), moves.LatestMoveRequest)
                with redirect_stdout(io.StringIO()) as pending:
                    self.assertEqual(stop_resume.main(["result"]), 0)
                self.assertEqual(pending.getvalue(), f"{row.name}: {target}\n")
                if route == "retry after Accounts timeout":
                    self.assertEqual(retry_busy_row(times_out=True), 1)
                    saved = moves.read_latest_request(row.current_session)
                    assert isinstance(saved, moves.LatestMoveRequest), saved
                    self.assertEqual((saved.target, saved.source_account), (target, source))
                    command = shlex.join(["batch", "--target", target, "--user-command", "--why", "retry account move",
                                          "--", row.current_session])
                    self.assertIn(f"Run again: {moves.MOVE_COMMAND} {command}", (self.root / "shutdown/move.log").read_text())
                    live_prompt.assert_called_once()
                    self.assertEqual(stop_resume.main(["retry"]), 0)
                elif route == "retry refused prompt on busy row":
                    self.assertEqual(retry_busy_row(times_out=False), 0)
                else:
                    self.assertEqual(stop_resume.main(["retry"]), 0)
                self.assertIsInstance(moves.read_latest_request(row.current_session), moves.NoLatestMoveRequest)
            elif delivered_prompt:
                self.confirm.side_effect = None
                self.confirm.return_value = stop_resume.ResumeFailed(row.current_session, "fixture confirmation failure")
                self.assertEqual(stop_resume.move(row.id, target, why="account move"),
                    stop_resume.ResumePending(row.current_session, target, "fixture confirmation failure"))
                if backend == "codex":
                    self.assertEqual(live_prompt.call_count, 1)
                else:
                    self.assertEqual(len(self.client.prompts), 1)
                    live_prompt.assert_not_called()
                if own_session_retry:
                    original = moves.read_latest_request(row.current_session)
                    assert isinstance(original, moves.LatestMoveRequest), original
                    saved_target = target
                    if admitted_group_retry or following_group_retry:
                        saved_target = "group:showrunners"
                        # A following group has no receipt from the earlier hand move.
                        if following_group_retry:
                            original = replace(original, request_id=uuid4().hex)
                        original = replace(original, target=saved_target)
                        moves.write_latest_request(row.current_session, original, name=row.name)
                    if admitted_group_retry:
                        self.assertTrue(moves.save_group_member_admission(original.request_id, row.id, row.current_session, target))
                    self.assertEqual(retry_busy_row(times_out=True), 1)
                    saved = moves.read_latest_request(row.current_session)
                    assert isinstance(saved, moves.LatestMoveRequest), saved
                    self.assertEqual(saved, original)
                    self.assertEqual((saved.target, saved.source_account, saved.explicit_group_scope),
                                     (saved_target, source, False))
                    self.assertIsNone(saved.owner)
                    live_prompt.assert_not_called()
                    log_line, = (self.root / "shutdown/move.log").read_text().splitlines()
                    logged = cast(dict[str, object], json.loads(log_line))
                    command = logged["command"]
                    assert isinstance(command, str), command
                    prefix = f"{moves.MOVE_COMMAND} "
                    self.assertTrue(command.startswith(prefix), command)
                    self.add_beta()
                    beta = pane_launch.reference_id(pane_record.read_strict("agents")["w1:p4"])
                    beta_name = "beta" if following_group_retry and not replay_after_exit else row.name
                    moves.write_latest_request(beta, replace(original, target=target), name=beta_name)
                    beta_path = moves.latest_request_path(beta)
                    beta_request = beta_path.read_bytes()
                    arguments = shlex.split(command.removeprefix(prefix))
                    with redirect_stdout(io.StringIO()) as second_timeout:
                        self.assertEqual(retry_busy_row(times_out=True, arguments=arguments), 1)
                    self.assertEqual(beta_path.read_bytes(), beta_request)
                    self.assertNotIn(beta, self.launched)
                    live_prompt.assert_not_called()
                    surviving = moves.read_latest_request(row.current_session)
                    assert isinstance(surviving, moves.LatestMoveRequest), surviving
                    self.assertEqual(surviving, original)
                    self.assertEqual(surviving.source_account, source)
                    self.assertIsNone(surviving.owner)
                    self.assertEqual(command, f"{moves.RETRY_COMMAND} {original.request_id} {row.current_session}")
                    self.assertIn(f"Run again: {command}", log_line)
                    retry_line, = [line for line in second_timeout.getvalue().splitlines() if "Run again: " in line]
                    last_command = retry_line.partition(f"Run again: {prefix}")[2]
                    self.assertEqual(last_command, shlex.join(arguments))
                    if following_group_retry:
                        group_account.return_value = target
                    if replay_after_exit:
                        self.launched.remove(row.current_session)
                        self.confirm.side_effect = confirmed_fixture_move
                    with patch.object(moves, "pin_member", wraps=moves.pin_member) as pin:
                        self.assertEqual(stop_resume.main(shlex.split(last_command)), 0)
                    if replay_after_exit and not (following_group_retry or admitted_group_retry):
                        pin.assert_called_once_with(row.id, moves.member_group(row), target, test_member=False)
                    else:
                        pin.assert_not_called()
                    if admitted_group_retry:
                        group_account.assert_not_called()
                        self.assertEqual(moves.group_admission_target(original.request_id, row.current_session), target)
                    self.assertEqual(beta_path.read_bytes(), beta_request)
                    self.assertNotIn(beta, self.launched)
                    if replay_after_exit:
                        live_prompt.assert_not_called()
                    else:
                        live_prompt.assert_called_once()
                    self.assertIsInstance(moves.read_latest_request(row.current_session), moves.NoLatestMoveRequest)
                    legacy = moves.store_file().parent / "move-results" / f"{original.request_id}.json"
                    legacy.parent.mkdir(parents=True, exist_ok=True)
                    report = json.dumps({"target": "claude3", "pending": [
                        {"reference": row.current_session, "name": row.name},
                        {"reference": beta, "name": beta_name}]})
                    _ = legacy.write_text(report)
                    for replaced in (False, True):
                        if replaced:
                            moves.write_latest_request(row.current_session,
                                replace(original, request_id="f" * 32), name=row.name)
                        path = moves.latest_request_path(row.current_session)
                        before = path.read_bytes() if replaced else b""
                        with redirect_stdout(io.StringIO()) as replay, redirect_stderr(io.StringIO()):
                            self.assertEqual(stop_resume.main(arguments), 1)
                        self.assertNotIn("start a new move", replay.getvalue())
                        self.assertEqual(beta_path.read_bytes(), beta_request)
                        self.assertEqual(legacy.read_text(), report)
                        if replay_after_exit:
                            live_prompt.assert_not_called()
                        else:
                            live_prompt.assert_called_once()
                        if replaced:
                            self.assertEqual(path.read_bytes(), before)
                            moves.remove_latest_request(row.current_session, "f" * 32)
                        else:
                            self.assertFalse(path.exists())
                else:
                    self.assertEqual(stop_resume.main(["retry"]), 0)
                self.assertIsInstance(moves.read_latest_request(row.current_session), moves.NoLatestMoveRequest)
            elif handed_off_source:
                self.assertIsInstance(row.home, staff.HomeUnknown)
                self.live.return_value = sessions.LiveSessionProcess(123)
                with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": row.current_session}):
                    result, = stop_resume.move_sessions([row.id], target, why=move_reason, user_command=True)
                self.assertEqual(result, stop_resume.MoveHandedOff(row.current_session))
                self.detach.assert_called_once()
                command = cast(list[str], self.detach.call_args.args[0])
                self.assertEqual(command[command.index("--source-account") + 1], f"{row.current_session}={source}")
                saved = moves.read_latest_request(row.current_session)
                assert isinstance(saved, moves.LatestMoveRequest), saved
                self.assertEqual(saved.source_account, "")
                self.live.return_value = sessions.SessionNotLive()
                self.process.return_value = sessions.SessionNotLive()
                self.assertEqual(stop_resume.main(command), 0)
                self.kill.assert_not_called()
            elif accounts_observed:
                from scripts.agents.inventory import ListedSession

                live = ListedSession(row.current_session, 123, "generation-1", row.name, "unit", home, "", "", "")
                self.assertEqual(accounts.move_sessions((str(row.id),), target, why=move_reason,
                                                       live=(live,), staff_members=(row,)),
                                 (stop_resume.ClaudeUp(row.current_session, pane, target),))
                self.kill.assert_not_called()
            else:
                if unknown_home and source:
                    moves.write_latest_request(row.current_session,
                        moves.LatestMoveRequest("a" * 32, target, source_account=source), name=row.name)
                if live_custom_source:
                    self.live.return_value = sessions.LiveSessionProcess(123)
                    self.kill.side_effect = stop_source
                if (new_move_with_retry_reason or stopped_at_target and not target_home_without_saved_source
                        or route == "new move after the source changes"):
                    moves.write_latest_request(row.current_session,
                        moves.LatestMoveRequest("a" * 32, target, source_account="claude3"), name=row.name)
                    if new_move_from_live_source:
                        self.live.return_value = sessions.LiveSessionProcess(123)
                        self.kill.side_effect = stop_source
                    result, = stop_resume.move_sessions([row.id], target, why=move_reason, user_command=True)
                    if new_move_from_live_source:
                        self.kill.assert_called_once_with(123, signal.SIGTERM)
                else:
                    result = stop_resume.move(row.id, target, why="account move")
                self.assertEqual(result, stop_resume.ClaudeUp(row.current_session, pane, target), repr(result))
                if live_custom_source:
                    self.kill.assert_called_once_with(123, signal.SIGTERM)
        if (custom_home or handed_off_source or accounts_observed or live_custom_source or unknown_home
                or stopped_at_target or new_move_with_retry_reason):
            request, confirmed = moves.read_moves()
            assert request["kind"] == "requested", request
            if source:
                self.assertEqual(request["from"], str(home) if custom_home else source)
            else:
                self.assertIsInstance(request["from"], moves.HomeAccountUnresolved)
            self.assertEqual(confirmed["kind"], "confirmed")
        why = "retry account move" if route.startswith("retry") else move_reason
        moved = f" You were moved from {source} to {target}." if source and source != target else ""
        recipient = ' "codex:$CODEX_THREAD_ID"' if backend == "codex" else ""
        expected = script_prompt(
            f"You were stopped and resumed because {why}.{moved} "
            + "You are paused: review the change. Start no work until the pause ends. "
            + f"Run `~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py pending{recipient}` "
            + "to check for pending messages. Messages held for the pause stay held.")
        if backend == "codex":
            launch.assert_called_once()
            if route in refused_prompt_routes or route == "retry delivered prompt":
                self.assertEqual(live_prompt.call_args_list, [
                    call(pane, expected.replace("because retry account move.", "because account move.", 1),
                         target=row.current_session),
                    call(pane, expected, target=row.current_session)])
            else:
                live_prompt.assert_called_once_with(pane, expected, target=row.current_session)
        else:
            if replay_after_exit:
                self.assertEqual(self.start.call_count, 2)
                self.assertEqual([(opened, opening.text) for opened, opening in self.client.prompts], [
                    (pane, expected.replace("because retry account move.", "because account move.", 1)), (pane, expected)])
                live_prompt.assert_not_called()
            elif delivered_prompt:
                self.start.assert_called_once()
                self.assertEqual([(opened, opening.text) for opened, opening in self.client.prompts],
                    [(pane, expected.replace("because retry account move.", "because account move.", 1))])
                live_prompt.assert_called_once_with(pane, expected, target=row.current_session)
            else:
                self.start.assert_called_once()
                self.assertEqual([(opened, opening.text) for opened, opening in self.client.prompts], [(pane, expected)])
        self.assertEqual(staff.by_id(row.id), replace(row, home=staff.SessionHome(destination)))
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(hold.path.read_bytes(), held)
        self.assertEqual(open_pane.call_count, int(route == "transcript"))
        workers.assert_not_called()
        continuation.assert_not_called()

    def test_a_live_process_completes_its_stay_at_the_clock_deadline(self) -> None:
        shutdown_config = self.root / "configuration" / "shutdown.conf"
        _ = write_config_fixture(shutdown_config, "stay_seconds=10\n")
        stay_seconds = conf.read(shutdown_config).number("stay_seconds")
        # The clock has less precision at 128 seconds than just below it.
        began = math.nextafter(128.0 - stay_seconds, math.inf)
        self.clock.elapsed = began

        def advance(seconds: float) -> None:
            before = self.clock.elapsed
            self.advance(seconds)
            self.assertGreater(self.clock.elapsed, before, "the stay requested a sleep below clock precision")

        with patch.object(time, "sleep", new=advance):
            result = _REAL_CHECK_STAY(self.entry["session_id"], "w1:p2", "claude4", 123, "generation-1")

        self.assertEqual(result, "")
        self.assertEqual(self.clock.elapsed, began + stay_seconds)

    def test_unit_move_accounts_for_the_time_from_exit_to_submit(self) -> None:
        self._check_exit_to_submit(0.0)

    def test_unit_move_records_a_pause_after_exit_before_release(self) -> None:
        self._check_exit_to_submit(7.0)

    def _check_exit_to_submit(self, pause: float) -> None:
        identity = self.entry["session_id"]
        parent = fixture_member("showrunner", name="linus")
        _ = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=identity,
                           worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        pane_record.write("agents", self.entry)

        def live(*_args: object) -> sessions.SessionNotLive | sessions.LiveSessionProcess:
            return sessions.SessionNotLive() if self.kill.called else sessions.LiveSessionProcess(123)

        self.live.side_effect = live
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        step = moves.MoveStep
        reads = 0

        def step_clock() -> float:
            nonlocal reads
            times = moves.member_step_times.get()
            if isinstance(times, dict) and step.CONFIRMED_EXIT in times:
                # Pause before the first step. Each pair of clock reads then takes one second.
                if not reads:
                    self.advance(pause)
                reads += 1
                if reads % 2 == 0:
                    self.advance(1.0)
            return self.clock.elapsed

        def run(*arguments: str, deadline: float = math.inf) -> str:
            del deadline
            self.advance(2.0 if arguments[:2] == ("pane", "run") else 0.125)
            return self.pane_run(*arguments)

        with (patch.object(moves, "time", Mock(wraps=time, monotonic=step_clock)),
              patch.object(unit_lookup, "every_labeled_session", return_value=unit_lookup.LabeledProductions({})),
              patch.object(herdr, "check_native_target", return_value=True),
              patch.object(stop_resume, "_move_launch_client", new=stop_resume.MoveLaunchClient),
              patch.object(pane_reader, "herdr_binary", return_value="fixture"),
              patch.object(HERDR_CLIENT, "run", side_effect=run),
              patch.object(HERDR_CLIENT, "result", side_effect=self.pane_result),
              patch.object(HERDR_CLIENT, "read", return_value="fixture% "),
              patch.object(HERDR_CLIENT, "submit_opening_prompt", side_effect=self.client.submit_opening_prompt),
              patch.object(stop_resume, "wait_for_native_session", return_value=identity)):
            result, = stop_resume.move_sessions([identity], "claude4", why="fixture")
        self.assertIsInstance(result, stop_resume.ClaudeUp)
        member, = saved_move_progress().members
        times = member.step_times
        inside = (step.DIRECTOR_RELEASE, step.PROGRESS_LOCK_WAIT, step.PROGRESS_FILE_LOCK_WAIT,
                  step.PROGRESS_PUBLISH, step.PROMPT_RETIRE, step.RESUME_SETUP, step.REBOOT_LOCK_WAIT,
                  step.SHUTDOWN_CONFIG_READ, step.RESUME_CLAIM_LOCK_WAIT, step.RESUME_RESERVE,
                  step.RESUME_ROW_LOCK_WAIT, step.PANE_READ, step.REGISTRY_READ,
                  step.CONVERSATION_PLACE, step.LAUNCH_SELECTION, step.RETITLE, step.WORKER_RECOVERY,
                  step.OPENING_BUILD, step.COMMAND_BUILD, step.CODE_MODE, step.TRANSCRIPT_OFFSETS, step.PANE_PROOF)
        for key in (step.RESUME_SETUP, step.COMMAND_BUILD, step.PANE_PROOF):
            self.assertGreater(times[key], 0.0, key.value)
        self.assertAlmostEqual(times[step.COMMAND_SUBMIT], 2.0)
        self.assertAlmostEqual(times[step.EXIT_TO_SUBMIT_GAP], pause)
        self.assertAlmostEqual(sum(times[key] for key in inside) + pause, times[step.EXIT_TO_SUBMIT])

    def test_a_live_move_keeps_its_result_after_the_start_window(self) -> None:
        from scripts.message import review_hold
        from scripts.message.send_test_support import STAND_IN, approve_relay_call, expected_relay_text, relay_wire
        from scripts.production import session_staff
        from scripts.whoami import mac_fallback_token

        identity = self.entry["session_id"]
        registry = sessions.sessions_dir() / "456.json"
        socket_path = str(self.root / "456.sock")
        shutdown_config = self.root / "configuration" / "shutdown.conf"
        _ = write_config_fixture(shutdown_config, "start_seconds=20\nopening_prompt_seconds=90\n")
        settings = conf.read(shutdown_config)
        ready_at = settings.number("start_seconds") + 1
        opening_seconds = settings.number("opening_prompt_seconds")
        owner = unit_lookup.ProvedLiveUnit(unit_lookup.LiveClaude("alpha", identity, socket_path, 456),
                                         session_staff.ProvedProcessGeneration(456, "generation-1"))
        _ = (self.root / "staff.json").write_text('{"schema": 2, "rows": []}\n')

        def start(*_arguments: str) -> str:
            _ = registry.write_text(json.dumps({"pid": 456, "sessionId": identity, "procStart": "generation-1",
                                               "name": "alpha", "messagingSocketPath": socket_path, "updatedAt": 1}))
            return ""

        sent = send.Result("sent", "the relay confirmed delivery")
        failed = send.Result("failed", "the socket closed before delivery")
        queued = send.ConfirmedSocketMiss("queued", "the socket closed before delivery")
        uncertain = send.UncertainRelayDelivery("failed", "the Claude registry is unreadable")
        pane_failure = unit_lookup.UnknownUnit("cannot read panes for herdr session fixture")
        proxy_start_failure = RuntimeError("fixture proxy thread did not start")
        staff_lookup_failure = staff.StaffUnreadable("fixture staff snapshot is unreadable")
        batch_setup_failure = conf.Unusable("fixture producer batch minutes are unavailable")
        sender_lookup_failure = staff.StaffRefused("fixture sender ID is not canonical")
        write_error = "fixture recipient write error"
        caller = "019b3a40-4250-7000-8000-000000000103"
        producer = staff.StaffRow(staff.native_id(identity), "producer", "alpha", staff.StaffRoot(),
                                  current_session=staff.native_id(identity), unit_type=staff.NotUnit())
        real_relay = send.relay
        read_staff = staff.snapshot

        def reject_move_write(message: send.Message, timeout: float, *, partial_write: bool) -> send.Result:
            relay_socket, recipient_socket = socket.socketpair()
            send_chunk, send_all = socket.socket.send, socket.socket.sendall
            wrote_byte = False

            def reject_chunk(connection: socket.socket, data: Buffer, flags: int = 0) -> int:
                nonlocal wrote_byte
                if connection is not relay_socket:
                    return send_chunk(connection, data, flags)
                if partial_write and not wrote_byte:
                    wrote_byte = True
                    return send_chunk(connection, bytes(data)[:1], flags)
                raise BrokenPipeError(write_error)

            def reject_full_write(connection: socket.socket, data: Buffer, flags: int = 0) -> None:
                if connection is relay_socket:
                    _ = reject_chunk(connection, data, flags)
                    raise BrokenPipeError(write_error)
                send_all(connection, data, flags)

            def launch(command: list[str], prompt: str, _timeout: float, _env: dict[str, str],
                       _cwd: Path) -> tuple[int, str, str]:
                target = cast(str, json.loads(next(line[6:] for line in prompt.splitlines() if line.startswith("- to: "))))
                summary = cast(str, json.loads(next(line[11:] for line in prompt.splitlines() if line.startswith("- summary: "))))
                self.assertEqual(approve_relay_call(command, target, STAND_IN, summary), 0)
                wire = relay_wire(expected_relay_text(command))
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(target[4:])
                    client.sendall(wire)
                    client.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv(1), b"")
                recipient_socket.setblocking(False)
                if partial_write:
                    self.assertEqual(recipient_socket.recv(2), wire[:1])
                with self.assertRaises(BlockingIOError):
                    _ = recipient_socket.recv(1)
                return 1, "", ""

            with (relay_socket, recipient_socket,
                  patch.object(send, "claude_binary", return_value="/fixture/claude"),
                  patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                  patch.object(models_registry, "claude_model", return_value="fixture"),
                  patch.object(mac_fallback_token, "prepare_child", return_value=mac_fallback_token.TokenUnavailable.ABSENT),
                  patch.object(unit_lookup, "connect_claude_socket", return_value=relay_socket),
                  patch.object(unit_lookup, "validate_claude_connection", return_value=unit_lookup.CheckedSocketOwner()),
                  patch.object(socket.socket, "send", new=reject_chunk),
                  patch.object(socket.socket, "sendall", new=reject_full_write),
                  patch.object(send, "run", side_effect=launch)):
                relay_socket.settimeout(2)
                return real_relay(message, timeout)

        class MovePromptFault(Enum):
            DELIVERY_TIMEOUT_UNAVAILABLE = "delivery timeout unavailable"
            RELAY_STAFF_UNREADABLE = "staff unreadable during relay setup"
            BATCH_SETUP_UNAVAILABLE = "producer batch setup unavailable"
            SENDER_ID_REFUSED = "sender ID refused during queue save"
            ZERO_BYTE_WRITE = "recipient write failed before the first byte"
            PARTIAL_WRITE = "recipient write failed after the first byte"

        for case, (slow_pane, readable_confirmation, transport, route, deadline) in enumerate((
                (False, True, sent, owner, math.inf), (True, True, sent, owner, math.inf),
                (True, True, failed, owner, math.inf), (False, False, sent, owner, math.inf),
                (True, True, queued, owner, math.inf), (True, False, sent, unit_lookup.ProvedAbsentUnit(), math.inf),
                (True, True, sent, pane_failure, math.inf), (True, True, uncertain, owner, math.inf),
                (True, True, proxy_start_failure, owner, math.inf), (True, True, staff_lookup_failure, owner, math.inf),
                (True, True, sent, owner, opening_seconds / 2),
                (True, True, MovePromptFault.DELIVERY_TIMEOUT_UNAVAILABLE, owner, opening_seconds / 2),
                (True, True, MovePromptFault.RELAY_STAFF_UNREADABLE, owner, math.inf),
                (True, True, MovePromptFault.BATCH_SETUP_UNAVAILABLE, owner, math.inf),
                (True, True, MovePromptFault.SENDER_ID_REFUSED, pane_failure, math.inf),
                (True, True, MovePromptFault.ZERO_BYTE_WRITE, owner, math.inf),
                (True, True, MovePromptFault.PARTIAL_WRITE, owner, math.inf))):
            with self.subTest(slow_pane=slow_pane, readable_confirmation=readable_confirmation,
                              transport=transport.value if isinstance(transport, MovePromptFault) else type(transport).__name__,
                              route=type(route).__name__, deadline=deadline):
                unreadable_route = slow_pane and not readable_confirmation
                deadline_expires = deadline != math.inf
                registry.unlink(missing_ok=True)
                moves.store_file().unlink(missing_ok=True)
                self.client.prompts.clear()
                self.start.side_effect = start
                deliveries: list[tuple[float, send.Message]] = []
                unreadable_staff = isinstance(transport, staff.StaffUnreadable)
                relay_staff_unreadable = transport is MovePromptFault.RELAY_STAFF_UNREADABLE
                delivery_timeout_unavailable = transport is MovePromptFault.DELIVERY_TIMEOUT_UNAVAILABLE
                batch_setup_unavailable = transport is MovePromptFault.BATCH_SETUP_UNAVAILABLE
                sender_id_refused = transport is MovePromptFault.SENDER_ID_REFUSED
                opening_attempts: list[str] = []

                def snapshot() -> staff.StaffSnapshot:
                    if relay_staff_unreadable and deliveries:
                        raise staff_lookup_failure
                    if opening_attempts:
                        if deadline_expires:
                            raise TimeoutError("fixture staff lookup requires time")
                        if unreadable_staff:
                            raise staff_lookup_failure
                        if batch_setup_unavailable:
                            return staff.StaffSnapshot((producer,))
                    return read_staff()

                def submit(pane: str, opening: herdr.OpeningPrompt, launched_at: datetime,
                           timeout_ms: int) -> herdr.PromptSubmitted | herdr.PromptNotSubmitted:
                    opening_attempts.append(opening.text)
                    allowed = timeout_ms / 1000
                    if slow_pane or allowed < ready_at:
                        self.advance(allowed)
                        if deadline_expires:
                            self.assertEqual(self.clock.elapsed, deadline)
                        if unreadable_route:
                            _ = registry.write_text("{")
                        return herdr.PromptNotSubmitted("destination never became ready for input", state="not_sent")
                    self.advance(ready_at)
                    if not readable_confirmation:
                        _ = registry.write_text("{")
                    return FakeClient.submit_opening_prompt(self.client, pane, opening, launched_at, timeout_ms)

                def relay(message: send.Message, timeout: float) -> send.Result:
                    deliveries.append((self.clock.elapsed, message))
                    if transport is MovePromptFault.RELAY_STAFF_UNREADABLE:
                        with (patch.object(send, "claude_binary", return_value="/fixture/claude"),
                              patch.object(send, "run") as launch):
                            delivered = real_relay(message, timeout)
                        launch.assert_not_called()
                        return delivered
                    if transport is MovePromptFault.DELIVERY_TIMEOUT_UNAVAILABLE:
                        self.fail("an expired deadline must stop the relay")
                    if transport is MovePromptFault.ZERO_BYTE_WRITE or transport is MovePromptFault.PARTIAL_WRITE:
                        self.assertIsNone(message.key)
                        return reject_move_write(message, timeout, partial_write=transport is MovePromptFault.PARTIAL_WRITE)
                    if isinstance(transport, MovePromptFault):
                        self.fail("a setup failure must stop the relay")
                    if isinstance(transport, staff.StaffUnreadable):
                        self.fail("an unreadable staff snapshot must stop the relay")
                    if isinstance(transport, RuntimeError):
                        relay_socket, recipient_socket = socket.socketpair()
                        with (relay_socket, recipient_socket,
                              ThreadPoolExecutor(max_workers=1) as executor,
                              patch.object(send, "ThreadPoolExecutor", return_value=executor),
                              patch.object(executor, "submit", side_effect=transport),
                              patch.object(send, "claude_binary", return_value="/fixture/claude"),
                              patch.object(accounts, "account_for_unscoped_launch", return_value=accounts.LegacyHomeLaunch()),
                              patch.object(models_registry, "claude_model", return_value="fixture"),
                              patch.object(mac_fallback_token, "prepare_child", return_value=mac_fallback_token.TokenUnavailable.ABSENT),
                              patch.object(unit_lookup, "connect_claude_socket", return_value=relay_socket),
                              patch.object(send, "run") as launch):
                            recipient_socket.settimeout(2)
                            delivered = real_relay(message, timeout)
                            launch.assert_not_called()
                            self.assertEqual(recipient_socket.recv(1), b"")
                            return delivered
                    return transport

                with (patch.object(sessions, "session_liveness", session_records.session_liveness),
                      patch.object(stop_resume, "_confirm_move_start", _REAL_CONFIRM_MOVE_START),
                      patch.object(self.client, "submit_opening_prompt", submit),
                      patch.object(time, "monotonic", lambda: self.clock.elapsed),
                      operation_deadline.within(deadline),
                      patch.object(unit_lookup, "checked_conversation", return_value=route),
                      patch.object(roster, "roster", return_value=roster.Roster([], [])),
                      patch.object(failed_lookup, "report"),
                      patch.dict(os.environ, {"USER_ZONE": "UTC"}),
                      patch.object(staff, "snapshot", snapshot),
                      ExitStack() as faults,
                      (patch.object(send, "sender_stamp", return_value=send.ClaudeSender(caller))
                       if unreadable_staff or deadline_expires or relay_staff_unreadable else nullcontext()),
                      (patch.object(send, "delivery_timeout",
                                    side_effect=conf.Unusable("fixture delivery timeout is unavailable"))
                       if delivery_timeout_unavailable else nullcontext()),
                      patch.object(send, "STATE", self.root / f"relay-{case}"),
                      patch.object(send, "relay", relay), patch.object(send, "send", wraps=send.send) as send_message,
                      patch.object(send, "parse", wraps=send.parse) as parse_message,
                      redirect_stderr(io.StringIO()) as errors):
                    if sender_id_refused:
                        _ = faults.enter_context(patch.object(
                            send, "sender_stamp", side_effect=[send.ClaudeSender(caller), sender_lookup_failure]))
                    if batch_setup_unavailable:
                        _ = faults.enter_context(patch.object(
                            review_hold, "producer_batch_minutes", side_effect=batch_setup_failure))
                    wake = faults.enter_context(patch.object(review_hold, "request_kept_delivery"))
                    run_timer = faults.enter_context(patch.object(review_hold, "_run_timer", return_value=False))
                    result = stop_resume.move_sessions([identity], "claude4", why="maintenance")
                    queued_messages = send.read_queue(send.queue_for(f"session:{identity}"))
                self.assertEqual(result, [stop_resume.ClaudeUp(identity, "w1:p2", "claude4")], result)
                self.assertEqual([row["kind"] for row in moves.read_moves()], ["requested", "confirmed"])
                if (unreadable_route or isinstance(route, unit_lookup.UnknownUnit) or unreadable_staff
                        or deadline_expires or batch_setup_unavailable):
                    self.assertEqual(self.client.prompts, [])
                    self.assertEqual(deliveries, [])
                elif slow_pane:
                    self.assertEqual(self.client.prompts, [])
                    self.assertEqual(len(deliveries), 1, errors.getvalue())
                    at, delivered = deliveries[0]
                    self.assertGreaterEqual(at, opening_seconds)
                    self.assertEqual(delivered.to, f"uds:{socket_path}")
                    attempt = delivered.claude_attempt
                    assert isinstance(attempt, send.ClaudeDeliveryAttempt)
                    self.assertIsInstance(attempt.recipient, send.ConversationRecipient)
                    assert isinstance(attempt.recipient, send.ConversationRecipient)
                    self.assertEqual(attempt.recipient.address, f"session:{identity}")
                    self.assertIn("maintenance", delivered.text)
                else:
                    self.assertEqual(len(self.client.prompts), 1)
                    self.assertIn("maintenance", self.client.prompts[0][1].text)
                    self.assertEqual(deliveries, [])
                relay_errors = [line for line in errors.getvalue().splitlines() if "prompt anomaly" in line]
                if deadline_expires or transport is MovePromptFault.DELIVERY_TIMEOUT_UNAVAILABLE:
                    send_message.assert_not_called()
                    opening_text, = opening_attempts
                    self.assertIn("maintenance", opening_text)
                    self.assertEqual(len(queued_messages), 1, errors.getvalue())
                    entry, = queued_messages
                    self.assertEqual(entry["to"], f"session:{identity}")
                    self.assertEqual(entry["text"], opening_text)
                    self.assertEqual(entry.get("sender_native_id"), f"session:{caller}")
                    self.assertEqual(entry["reason"], "deadline passed")
                    self.assertEqual(relay_errors, [f"{identity}: prompt anomaly: resume message queued: deadline passed"])
                    if delivery_timeout_unavailable:
                        parse_message.assert_not_called()
                elif transport is MovePromptFault.BATCH_SETUP_UNAVAILABLE or transport is MovePromptFault.SENDER_ID_REFUSED:
                    self.assertEqual(len(queued_messages), 1, errors.getvalue())
                    entry, = queued_messages
                    opening_text, = opening_attempts
                    self.assertEqual(entry["to"], f"session:{identity}")
                    self.assertEqual(entry["text"], opening_text)
                    if batch_setup_unavailable:
                        reason = f"producer batch for {producer.name}: {batch_setup_failure}"
                        run_timer.assert_not_called()
                        self.assertFalse(review_hold.has_producer_batch(review_hold.BatchRecipientKey(str(producer.id))))
                    else:
                        reason = pane_failure.reason
                        self.assertEqual(entry.get("sender_native_id"), "unavailable")
                    self.assertEqual(entry["reason"], reason)
                    self.assertEqual(relay_errors, [f"{identity}: prompt anomaly: resume message queued: {reason}"])
                elif unreadable_route or isinstance(route, unit_lookup.UnknownUnit):
                    self.assertEqual(len(queued_messages), 1)
                    self.assertEqual(queued_messages[0]["to"], f"session:{identity}")
                    self.assertIn("maintenance", queued_messages[0]["text"])
                    reason = route.reason if isinstance(route, unit_lookup.UnknownUnit) else "the Claude registry is unreadable"
                    self.assertEqual(relay_errors, [f"{identity}: prompt anomaly: resume message queued: {reason}"])
                elif isinstance(transport, staff.StaffUnreadable):
                    entry, = queued_messages
                    reason = f"staff lookup for 'session:{identity}': {transport}"
                    self.assertEqual(entry["to"], f"session:{identity}")
                    self.assertEqual(entry.get("sender_native_id"), f"session:{caller}")
                    self.assertIn("maintenance", entry["text"])
                    self.assertEqual(entry["reason"], reason)
                    self.assertEqual(relay_errors, [f"{identity}: prompt anomaly: resume message queued: {reason}"])
                elif isinstance(transport, RuntimeError):
                    self.assertEqual(len(queued_messages), 1)
                    entry, = queued_messages
                    self.assertEqual(entry["to"], f"session:{identity}")
                    self.assertEqual(entry["text"], deliveries[0][1].text)
                    reason = f"cannot start the relay proxy thread: {transport}"
                    self.assertEqual(entry["reason"], reason)
                    self.assertEqual(relay_errors, [f"{identity}: prompt anomaly: resume message queued: {reason}"])
                elif transport is MovePromptFault.RELAY_STAFF_UNREADABLE:
                    self.assertEqual(len(queued_messages), 1, errors.getvalue())
                    entry, = queued_messages
                    self.assertEqual(entry["to"], f"session:{identity}")
                    self.assertEqual(entry["text"], deliveries[0][1].text)
                    self.assertEqual(entry.get("sender_native_id"), f"session:{caller}")
                    self.assertEqual(entry["reason"], str(staff_lookup_failure))
                    self.assertEqual(relay_errors, [
                        f"{identity}: prompt anomaly: resume message queued: {staff_lookup_failure}"])
                elif transport is MovePromptFault.ZERO_BYTE_WRITE or transport is MovePromptFault.PARTIAL_WRITE:
                    reason = f"cannot forward through the checked socket: {write_error}"
                    if transport is MovePromptFault.ZERO_BYTE_WRITE:
                        self.assertEqual(len(queued_messages), 1)
                        entry, = queued_messages
                        self.assertEqual(entry["to"], f"session:{identity}")
                        self.assertEqual(entry["text"], deliveries[0][1].text)
                        self.assertEqual(entry["reason"], reason)
                        self.assertEqual(relay_errors, [f"{identity}: prompt anomaly: resume message queued: {reason}"])
                    else:
                        entry, = queued_messages
                        if "initial_receipt" not in entry:
                            self.fail("The queued message has no initial receipt.")
                        self.assertEqual(entry["initial_receipt"]["session"], identity)
                        self.assertEqual(entry["text"], deliveries[0][1].text)
                        wake.assert_called_once_with(f"session:{identity}")
                        self.assertEqual(relay_errors, [
                            f"{identity}: prompt anomaly: resume message kept: {reason}; delivery unconfirmed"])
                elif isinstance(transport, send.UncertainRelayDelivery):
                    entry, = queued_messages
                    if "initial_receipt" not in entry:
                        self.fail("The queued message has no initial receipt.")
                    self.assertEqual(entry["initial_receipt"]["session"], identity)
                    self.assertEqual(entry["text"], deliveries[0][1].text)
                    wake.assert_called_once_with(f"session:{identity}")
                    self.assertEqual(relay_errors, [
                        f"{identity}: prompt anomaly: resume message kept: {transport.detail}"])
                elif transport.outcome == "queued":
                    self.assertEqual(len(queued_messages), 1)
                    self.assertEqual(queued_messages[0]["to"], f"session:{identity}")
                    self.assertEqual(queued_messages[0]["text"], deliveries[0][1].text)
                    self.assertEqual(relay_errors, [
                        f"{identity}: prompt anomaly: resume message queued: the socket closed before delivery"])
                else:
                    self.assertEqual(queued_messages, [])
                    self.assertEqual(relay_errors, [
                        f"{identity}: prompt anomaly: resume message relay failed: {transport.detail}"
                    ] if transport.outcome == "failed" else [])
                if deadline_expires:
                    self.assertIn("resume message queued: deadline passed", errors.getvalue())
                elif readable_confirmation:
                    self.assertNotIn("move confirmation anomaly", errors.getvalue())
                else:
                    self.assertIn(f"move confirmation anomaly: session registry unreadable: {registry}", errors.getvalue())

    def test_a_failed_pane_run_never_reports_resume_success(self) -> None:
        self.start.side_effect = herdr_types.HerdrFailure("pane run refused")
        self.assertEqual(stop_resume.resume("alpha", why="maintenance"), stop_resume.ResumeFailed("019b3a40-4250-7000-8000-000000000102", "pane run refused"))
        self.assertEqual(self.client.closed, [])

    def test_move_records_the_callers_process_account_instead_of_a_stale_source(self) -> None:
        shutdown_config = self.root / "configuration" / "shutdown.conf"
        _ = write_config_fixture(shutdown_config, "stay_seconds=10\n")
        stay_seconds = conf.read(shutdown_config).number("stay_seconds")
        for label in ("codex1", "codex2"):
            home = self.root / f".{label}"
            home.mkdir(exist_ok=True)
            login = label + "@example.invalid"
            write_codex_auth(home, login)
            atomic_file.write_text_atomic(self.root / "notes" / f"{label}.md", f"---\nlogin: {login}\n---\n")
        identity = self.entry["session_id"]
        for family, source, target, stay in (("claude", "claude3", "claude4", "complete"),
                ("codex", "codex2", "codex1", "complete"), ("codex", "codex2", "codex1", "deadline"),
                ("codex", "codex2", "codex1", "unknown")):
            with self.subTest(family=family, stay=stay):
                moves.store_file().unlink(missing_ok=True)
                self.kill.reset_mock()
                self.process.side_effect = [sessions.LiveSessionProcess(456), sessions.SessionNotLive()]
                if family == "codex":
                    set_producer_profile("codex:gpt-test:high")
                    registry = self.root / "configuration/models.conf"
                    _ = write_registry(registry, {'roles': {'producer.own-codex': 'claude:opus:high'}}, update=True)
                    _ = fixture_member("producer", name="own-codex", runtime_id=identity,
                                       backend=staff.CodexBackend(self.root / f".{source}"))
                    entry = self.entry.copy()
                    entry.update(kind="codex", config_dir=str(self.root / f".{source}"),
                                 environment={"CODEX_HOME": str(self.root / f".{source}")})
                    pane_record.write("agents", entry)
                up = stop_resume.ClaudeUp(identity, "w1:p2", target)
                def conversation(*_args: object, **_kwargs: object) -> herdr.LiveConversation | herdr.StoppedConversation:
                    if self.kill.called and not resume.called:
                        return herdr.StoppedConversation()
                    return herdr.LiveConversation("codex" if family == "codex" else "claude", (456,))

                def process_home(pid: int) -> account.ProcessCodexHome:
                    self.assertEqual(pid, 456)
                    return account.ProcessCodexHome(self.root / f".{target if resume.called else source}")

                deadline = self.clock.elapsed + 60 if stay == "deadline" else math.inf

                def observe_process(_pid: int, _started: str) -> bool:
                    if stay == "unknown":
                        raise OSError("fixture process identity is unreadable")
                    self.clock.elapsed = deadline
                    return True

                def check_stay(session: str, pane: str, account_label: str, pid: int, generation: str,
                               requester: str, why: str) -> str:
                    if stay == "complete":
                        return ""
                    if stay == "deadline":
                        self.clock.elapsed = deadline - min(0.05, stay_seconds / 2)
                    with patch.object(stop_resume, "_same_process", side_effect=observe_process):
                        return _REAL_CHECK_STAY(session, pane, account_label, pid, generation, requester, why)

                with (patch.object(time, "monotonic", lambda: self.clock.elapsed),
                      operation_deadline.within(deadline),
                      patch.object(stop_resume, "resume", return_value=up) as resume,
                      patch.object(stop_resume, "_confirm_move_start", _REAL_CONFIRM_MOVE_START),
                      patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(456)
                                   if family == "claude" else sessions.SessionNotLive()),
                      patch.object(herdr, "read_conversation", side_effect=conversation),
                      patch.object(herdr, "check_native_target", return_value=True),
                      patch.object(account, "process_codex_home", side_effect=process_home),
                      patch.object(stop_resume, "_check_stay", side_effect=check_stay),
                      patch.object(showrunners, "tell") as tell, redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(stop_resume.move_sessions([identity], target, why="auto: head", cause="auto",
                        source_accounts={identity: "claude1" if family == "claude" else target}), [up])
                entries = moves.read_moves()
                self.assertEqual([entry["kind"] for entry in entries], ["requested", "confirmed"])
                request = entries[0]
                assert request["kind"] == "requested"
                self.assertEqual((request["from"], request["to"]), (source, target))
                self.assertEqual(request["tool"], family)
                resume.assert_called_once_with(identity, why="auto: head", to=target, client=self.client)
                tell.assert_not_called()
                if stay == "deadline":
                    self.assertIn("move confirmation anomaly: deadline passed", errors.getvalue())
                elif stay == "unknown":
                    self.assertIn("move confirmation anomaly: fixture process identity is unreadable", errors.getvalue())

    def test_a_producer_move_source_uses_its_model_row_and_present_session(self) -> None:
        registry = self.root / "configuration/models.conf"
        bound, test = "fixture-move-producer", "i1716-move-5-producer"
        _ = write_registry(registry, {
            'roles': {'producer': 'claude:opus:high', f'producer.{bound}': 'codex:gpt-test:high', f'producer.{test}': 'codex:gpt-test:high'},
        }, update=True)
        unavailable = stop_resume.ProducerFamilyUnavailable()
        cases = (("fixture-default-producer", unavailable, "claude", 0), (bound, unavailable, "codex", 1),
                 (bound, "claude", "claude", 1), (test, unavailable, "codex", 1), (test, "claude", "claude", 1))
        for name, present, kind, probes in cases:
            with self.subTest(producer=name, present=present):
                identity = staff.StaffId(fixture_runtime_id(name))
                record = staff.initial_snapshot()
                row = record.by_current_session(identity) or fixture_member("producer", name=name, runtime_id=identity)
                record = staff.initial_snapshot()
                member = stop_resume.ResolvedMoveMember(pane_launch.StaffLaunchReference(row.id), name)
                with (patch.object(stop_resume, "_producer_current_kind", return_value=present) as probe,
                      patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()) as running):
                    source = stop_resume._read_move_source(  # pyright: ignore[reportPrivateUsage]
                        member, identity, record, check_presence=True)
                self.assertIsInstance(source, stop_resume.StoppedMoveSource)
                running.assert_called_once_with(identity, "", kind=kind, capture_generation=True)
                self.assertEqual(probe.call_count, probes)

    def test_an_account_move_reads_a_producer_after_its_program_change(self) -> None:
        world = LiveSwitchWorld(self, "producer", "claude", name="l2400-account-after")
        self.write_live_profiles(**{"producer": "claude:opus:high", f"producer.{world.member.name}": "codex:gpt-test:high"})
        with world.connected():
            self.assertIsInstance(world.switch("codex", "program before account"), stop_resume.ProfileSwitchConfirmed)
            session = world.row.current_session

            def running(native: str, pane: str = "", *, kind: str, **_options: object
                        ) -> stop_resume.LiveMoveSource | sessions.SessionNotLive:
                if world.running.get(native) != kind:
                    return sessions.SessionNotLive()
                return stop_resume.LiveMoveSource(stop_resume.ClaudeUp(native, pane, "codex1"), 123, "fixture")

            stopped: list[object] = []

            def stop(attempt: stop_resume.MoveStopAttempt, _deadline: float) -> stop_resume.Stopped:
                self.assertIsInstance(attempt.target.source, stop_resume.LiveMoveSource)
                attempt.record_request()
                assert isinstance(attempt.request, stop_resume.PreparedMoveRequest)
                stopped.append(attempt.request.journal["from"])
                return stop_resume.Stopped(session, 123)

            moved = stop_resume.ClaudeUp(session, "w1:p20", "codex2")
            with (patch.object(stop_resume, "running_on_account", side_effect=running),
                  patch.object(stop_resume, "_stop_move", side_effect=stop),
                  patch.object(stop_resume, "_resume_move", return_value=moved) as resumed):
                result = stop_resume.move_sessions([session], "codex2", why="move")
        self.assertEqual(result, [moved])
        self.assertEqual(stopped, ["codex1"])
        resumed.assert_called_once()

    def test_move_refuses_a_failed_source_read_even_if_the_next_read_works(self) -> None:
        identity = self.entry["session_id"]
        failure = "fixture source registry unreadable"
        self.live.side_effect = [sessions.SessionLivenessUnknown(failure), sessions.LiveSessionProcess(123)]
        with (patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=stop_resume.ClaudeUp(identity, "w1:p2", "claude4")) as resumed):
            result = stop_resume.move_sessions([identity], "claude4", why="move", source_accounts={identity: "claude1"})
        self.assertEqual(result, [stop_resume.StopFailed(identity, failure)])
        live = stop_resume.running_on_account(identity, "w1:p2")
        self.assertIsInstance(live, stop_resume.ClaudeUp)
        assert isinstance(live, stop_resume.ClaudeUp)
        self.assertEqual(live.account, "claude3")
        self.assertEqual(moves.read_moves(), [])
        stopped.assert_not_called()
        resumed.assert_not_called()

    def test_move_refuses_an_unreadable_codex_daemon_without_pane_proof(self) -> None:
        identity = self.entry["session_id"]
        home = self.root / ".codex2"
        set_producer_profile("codex:gpt-test:high")
        _ = fixture_member("producer", name="own-codex", runtime_id=identity, backend=staff.CodexBackend(home))
        self.client.rows.clear()
        daemon = codex_daemon.CodexDaemon(home, home / "daemon.sock")
        hosted = codex_daemon.DaemonRead(daemon, [codex_daemon.DaemonSession(identity, str(self.root), "idle")])
        failure = "fixture daemon read failed"
        unreadable = codex_daemon.DaemonRead(hosted.owner, codex_daemon.DaemonUnreadable(failure))
        log = self.root / "move.log"

        with (patch.object(codex_daemon, "read_daemons", return_value=[unreadable]) as read,
              patch.object(herdr, "codex_conversations", side_effect=READ_CODEX_CONVERSATIONS),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_send_move_push"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.StopFailed(identity, "stop refused")) as stopped,
              redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.main(["batch", "--target", "codex1", "--source-account", f"{identity}=codex2",
                                       "--log", str(log), "--", identity])
            self.assertEqual(result, 1)
            self.assertTrue(read.called)
            read.return_value = [hosted]
            self.assertEqual(herdr.read_conversation(identity, "codex"), herdr.LiveConversation("codex", ()))

        self.assertEqual(moves.read_moves(), [])
        stopped.assert_not_called()
        self.kill.assert_not_called()
        self.assertEqual(errors.getvalue(), "")
        line, = log.read_text().splitlines()
        self.assertIn('"result": "StopFailed"', line)
        self.assertIn(failure, line)

    def test_move_cannot_stop_a_replacement_process_under_the_old_source(self) -> None:
        identity = self.entry["session_id"]
        for replacement_pid in (456, 123):
            with self.subTest(replacement_pid=replacement_pid):
                self.live.return_value = sessions.LiveSessionProcess(123)
                self.process.side_effect = [sessions.LiveSessionProcess(replacement_pid), sessions.SessionNotLive()]
                reads: list[str] = []

                def read_account(pid: int) -> account.ConfiguredClaudeFolder:
                    label = "claude3" if not reads else "claude2"
                    reads.append(label)
                    self.assertEqual(pid, 123)
                    return account.ConfiguredClaudeFolder(self.root / f".{label}")

                def replaced(_identity: str, _kind: str) -> herdr.LiveConversation:
                    self.assertEqual(reads, ["claude3"])
                    return herdr.LiveConversation("claude", (replacement_pid,))

                with (patch.object(account, "process_config_dir", side_effect=read_account),
                      patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
                      patch.object(stop_resume, "_record_launches"),
                      patch.object(herdr, "read_conversation", side_effect=replaced),
                      patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                          pane_reader.PaneSessionReport(identity), "replacement-generation",
                          {"CLAUDE_CONFIG_DIR": str(self.root / ".claude2")})),
                      patch.object(herdr, "check_native_target", return_value=True),
                      patch.object(stop_resume, "_resume_move", return_value=stop_resume.ClaudeUp(identity, "w1:p2", "claude4")) as resume):
                    result = stop_resume.move(identity, "claude4", why="move")
                self.assertEqual(result, stop_resume.StopFailed(
                    identity, "the move source process changed before the stop; no signal sent"))
                self.kill.assert_not_called()
                resume.assert_not_called()
                self.assertEqual(moves.read_moves(), [])

    def test_move_records_and_reports_an_immediate_resume_exit(self) -> None:
        from scripts.accounts import unit_watchdog

        for family, target, unit, missing_start in (
                ("claude", "claude4", "", False),
                ("codex", "codex1", "", False),
                ("codex", "codex1", "", True),
                ("claude", "claude4", "typesafe", False)):
            with self.subTest(family=family, unit=unit, missing_start=missing_start):
                identity = fixture_runtime_id(unit) if unit else self.entry["session_id"]
                moves.store_file().unlink(missing_ok=True)
                if family == "codex":
                    home = self.root / f".{target}"
                    home.mkdir(exist_ok=True)
                    write_codex_auth(home, "producer@example.invalid")
                    atomic_file.write_text_atomic(self.root / "notes" / f"{target}.md",
                                                 "---\nlogin: producer@example.invalid\n---\n")
                    source = self.root / ".codex2"
                    source.mkdir(exist_ok=True)
                    write_codex_auth(source, "source@example.invalid")
                    atomic_file.write_text_atomic(self.root / "notes/codex2.md", "---\nlogin: source@example.invalid\n---\n")
                    _ = fixture_member("producer", name="own-codex", runtime_id=identity,
                                       backend=staff.CodexBackend(source))
                    entry = self.entry.copy()
                    entry.update(kind="codex", config_dir=str(source), environment={"CODEX_HOME": str(source)})
                    pane_record.write("agents", entry)
                if unit:
                    parent = fixture_member("showrunner", name="linus")
                    _ = fixture_member("unit", name=unit, parent=parent.id, runtime_id=identity)
                    entry = self.entry.copy()
                    entry.update(session_id=identity, name=unit)
                    pane_record.write("agents", entry)
                up = stop_resume.ClaudeUp(identity, "w1:p2", target)
                def process_home(pid: int) -> account.ProcessCodexHome:
                    self.assertEqual(pid, 456)
                    return account.ProcessCodexHome(self.root / (f".{target}" if resumed.called else ".codex2"))

                def claude_liveness(_identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                    return (sessions.LiveSessionProcess(456) if family == "claude" and resumed.called
                            else sessions.SessionNotLive())

                def codex_liveness(_identity: str, _kind: str) -> herdr.LiveConversation | herdr.StoppedConversation:
                    return herdr.LiveConversation("codex", (456,)) if resumed.called else herdr.StoppedConversation()

                def check_pid(pid: int, signal: int) -> None:
                    if missing_start and resumed.called and pid == 456 and signal == 0:
                        raise ProcessLookupError()

                with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
                      patch.object(stop_resume, "resume", return_value=up) as resumed,
                      patch.object(stop_resume, "_confirm_move_start", _REAL_CONFIRM_MOVE_START),
                      patch.object(sessions, "session_liveness", side_effect=claude_liveness),
                      patch.object(herdr, "read_conversation", side_effect=codex_liveness),
                      patch.object(account, "process_codex_home", side_effect=process_home),
                      patch.object(session_records, "process_start", return_value=None if missing_start else "generation-1"),
                      patch.object(os, "kill", side_effect=check_pid) as probe,
                      patch.object(stop_resume, "_same_process", return_value=False) as observed,
                      patch.object(unit_watchdog, "run", return_value=[]) as watchdog,
                      patch.object(staff_sources, "unit_parent", return_value=staff_sources.UnitProduction(
                          "linus", str(self.root / "production.md"))),
                      patch.object(showrunners, "tell", return_value="told director") as tell):
                    result = stop_resume.move_sessions([identity], target, why="auto: head", requester="director")
                self.assertIsInstance(result[0], stop_resume.ResumePending)
                entries = moves.read_moves()
                self.assertEqual([entry["kind"] for entry in entries], ["requested", "failed"])
                failed = entries[-1]
                assert failed["kind"] == "failed"
                if unit:
                    self.assertEqual(failed["reason"], f"linus/{unit} stopped 0.0 s after its move to {target}")
                    self.assertNotIn(identity, failed["reason"])
                    watchdog.assert_called_once()
                else:
                    self.assertIn(f"stopped 0.0 s after its move or resume to {target}", failed["reason"])
                if missing_start:
                    probe.assert_any_call(456, 0)
                    observed.assert_not_called()
                else:
                    observed.assert_called_once_with(456, "generation-1")
                tell.assert_called_once()
                self.assertEqual(tell.call_args.args[0], "linus" if unit else "director")
                self.assertIn(target, str(cast(object, tell.call_args.args[2])))

    def test_move_records_and_reports_a_resume_failure(self) -> None:
        identity = self.entry["session_id"]
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
              patch.object(stop_resume, "resume", return_value=stop_resume.ResumeFailed(identity, "launch failed")),
              patch.object(showrunners, "tell", return_value="told director") as tell):
            result = stop_resume.move_sessions([identity], "claude4", why="auto: head", requester="director")
        self.assertIsInstance(result[0], stop_resume.ResumePending)
        entries = moves.read_moves()
        self.assertEqual([entry["kind"] for entry in entries], ["requested", "failed"])
        failed = entries[-1]
        assert failed["kind"] == "failed"
        self.assertEqual(failed["reason"], "launch failed")
        tell.assert_called_once()
        self.assertIn("resume on claude4 failed: launch failed", str(cast(object, tell.call_args.args[2])))

    def test_member_error_does_not_prevent_watchdog_recovery_for_another_unit(self) -> None:
        broken = self.entry["session_id"]
        parent = fixture_member("showrunner", name="linus")
        _ = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=broken)
        down = fixture_runtime_id("typesafe")
        _ = fixture_member("unit", name="typesafe", parent=parent.id, runtime_id=down)

        def stop_member(identity: str) -> stop_resume.Stopped:
            return stop_resume.Stopped(identity, 123)

        def retire(identity: str) -> None:
            if identity == broken:
                raise RuntimeError("prompt retirement failed")

        with (patch.object(stop_resume, "_stop", new=stop_member),
              patch.object(stop_resume, "_retire_prompt", new=retire),
              patch.object(stop_resume, "_resume_move", return_value=stop_resume.ResumeFailed(down, "launch failed")),
              patch.object(stop_resume, "_early_exit") as recovery):
            results = stop_resume.move_sessions([broken, down], "claude4", why="fixture")
        self.assertEqual(results, [stop_resume.ResumePending(broken, "claude4", "prompt retirement failed"),
                                   stop_resume.ResumePending(down, "claude4", "launch failed")])
        self.assertCountEqual(recovery.call_args_list, [
            call(broken, "", "claude4", 0.0, requester="", why="fixture", failure="prompt retirement failed"),
            call(down, "", "claude4", 0.0, requester="", why="fixture", failure="launch failed"),
        ])
        progress = saved_move_progress()
        failed = next(row.state for row in progress.members if row.member.reference == broken)
        assert isinstance(failed, moves.MemberMoveFailed)
        self.assertEqual(failed.reason, "prompt retirement failed")
        self.assertTrue(failed.stopped)

    def test_recovery_error_keeps_the_confirmed_start(self) -> None:
        identity = self.entry["session_id"]
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude4")
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped(identity, 123)),
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(stop_resume, "_complete_recovered_restart", side_effect=RuntimeError("cleanup failed")),
              redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.move(identity, "claude4", why="fixture")
        self.assertEqual(result, up)
        progress = saved_move_progress()
        self.assertIsInstance(progress.members[0].state, moves.MemberMoved)
        self.assertIn(f"{identity}: could not record the move: cleanup failed", errors.getvalue())

    def test_move_stays_moved_when_recording_the_outcome_fails(self) -> None:
        identity = self.entry["session_id"]
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude4")
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.Stopped(identity, 123)),
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(stop_resume, "_record_move_outcome", side_effect=RuntimeError("journal failed")),
              redirect_stderr(io.StringIO()) as errors):
            result = stop_resume.move(identity, "claude4", why="fixture")
        self.assertEqual(result, up)
        progress = saved_move_progress()
        self.assertIsInstance(progress.members[0].state, moves.MemberMoved)
        self.assertIn(f"{identity}: could not record the move: journal failed", errors.getvalue())

    def test_each_stopped_unit_gets_the_target_or_a_reported_failed_outcome(self) -> None:
        names = ["devtools", "fix-rounds", "style", "verify", "natest", "queue"]

        def stop_unit(identity: str) -> stop_resume.Stopped:
            return stop_resume.Stopped(identity, 123)

        def resume_unit(identity: str, *, why: str, to: str, requester: str,
                        client: herdr.Herdr) -> stop_resume.ResumeFailed:
            self.assertIs(client, self.client)
            self.assertEqual((why, to, requester), ("auto: head", "claude5", "director"))
            return stop_resume.ResumeFailed(identity, "session did not start")

        with (patch.object(stop_resume, "_stop", side_effect=stop_unit),
              patch.object(stop_resume, "resume", side_effect=resume_unit) as resumed,
              patch.object(showrunners, "tell", return_value="fixture report") as tell):
            results = stop_resume.move_sessions(names, "claude5", why="auto: head", requester="director", cause="auto")
        self.assertEqual(resumed.call_count, len(names))
        self.assertEqual(tell.call_count, len(names))
        self.assertEqual(results, [stop_resume.ResumePending(name, "claude5", "session did not start") for name in names])
        entries = moves.read_moves()
        for name in names:
            trail = [entry for entry in entries if entry["subject"] == name]
            self.assertEqual([entry["kind"] for entry in trail], ["requested", "failed"])
            self.assertEqual(trail[0]["move_id"], trail[1]["move_id"])
        self.assertTrue(all("resume on claude5 failed" in str(cast(object, invocation.args[2]))
                            for invocation in tell.call_args_list))

    def test_move_logs_the_live_source_and_final_account_with_its_cause(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(identity))
        self.entry["config_dir"] = str(self.root / ".claude1")
        pane_record.write("agents", self.entry)

        def stop_after_request(_pid: int, _number: int) -> None:
            self.assertEqual([entry["kind"] for entry in moves.read_moves()], ["requested"])

        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude4")
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        self.kill.side_effect = stop_after_request
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(herdr, "check_native_target", return_value=True),
              patch.object(stop_resume, "resume", return_value=up)):
            self.assertEqual(stop_resume.move_sessions(["alpha"], "claude4", why="weekly limit", cause="auto"), [up])
        self.kill.assert_called_once_with(123, signal.SIGTERM)
        entries = moves.read_moves()
        self.assertEqual([entry["kind"] for entry in entries], ["requested", "confirmed"])
        request, confirmed = entries
        assert request["kind"] == "requested" and confirmed["kind"] == "confirmed"
        self.assertEqual(request["move_id"], confirmed["move_id"])
        self.assertEqual(len(request["move_id"]), 32)
        self.assertEqual((request["subject"], confirmed["subject"]), (f"{identity}: alpha", f"{identity}: alpha"))
        self.assertEqual((request["tool"], request["from"], request["to"], request.get("cause"), request["window"]),
                         ("claude", "claude3", "claude4", "auto", "unknown"))
        self.assertEqual(request["why"], "weekly limit")
        self.assertEqual(datetime.fromisoformat(request["at"]).utcoffset(), timezone.utc.utcoffset(None))
        self.assertEqual(confirmed.get("worker"), "alpha")
        self.assertNotIn("config_dir", confirmed)
        detail = accounts._move_status_lines(entries, timezone.utc)  # pyright: ignore[reportPrivateUsage]
        self.assertIn("(auto)", detail[0])
        self.assertIn("confirmed alpha", detail[0])

    def test_move_logs_failures_and_uses_the_last_launch_for_a_stopped_session(self) -> None:
        identity = self.entry["session_id"]
        for failed in (stop_resume.StopFailed(identity, "cannot stop"),
                       stop_resume.ResumeFailed(identity, "cannot start"), stop_resume.SessionNotFound(identity)):
            with self.subTest(result=failed):
                if moves.store_file().exists():
                    moves.store_file().unlink()
                stop = failed if isinstance(failed, (stop_resume.StopFailed, stop_resume.SessionNotFound)) else stop_resume.NotRunning(identity)
                with (patch.object(stop_resume, "_stop", return_value=stop),
                      patch.object(stop_resume, "resume", return_value=failed)):
                    _ = stop_resume.move_sessions(["alpha"], "claude4", why="move")
                request, outcome = moves.read_moves()
                assert request["kind"] == "requested" and outcome["kind"] == "failed"
                self.assertEqual(request["from"], "claude3")
                self.assertEqual(request["subject"], "alpha")
                self.assertEqual(request.get("cause"), "by hand")
                self.assertEqual(request["move_id"], outcome["move_id"])
                self.assertEqual(outcome["reason"], f"{identity}: session not found" if isinstance(failed, stop_resume.SessionNotFound) else failed.reason)

    def test_move_without_a_live_process_or_saved_account_logs_an_unresolved_home(self) -> None:
        pane_record.save("agents", {})
        with patch.object(stop_resume, "_stop", return_value=stop_resume.SessionNotFound("missing")):
            _ = stop_resume.move_sessions(["missing"], "claude4", why="move")
        request = moves.read_moves()[0]
        assert request["kind"] == "requested"
        self.assertEqual(request["from"], moves.HomeAccountUnresolved(self.root / ".claude"))

    def test_restart_stops_and_resumes_a_session_on_the_target_account(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "alpha", staff.StaffRoot(),
                             current_session=staff.StaffId(identity))
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude3")
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(herdr, "check_native_target", return_value=True),
              patch.object(stop_resume, "resume", return_value=up) as resumed):
            unchanged, = stop_resume.move_sessions(["alpha"], "claude3", why="move")
            self.assertIsInstance(unchanged, stop_resume.ClaudeUp)
            self.kill.assert_not_called()
            resumed.assert_not_called()
            self.assertEqual(stop_resume.move_sessions(["alpha"], "claude3", why="the default changed", restart=True), [up])
        self.kill.assert_called_once_with(123, signal.SIGTERM)
        resumed.assert_called_once()

    def test_move_already_on_the_target_does_not_write_the_log(self) -> None:
        identity = self.entry["session_id"]
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude4")
        with (patch.object(stop_resume, "running_on_account", return_value=stop_resume.LiveMoveSource(up, 123, "generation-1")),
              patch.object(stop_resume, "_stop") as stopped):
            self.assertEqual(stop_resume.move_sessions(["alpha"], "claude4", why="rerun"), [up])
        self.assertFalse(moves.store_file().exists())
        stopped.assert_not_called()

        home = self.root / ".codex1"
        home.mkdir(exist_ok=True)
        write_codex_auth(home, "producer@example.invalid")
        atomic_file.write_text_atomic(self.root / "notes/codex1.md", "---\nlogin: producer@example.invalid\n---\n")
        row = fixture_member("producer", name="own-codex", runtime_id=identity, backend=staff.CodexBackend(home))
        parent = fixture_member("showrunner", name="missing-tab-parent")
        cases: tuple[tuple[staff.Kind, Literal["claude", "codex"], bool, bool, bool], ...] = (
            ("producer", "codex", False, False, False), ("producer", "codex", False, True, False),
            ("producer", "codex", True, True, False), ("unit", "codex", False, True, False),
            ("showrunner", "codex", False, True, False), ("unit", "claude", False, True, False),
            ("showrunner", "claude", False, True, False), ("producer", "codex", False, True, True),
            ("producer", "claude", False, True, True), ("unit", "codex", False, True, True),
            ("unit", "claude", False, True, True), ("showrunner", "codex", False, True, True),
            ("showrunner", "claude", False, True, True))
        for member_kind, family, detached, missing_tab, unreadable in cases:
            with self.subTest(kind=member_kind, family=family, detached=detached, missing_tab=missing_tab, unreadable=unreadable):
                target = "codex1" if family == "codex" else "claude4"
                home = self.root / f".{target}"
                if member_kind == "producer":
                    row = staff.by_id(staff.StaffId(self.entry["session_id"])) or row
                    _ = write_registry(self.root / "configuration/models.conf", {
                        'roles': {'producer': 'codex:gpt-test:high' if family == 'codex' else 'claude:opus:max'},
                    }, update=True)
                    identity = row.current_session
                else:
                    row = fixture_member(member_kind, name=f"{member_kind}-{family}",
                                         parent=parent.id if member_kind == "unit" else None)
                    identity = row.current_session
                _ = staff.set_home(row.id, staff.SessionHome(self.root / ".claude3"))
                retained = self.entry.copy()
                retained.update(kind=family, session_id=identity)
                pane_record.save("agents", {retained["pane_id"]: retained})
                if missing_tab:
                    self.client.rows.clear()
                with (patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation(family, (456,))),
                      patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(456)),
                      patch.object(account, "process_config_dir", return_value=account.ProcessEnvironmentUnread("fixture account is unreadable")
                                   if unreadable else account.ConfiguredClaudeFolder(home)),
                      patch.object(account, "process_codex_home", return_value=account.ProcessEnvironmentUnread("fixture account is unreadable")
                                   if unreadable else account.ProcessCodexHome(home)),
                      patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                          pane_reader.PaneSessionReport(identity), "generation-1", {"CODEX_HOME": str(home)})),
                      patch.object(stop_resume, "_stop") as stopped,
                      patch.object(stop_resume, "resume") as started):
                    if detached:
                        self.assertEqual(stop_resume.main(["batch", "--target", target, "--log",
                            str(self.root / "detached.log"), row.name]), 0)
                    else:
                        results = stop_resume.move_sessions([row.name], target, why="rerun")
                        self.assertEqual(len(results), 1)
                        result = results[0]
                        if unreadable:
                            self.assertIsInstance(result, stop_resume.StopFailed)
                            assert isinstance(result, stop_resume.StopFailed)
                            self.assertIn("unreadable", result.reason)
                        else:
                            assert isinstance(result, stop_resume.ClaudeUp)
                            self.assertEqual((result.session_id, result.account), (identity, target))
                stopped.assert_not_called()
                started.assert_not_called()
                self.start.assert_not_called()
                current = staff.by_id(row.id)
                assert current is not None
                self.assertEqual(current.home, staff.SessionHome(self.root / ".claude3" if unreadable else home))

    def test_batch_logs_each_session_independently(self) -> None:
        parent = fixture_member("showrunner", name="move-parent")
        worker = fixture_worker("move-worker", parent.id)
        snapshot = staff.initial_snapshot
        for failed_read in (False, True):
            with self.subTest(failed_read=failed_read):
                first_entry = len(moves.read_moves())
                refused = worker.id if failed_read else "bad"
                subject = f"{worker.current_session}: {worker.name}" if failed_read else refused
                read_failed = False

                def read_staff() -> staff.StaffSnapshot:
                    nonlocal read_failed
                    if (failed_read and not read_failed
                            and len(moves.read_moves()) == first_entry + 2):
                        read_failed = True
                        raise staff.StaffUnreadable("fixture staff read failed")
                    return snapshot()

                def stop_one(identity: str) -> stop_resume.StopFailed | stop_resume.NotRunning:
                    if identity == "bad":
                        return stop_resume.StopFailed(identity, "cannot stop")
                    return stop_resume.NotRunning(identity)

                def resume_one(identity: str, *, to: str, **_options: object) -> stop_resume.ClaudeUp:
                    return stop_resume.ClaudeUp(identity, "own-pane", to)

                up = stop_resume.ClaudeUp("good", "own-pane", "claude4")
                with (patch.object(staff, "initial_snapshot", side_effect=read_staff),
                      patch.object(stop_resume, "_stop", side_effect=stop_one) as stop,
                      patch.object(stop_resume, "resume", side_effect=resume_one) as resume):
                    failed, moved = stop_resume.move_sessions([refused, "good"], "claude4", why="move", cause="auto")
                entries = moves.read_moves()[first_entry:]
                for name, kind in ((subject, "failed"), ("good", "confirmed")):
                    trail = [entry for entry in entries if entry["subject"] == name]
                    self.assertEqual([entry["kind"] for entry in trail], ["requested", kind])
                    self.assertEqual(trail[0]["move_id"], trail[1]["move_id"])
                self.assertNotEqual(entries[0]["move_id"], entries[1]["move_id"])
                self.assertEqual(moved, up)
                if failed_read:
                    self.assertTrue(read_failed)
                    stop.assert_called_once_with("good")
                    resume.assert_called_once_with("good", why="move", to="claude4", client=self.client)
                    self.assertIsInstance(failed, stop_resume.StopFailed)
                    assert isinstance(failed, stop_resume.StopFailed)
                    self.assertEqual(failed.session_id, worker.current_session)
                    self.assertIn("fixture staff read failed", failed.reason)
                    outcome, = [entry for entry in entries if entry["kind"] == "failed"]
                    self.assertEqual(outcome["reason"], failed.reason)

    def test_account_move_without_launch_evidence_accepts_a_named_worker(self) -> None:
        parent = fixture_member("showrunner", name="move-parent")
        worker = fixture_worker("move-worker", parent.id)
        _ = staff.set_worker_role(worker.id, staff.KnownWorkerRole("impl"))
        _ = staff.set_home(worker.id, staff.SessionHome(self.root / ".claude3"))
        _ = write_registry(models_registry.registry_path(), {
            "roles": {f"worker.{worker.id}": "claude:opus:high"}, "claude.agents": {"opus": "high"},
        }, base_text="[test_fixture]\n")
        up = stop_resume.ClaudeUp(worker.current_session, "worker-pane", "claude4")
        with (patch.object(pane_record, "publication_for_session", return_value=None),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(worker.current_session)),
              patch.object(stop_resume, "resume", return_value=up)):
            self.assertEqual(stop_resume.move_sessions([worker.id], "claude4", why="move"), [up])

    def test_batch_logs_a_worker_refused_by_the_role_check(self) -> None:
        parent = fixture_member("showrunner", name="move-parent")
        worker = fixture_worker("move-worker", parent.id)
        sibling = fixture_worker("move-sibling", parent.id)
        _ = staff.set_worker_role(sibling.id, staff.KnownWorkerRole("impl"))
        _ = staff.set_home(worker.id, staff.SessionHome(self.root / ".claude3"))
        source = stop_resume.LiveMoveSource(
            stop_resume.ClaudeUp(worker.current_session, "worker-pane", "claude3"), 123, "generation-1")
        sibling_source = stop_resume.LiveMoveSource(
            stop_resume.ClaudeUp(sibling.current_session, "sibling-pane", "claude3"), 124, "generation-2")
        up = stop_resume.ClaudeUp(sibling.current_session, "sibling-pane", "claude4")
        subject = f"{worker.current_session}: {worker.name}"

        write = os.write
        append = moves.append_move
        read_journal = worker_names.migrate_locked_journal
        for live, fail_read in ((True, False), (False, False), (False, True)):
            with self.subTest(live=live, fail_read=fail_read):
                moves.store_file().unlink(missing_ok=True)
                first_id = ""
                append_failed = False
                read_failed = False

                def write_request(descriptor: int, data: bytes) -> int:
                    nonlocal first_id, append_failed
                    if first_id and not append_failed and data == b"\n":
                        append_failed = True
                        raise OSError("write failed after the request JSON")
                    if (not live and not fail_read and not append_failed and b'"kind": "requested"' in data
                            and worker.current_session.encode() in data):
                        first_id = str(cast(dict[str, object], json.loads(data))["move_id"])
                        return write(descriptor, data[:-1])
                    return write(descriptor, data)

                def append_request(entry: moves.MoveWriteEntry) -> None:
                    nonlocal first_id, append_failed
                    append(entry)
                    if fail_read and not append_failed and entry["kind"] == "requested" and entry["subject"] == subject:
                        first_id = entry["move_id"]
                        append_failed = True
                        raise OSError("could not confirm the saved request")

                def read_requests(source: io.TextIOWrapper, path: Path) -> list[str]:
                    nonlocal read_failed
                    if fail_read and append_failed and not read_failed:
                        read_failed = True
                        raise OSError("read failed after the request JSON")
                    return read_journal(source, path)

                def running(identity: str, _pane: str, **_options: object) -> stop_resume.LiveMoveSource | sessions.SessionNotLive:
                    if live and identity == worker.current_session:
                        return source
                    if fail_read and identity == sibling.current_session:
                        return sibling_source
                    return sessions.SessionNotLive()

                sibling_conversation = herdr.StoppedConversation()
                if fail_read:
                    sibling_conversation = herdr.LiveConversation("claude", (sibling_source.pid,))
                    self.process.side_effect = [sessions.LiveSessionProcess(sibling_source.pid), sessions.SessionNotLive()]
                with (patch.object(os, "write", write_request),
                      patch.object(moves, "append_move", side_effect=append_request),
                      patch.object(worker_names, "migrate_locked_journal", read_requests),
                      patch.object(stop_resume, "running_on_account", running),
                      patch.object(herdr, "read_conversation", return_value=sibling_conversation),
                      patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                          pane_reader.PaneSessionReport(sibling.current_session), sibling_source.started, {})),
                      patch.object(herdr, "check_native_target", return_value=True),
                      patch.object(stop_resume, "_stop", wraps=stop_resume._stop) as stop,  # pyright: ignore[reportPrivateUsage]
                      patch.object(stop_resume, "resume", return_value=up) as resume):
                    failed, moved = stop_resume.move_sessions([worker.id, sibling.id], "claude4", why="move")

                self.assertEqual(append_failed, not live)
                self.assertEqual(read_failed, fail_read)
                self.assertIsInstance(failed, stop_resume.StopFailed)
                assert isinstance(failed, stop_resume.StopFailed)
                self.assertEqual(failed.session_id, worker.current_session)
                self.assertIn(worker_panes.StartRefusal.ROLE_UNAVAILABLE.value, failed.reason)
                self.assertEqual(moved, up)
                stop.assert_called_once_with(sibling.id)
                if fail_read:
                    self.kill.assert_called_once_with(sibling_source.pid, signal.SIGTERM)
                else:
                    self.kill.assert_not_called()
                resume.assert_called_once_with(sibling.current_session, why="move", to="claude4", client=self.client)
                trail = [entry for entry in moves.read_moves() if entry["subject"] == subject]
                self.assertEqual([entry["kind"] for entry in trail], ["requested"] if fail_read else ["requested", "failed"])
                request = trail[0]
                assert request["kind"] == "requested"
                self.assertEqual(request["from"], "claude3")
                if not live:
                    self.assertEqual(request["move_id"], first_id)
                if not fail_read:
                    outcome = trail[1]
                    assert outcome["kind"] == "failed"
                    self.assertEqual(outcome["move_id"], request["move_id"])
                    self.assertEqual(outcome["reason"], failed.reason)

    def test_detached_append_failure_rolls_back_and_keeps_the_request(self) -> None:
        identity = self.entry["session_id"]
        up = stop_resume.ClaudeUp(identity, "w1:p2", "claude4")
        state = shutdown_state_root()
        state.mkdir()
        log = state / "move.log"
        path = moves.store_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        before = (b'{"kind":"requested","at":"2026-01-01T00:00:00Z","tool":"claude",'
                  + b'"subject":"older","move_id":"older","from":"claude2","to":"claude3","why":"fixture","window":"unknown"}\n')
        _ = path.write_bytes(before)
        replay = moves.read_replay_evidence()
        self.assertIsInstance(replay, moves.MoveReplayEvidence)
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity}),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_send_move_push") as send,
              patch.object(stop_resume, "_resume_move", return_value=up) as resumed):
            self.assertEqual(stop_resume.move(identity, "claude4", why="first"), stop_resume.MoveHandedOff(identity))
            argv = cast(list[str], self.detach.call_args.args[0])
            _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            batch_id = argv[argv.index("--request-id") + 1]
            self.assertEqual(path.read_bytes(), before)
            real_write = os.write

            def partial_write(descriptor: int, data: bytes) -> int:
                if data == b"\n":
                    raise OSError("disk failed")
                count = real_write(descriptor, data.removesuffix(b"\n"))
                self.assertEqual(path.read_bytes(), before + data.removesuffix(b"\n"))
                return count

            with patch.object(os, "write", side_effect=partial_write) as write:
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
                self.assertEqual(write.call_count, 2)
            stopped.assert_not_called()
            resumed.assert_not_called()
            send.assert_called_once()
            self.assertIn("could not record the move request: disk failed", log.read_text())
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(moves.read_replay_evidence(), replay)
            self.assertEqual(moves.read_latest_request(identity), moves.LatestMoveRequest(batch_id, "claude4"))
            self.assertEqual(stop_resume.main(["retry", batch_id]), 0)
            stopped.assert_called_once_with(identity)
            resumed.assert_called_once()
        self.assertFalse(moves.latest_request_path(identity).exists())
        self.assertEqual([entry["to"] for entry in moves.read_moves() if entry["kind"] == "requested"], ["claude3", "claude4"])

    def test_failed_request_append_prevents_a_signal_to_a_proved_live_process(self) -> None:
        identity = self.entry["session_id"]
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.process.side_effect = [sessions.LiveSessionProcess(123), sessions.SessionNotLive()]
        with (patch.object(herdr, "check_native_target", return_value=True),
              patch.object(moves, "append_move", side_effect=OSError("disk failed")) as append,
              patch.object(stop_resume, "_resume_move") as resumed):
            self.assertEqual(stop_resume.move(identity, "claude4", why="move"),
                             stop_resume.StopFailed(identity, "could not record the move request: disk failed"))
        append.assert_called_once()
        self.kill.assert_not_called()
        resumed.assert_not_called()

    def test_launch_names_read_failure_refuses_the_move(self) -> None:
        identity = self.entry["session_id"]
        with (patch.object(stop_resume, "_tab_of", return_value=stop_resume.SessionNotFound(identity)),
              patch.object(LaunchNames, "read", side_effect=RuntimeError("names failed")) as read,
              patch.object(stop_resume, "_stop") as stopped,
              patch.object(stop_resume, "resume") as resumed):
            self.assertEqual(stop_resume.move_sessions([identity], "claude4", why="move"),
                             [stop_resume.StopFailed(identity, "could not record the move request: names failed")])
        read.assert_called_once()
        stopped.assert_not_called()
        resumed.assert_not_called()
        self.assertFalse(moves.store_file().exists())

    def test_outcome_write_failure_does_not_lose_the_batch_results(self) -> None:
        results = [stop_resume.ClaudeUp("bad", "bad-pane", "claude3"),
                   stop_resume.ClaudeUp("good", "good-pane", "claude4")]

        def resume_one(identity: str, *, why: str, to: str, client: herdr.Herdr) -> stop_resume.ClaudeUp:
            self.assertIs(client, self.client)
            self.assertEqual((why, to), ("move", "claude4"))
            return results[0] if identity == "bad" else results[1]

        append = moves.append_move
        def fail_one(entry: moves.MoveWriteEntry) -> None:
            if entry["kind"] == "confirmed" and entry["subject"] == "bad":
                raise OSError("TEST receipt write failed")
            append(entry)

        with (patch.object(moves, "append_move", side_effect=fail_one),
              patch.object(stop_resume, "_stop", side_effect=stop_resume.NotRunning),
              patch.object(stop_resume, "resume", side_effect=resume_one),
              redirect_stderr(io.StringIO()) as output):
            self.assertEqual(stop_resume.move_sessions(["bad", "good"], "claude4", why="move"), results)
        entries = moves.read_moves()
        self.assertEqual([entry["kind"] for entry in entries], ["requested", "requested", "confirmed"])
        self.assertEqual(entries[-1]["subject"], "good")
        self.assertIn("bad: move log anomaly:", output.getvalue())
        self.assertEqual(len(output.getvalue().splitlines()), 3)
        self.assertEqual(output.getvalue().count("session home is unknown"), 2)

    def test_batch_uses_each_members_own_pane_after_its_stop(self) -> None:
        self.add_beta()
        third = pane_record.launch("w1:p6", "sid-gamma", str(self.root),
            {"CLAUDE_CONFIG_DIR": str(self.root / ".claude3")}, ["claude", "-n", "gamma"])
        pane_record.write("agents", third)
        self.client.rows.append({"pane_id": "w1:p6", "terminal_id": "gamma-terminal", "label": "gamma", "workspace_id": "w1",
                                 "agent_session": {"kind": "id", "value": "sid-gamma"}})
        both_stopping = Barrier(3, timeout=3)
        both_resuming = Barrier(3, timeout=3)
        stopped: list[str] = []
        lock = Lock()
        def stop_one(session: str) -> stop_resume.Stopped:
            _ = both_stopping.wait()
            with lock:
                stopped.append(session)
            return stop_resume.Stopped(session, 123)
        def run(*_command: str) -> str:
            args = self._typed(_command)
            identity = args[args.index("--resume") + 1]
            with lock:
                self.assertIn(identity, stopped)
            progress = saved_move_progress()
            row = next(item for item in progress.members if item.member.reference == identity)
            assert isinstance(row.state, moves.MemberMoving)
            self.assertTrue(row.state.stopped)
            _ = both_resuming.wait()
            return ""
        self.start.side_effect = run
        with patch.object(stop_resume, "_stop", side_effect=stop_one):
            results = stop_resume.move_sessions(["019b3a40-4250-7000-8000-000000000102", "sid-beta", "sid-gamma"], "claude4", why="limit")
        self.assertEqual(results, [stop_resume.ClaudeUp("019b3a40-4250-7000-8000-000000000102", "w1:p2", "claude4"),
                                   stop_resume.ClaudeUp("sid-beta", "w1:p4", "claude4"),
                                   stop_resume.ClaudeUp("sid-gamma", "w1:p6", "claude4")])
        self.assertCountEqual(stopped, ["019b3a40-4250-7000-8000-000000000102", "sid-beta", "sid-gamma"])
        calls = [self._typed(cast(tuple[str, ...], invocation.args)) for invocation in self.start.call_args_list]
        self.assertEqual({args[2]: args[args.index("--resume") + 1] for args in calls},
                         {"w1:p2": "019b3a40-4250-7000-8000-000000000102", "w1:p4": "sid-beta", "w1:p6": "sid-gamma"})

    def test_batch_failures_do_not_stop_other_members(self) -> None:
        def stop_one(session: str) -> stop_resume.NotRunning:
            if session == "stop-error":
                raise OSError("cannot signal")
            return stop_resume.NotRunning(session)
        def resume_one(session: str, *, why: str, to: str,
                       client: herdr.Herdr) -> stop_resume.ClaudeUp | stop_resume.SessionNotFound:
            self.assertIs(client, self.client)
            self.assertEqual(why, "limit")
            if session == "resume-error":
                raise OSError("cannot run")
            if session == "gone-tab":
                return stop_resume.SessionNotFound(session)
            self.launched.add(session)
            return stop_resume.ClaudeUp(session, "own-pane", to)
        with patch.object(stop_resume, "_stop", side_effect=stop_one), patch.object(stop_resume, "resume", side_effect=resume_one):
            results = stop_resume.move_sessions(["stop-error", "resume-error", "gone-tab", "good"], "claude4", why="limit")
        self.assertEqual(results, [stop_resume.StopFailed("stop-error", "cannot signal"),
            stop_resume.ResumePending("resume-error", "claude4", "cannot run"),
            stop_resume.ResumePending("gone-tab", "claude4", "session has no tab after stop"), stop_resume.ClaudeUp("good", "own-pane", "claude4")])

    def test_two_watcher_failures_send_one_phone_alert(self) -> None:
        rows = tuple(staff.StaffRow(staff.StaffId(f"staff-{index}"), "showrunner", f"runner-{index}-" + "x" * 70,
                                   staff.StaffRoot(), current_session=staff.StaffId(f"native-{index}"))
                     for index in range(10))
        record = staff.StaffSnapshot(rows)
        selected = [str(row.current_session) for row in rows]
        attempts: list[str] = []
        posted: list[str] = []
        receipt = self.root / "push-receipt"

        def phone(_url: str, data: bytes) -> tuple[int, bytes]:
            posted.append(parse_qs(data.decode())["message"][0])
            return 200, b'{"status":1}'

        def send(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(command[command.index("--repeat-minutes") + 1],
                             str(conf.read("accounts").whole("move.alert_repeat_minutes")))
            action = next(argument.removeprefix("action=") for argument in command if argument.startswith("action="))
            self.assertLessEqual(len(action), pushover.ACTION_TEXT_MAX)
            key = command[command.index("--key") + 1]
            attempts.append(key)
            if receipt.is_file() and receipt.read_text() == key:
                return subprocess.CompletedProcess(command, 0, "SKIPPED: repeat window\n", "")
            _ = receipt.write_text(key)
            values = {entry.split("=", 1)[0]: entry.split("=", 1)[1] for entry in command
                      if entry.partition("=")[0] in ("sender", "action", "body", "title")}
            push = render("alert.decision", **values)
            full = render(push.id, **(values | {"body": "These sessions did not finish their move for showrunners: "
                                                + ", ".join(row.name for row in rows) + "."}))
            self.assertGreater(len(full.message), phone_message_limit(full.sender, full.id))
            self.assertLessEqual(len(full.message), MESSAGE_MAX)
            with (patch.object(pushover, "read_keys", return_value={"user": "fixture", "token": "fixture"}),
                  patch.object(pushover, "log"), redirect_stdout(io.StringIO())):
                self.assertEqual(pushover.post_message(push.sender, "1", push.title, push.message,
                                                       self.root / "phone-keys", phone, "", key, push.id), 0)
            return subprocess.CompletedProcess(command, 0, "SENT: fixture\n", "")

        def stop_member(reference: str) -> stop_resume.NotRunning:
            member = record.by_id(staff.StaffId(reference))
            assert member is not None
            return stop_resume.NotRunning(member.current_session)

        def fail(identity: str, **_options: object) -> stop_resume.ResumeFailed:
            return stop_resume.ResumeFailed(identity, "fixture start failed")

        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(staff, "snapshot", return_value=record),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "_stop", side_effect=stop_member) as stop,
              patch.object(stop_resume, "resume", side_effect=fail),
              patch.object(accounts, "current_move_account", return_value="claude4"),
              patch.object(stop_resume, "_send_move_push", SEND_MOVE_PUSH),
              patch.object(remote, "local_machine", return_value="natedev"),
              patch.object(showrunners, "tell", return_value="told fixture") as tell,
              patch.object(subprocess, "run", side_effect=send)):
            for _pass in range(2):
                self.assertEqual(stop_resume.move_sessions(selected, "claude4", why="move", requester="director", cause="auto",
                                                          intent=moves.FollowGroupAccount("showrunners")),
                                 [stop_resume.ResumePending(identity, "claude4", "fixture start failed")
                                  for identity in selected])
            with redirect_stdout(io.StringIO()) as result:
                self.assertEqual(stop_resume.main(["result"]), 0)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(posted), 1)
        self.assertEqual(attempts, ["account-move:showrunners:claude4"] * 2)
        self.assertEqual(stop.call_count, 20)
        self.assertEqual(tell.call_count, 20)
        shown = posted[0]
        self.assertIn("stop_resume.py retry", shown)
        self.assertIn("stop_resume.py result", shown)
        self.assertIn("10 sessions did not finish their move for showrunners.", shown)
        self.assertTrue(shown.endswith("Sent by: accounts · Template: alert.decision"))
        self.assertLessEqual(len(shown), MESSAGE_MAX)
        self.assertEqual(len(moves.pending_move_requests()), len(rows))
        for row in rows:
            self.assertIn(f"{row.name}: group:showrunners", result.getvalue().splitlines())
            self.assertNotIn(row.current_session, shown)
        self.assertEqual([entry["kind"] for entry in moves.read_moves()].count("failed"), 20)

    def test_an_unusable_sender_limit_preserves_the_pending_move_results(self) -> None:
        _ = write_config_fixture(self.root / "configuration/notify.conf", "pushover.max_source_chars=0\n")
        session = "019b3a40-4250-7000-8000-000000000102"
        with (patch.object(stop_resume, "_stop", side_effect=stop_resume.NotRunning),
              patch.object(stop_resume, "resume", side_effect=OSError("fixture start failed")),
              patch.object(stop_resume, "_send_move_push") as send):
            results = stop_resume.move_sessions([session], "claude4", why="move")
        self.assertEqual(results, [stop_resume.ResumePending(session, "claude4", "fixture start failed")])
        self.assertEqual([request.member.reference for request in moves.pending_move_requests()], [session])
        send.assert_called_once()

    def test_a_pending_move_of_a_test_session_tells_the_producer_and_not_the_phone(self) -> None:
        holder = duty_holder_fixture(staff.Duty.ACCOUNT_FAULTS)
        kinds: tuple[tuple[staff.Kind, str], ...] = (("showrunner", "real"), ("test_showrunner", "i1716-trial"))
        rows = tuple(staff.StaffRow(staff.StaffId(name), kind, name, staff.StaffRoot(), current_session=staff.StaffId(name))
                     for kind, name in kinds)
        record = staff.StaffSnapshot((*rows, holder))

        def fail(identity: str, **_options: object) -> stop_resume.ResumeFailed:
            return stop_resume.ResumeFailed(identity, "fixture start failed")

        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(staff, "snapshot", return_value=record),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "_stop", side_effect=stop_resume.NotRunning),
              patch.object(stop_resume, "resume", side_effect=fail),
              patch.object(stop_resume, "_send_move_push", return_value=True) as push,
              patch.object(unrouted_alert, "send_message") as message):
            _ = stop_resume.move_sessions([row.name for row in rows], "claude4", why="move")
        alert = cast(RenderedPush, push.call_args.args[0])
        push.assert_called_once()
        self.assertIn(": real.", alert.message)
        self.assertNotIn("i1716-trial", alert.message)
        message.assert_called_once()
        address, sender, text = cast(tuple[str, str, str], message.call_args.args)
        self.assertEqual((address, sender), (f"staff:{holder.id}", "accounts"))
        self.assertIn("did not finish their move to claude4: i1716-trial.", text)

    def test_a_move_by_hand_takes_a_busy_row_when_its_operation_ends(self) -> None:
        busy = staff.StaffId("busy")
        rows = staff.StaffSnapshot((
            staff.StaffRow(busy, "showrunner", "busy", staff.StaffRoot(), current_session=busy),
        ))
        original = staff.slot_operation
        attempts = 0
        stopped: list[str] = []

        @contextmanager
        def acquire(key: str, name: str, *, join: bool = True) -> Generator[None]:
            nonlocal attempts
            if key == busy:
                attempts += 1
                if attempts == 1:
                    raise staff.StaffRefused("another move holds this row")
                # The free row moved before the wait for the busy row.
                self.assertEqual(stopped, ["available"])
            with original(key, name, join=join):
                yield

        def stop(identity: str) -> stop_resume.NotRunning:
            stopped.append(identity)
            return stop_resume.NotRunning(identity)

        up = stop_resume.ClaudeUp("available", "own-pane", "claude4")
        with (patch.object(staff, "initial_snapshot", return_value=rows),
              patch.object(staff, "slot_operation", side_effect=acquire),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop", side_effect=stop),
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(stop_resume, "_send_move_push") as send):
            results = stop_resume.move_sessions([busy, "available"], "claude4", why="move", user_command=True)
        self.assertEqual(results, [up, up])
        self.assertEqual(attempts, 2)
        self.assertEqual(stopped, ["available", busy])
        self.detach.assert_not_called()
        send.assert_not_called()
        self.assertEqual(moves.pending_move_requests(), ())

    def test_busy_batch_prints_its_own_target_instead_of_retrying_the_saved_move(self) -> None:
        identity = self.entry["session_id"]
        saved = moves.LatestMoveRequest("a" * 32, "claude4")
        key = moves.native_row_key(identity)
        log = self.root / "busy-move.log"
        with (staff.session_operation(identity, native_key=key), staff.mark_row_move(key, "claude4"),
              patch.object(stop_resume, "_load_batch_modules"), patch.object(stop_resume, "_stop") as stopped):
            moves.write_latest_request(identity, saved, name="alpha")
            self.assertEqual(stop_resume.main(["batch", "--target", "claude3", "--log", str(log), "--", identity]), 1)
        stopped.assert_not_called()
        self.assertEqual(moves.read_latest_request(identity), saved)
        line, = log.read_text().splitlines()
        self.assertIn("another operation holds this row", line)
        self.assertIn(f"batch --target claude3 -- {identity}", line)
        self.assertNotIn(moves.RETRY_COMMAND, line)

    def test_busy_group_command_moves_to_the_current_group_account(self) -> None:
        identity = self.entry["session_id"]
        key = moves.native_row_key(identity)
        log = self.root / "group-move.log"
        selected = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude3"), "codex1")

        def read_role() -> role_map.RoleMap:
            self.assertIsInstance(staff.row_activity(key), staff.RowBusy)
            return selected

        def resume_member(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            return stop_resume.ClaudeUp(session, "own-pane", target)

        with (patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop", side_effect=stop_resume.NotRunning) as stop,
              patch.object(stop_resume, "_resume_move", side_effect=resume_member) as resume):
            with staff.session_operation(identity, native_key=key):
                waiting, = stop_resume.move_sessions([identity], "claude4", why="move",
                    intent=moves.FollowGroupAccount("showrunners"))
            assert isinstance(waiting, moves.MoveWaitingForRow)
            stop.assert_not_called()
            command = shlex.split(waiting.command)[2:]
            with (patch.object(role_map, "is_role_map_host", return_value=True),
                  patch.object(role_map, "_local_role_map", side_effect=read_role) as read):
                self.assertEqual(stop_resume.main([command[0], "--log", str(log), *command[1:]]), 0)
        self.assertEqual(resume.call_args.args[1], "claude3")
        self.assertEqual(command[1:3], ["--group", "showrunners"])
        self.assertNotIn("--target", command)
        read.assert_called_once()

    def test_busy_batch_command_creates_the_default_move_log_directory(self) -> None:
        identity = self.entry["session_id"]
        state = self.root / "missing" / "shutdown"
        moved = stop_resume.ClaudeUp(identity, "own-pane", "claude4")
        with (patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(state)}),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop", side_effect=stop_resume.NotRunning) as stop,
              patch.object(stop_resume, "_resume_move", return_value=moved)):
            with staff.session_operation(identity, native_key=moves.native_row_key(identity)):
                waiting, = stop_resume.move_sessions([identity], "claude4", why="move")
            assert isinstance(waiting, moves.MoveWaitingForRow)
            stop.assert_not_called()
            self.assertFalse(state.parent.exists())
            command = shlex.split(waiting.command)[2:]
            self.assertNotIn("--log", command)
            self.assertEqual(stop_resume.main(command), 0)
        stop.assert_called_once()
        self.assertIn('"result": "ClaudeUp"', (state / "move.log").read_text())

    def test_same_target_move_reports_in_progress_without_stopping_its_member(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "renamed", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        # The holder record includes argv. Use the command of the fixture holder.
        with (patch.object(sys, "argv", ["stop_resume.py", "batch", "--target", "claude4", "--", str(row.id)]),
              staff.slot_operation(row.id, row.name), staff.mark_row_move(row.id, "claude4"),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(stop_resume, "_stop") as stop):
            result = stop_resume.move_sessions([row.name], "claude4", why="move")
        self.assertEqual(result, [moves.MoveInProgress(row.name, "claude4")])
        stop.assert_not_called()
        progress, = moves.read_move_progress()
        saved, = progress.members
        self.assertIsInstance(saved.state, moves.MemberMoveFailed)
        assert isinstance(saved.state, moves.MemberMoveFailed)
        self.assertEqual(saved.state.reason, "Another move is in progress.")
        self.assertIs(saved.state.failure_kind, moves.MoveFailureKind.MOVE_IN_PROGRESS)

    def test_delayed_group_handoff_cannot_reverse_a_newer_move(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        up = stop_resume.ClaudeUp(row.current_session, "fixture-pane", "claude3")
        cached = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude4"), "codex1")
        latest = role_map.RoleMap(role_map.StoredGroupSelections(showrunners="claude3"), "codex1")

        role_reads = iter((cached, latest))

        def read_role() -> role_map.RoleMap:
            self.assertIsInstance(staff.row_activity(row.id), staff.RowBusy)
            return next(role_reads)

        with (role_map.supplied_role_map(cached),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(role_map, "_local_role_map", side_effect=read_role) as read,
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=stop_resume.LiveMoveSource(up, 123, "generation-1")),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop") as stop,
              patch.object(stop_resume, "_send_move_push") as push):
            with stop_resume.detached_moves():
                result = stop_resume.move_sessions([row.id], "claude4", why="move",
                    intent=moves.FollowGroupAccount("showrunners"))
            self.assertEqual(result, [stop_resume.MoveHandedOff(row.id)])
            read.assert_called_once()
            self.detach.assert_called_once()
            argv = cast(list[str], self.detach.call_args.args[0])
            self.assertIn("--group", argv)
            self.assertEqual(argv[argv.index("--target") + 1], "claude4")
            log = self.root / "move.log"
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 0)
        self.assertEqual(read.call_count, 2)
        self.assertIn('"account": "claude3"', log.read_text())
        stop.assert_not_called()
        push.assert_not_called()

    def test_handoff_moves_to_the_current_role_without_a_prior_row_marker(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        up = stop_resume.ClaudeUp(row.current_session, "fixture-pane", "claude3")
        intent = moves.FollowGroupAccount("showrunners")
        request_id = "b" * 32
        moves.write_latest_request(row.current_session, moves.LatestMoveRequest(request_id, "group:showrunners"))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(accounts, "current_move_account", return_value="claude3"),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(row.current_session)) as stop,
              patch.object(stop_resume, "_resume_move", return_value=up) as resume):
            result = stop_resume.move_sessions([row.id], "claude4", why="move",
                intent=intent, request=stop_resume.DetachedMoveRequest(request_id, frozenset({row.id})))
        self.assertEqual(result, [up])
        stop.assert_called_once_with(row.id)
        self.assertEqual(resume.call_args.args[:2], (row.current_session, "claude3"))

    def test_detached_group_checks_the_destination_after_its_warning(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        destination = self.root / ".claude4"
        notes = self.root / "notes"
        notes.mkdir(exist_ok=True)
        _ = (notes / "claude4.md").write_text("---\nlogin: fixture@example.invalid\n---\n")
        _ = (destination / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "fixture@example.invalid"},
        }))
        write_claude_move_credentials(destination)
        self.assertIsInstance(CHECK_MOVE_TARGET("claude4", datetime.now(timezone.utc), repair=False),
                              accounts.MoveTargetReady)
        log = self.root / "move.log"
        batch_id = "d" * 32
        moves.write_latest_request(row.current_session, moves.LatestMoveRequest(batch_id, "group:showrunners"))

        def wait(*_args: object) -> None:
            _ = destination.rename(self.root / "unavailable")

        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(accounts, "current_move_account", return_value="claude4"),
              patch.object(accounts, "check_move_target", wraps=CHECK_MOVE_TARGET) as check,
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_warn_moves", side_effect=wait),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_stop") as stop,
              patch.object(stop_resume, "_resume_move") as resume,
              patch.object(stop_resume, "_send_move_push") as send):
            code = stop_resume.main(["batch", "--group", "showrunners", "--cause", "auto", "--warn-seconds", "1", "--request-id", batch_id, "--staff-member", row.id, "--log", str(log), "--", row.id])
        self.assertEqual(code, 1)
        check.assert_called_once()
        stop.assert_not_called()
        resume.assert_not_called()
        send.assert_called_once()
        self.assertIn("claude4 has no usable account directory", log.read_text())
        self.assertEqual(moves.read_latest_request(row.current_session), moves.LatestMoveRequest(batch_id, "group:showrunners"))

    def test_move_rechecks_target_sign_in_before_request_or_stop(self) -> None:
        identity = self.entry["session_id"]
        destination = self.root / ".claude4"
        notes = self.root / "notes"
        notes.mkdir(exist_ok=True)
        _ = (notes / "claude4.md").write_text("---\nlogin: fixture@example.invalid\n---\n")
        _ = (destination / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "fixture@example.invalid"},
        }))
        write_claude_move_credentials(destination)
        self.assertIsInstance(CHECK_MOVE_TARGET("claude4", datetime.now(timezone.utc), repair=False),
                              accounts.MoveTargetReady)

        def lose_sign_in(row: stop_resume.LockedMoveRow, account: str, record: staff.StaffSnapshot, *,
                         check_presence: bool) -> object:
            _ = (destination / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
                "refreshTokenExpiresAt": int(datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp() * 1000),
            }}))
            return REAL_PREPARE_MOVE(row, account, record, check_presence=check_presence)

        with (patch.object(accounts, "check_move_target", wraps=CHECK_MOVE_TARGET),
              patch.object(stop_resume, "_prepare_move", side_effect=lose_sign_in),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=stop_resume.ClaudeUp(identity, "pane", "claude4"))):
            result = stop_resume.move_sessions([identity], "claude4", why="move", cause="auto")
        failed, = result
        self.assertIsInstance(failed, stop_resume.StopFailed)
        assert isinstance(failed, stop_resume.StopFailed)
        self.assertIn("claude4 has no sign-in on this machine", failed.reason)
        stopped.assert_not_called()
        self.assertEqual(moves.read_moves(), [])

    def test_a_detached_native_move_switches_to_the_staff_lock_on_admission(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        record = staff.StaffSnapshot(())
        native_key = moves.native_row_key(row.current_session)
        original = staff.slot_operation

        @contextmanager
        def acquire(key: str, name: str, *, join: bool = True) -> Generator[None]:
            nonlocal record
            with original(key, name, join=join):
                if key == native_key:
                    record = staff.StaffSnapshot((row,))
                yield

        def stop(reference: str) -> stop_resume.NotRunning:
            self.assertEqual(reference, row.id)
            self.assertIsInstance(staff.row_activity(native_key), staff.RowBusy)
            self.assertEqual(staff.row_activity(row.id), staff.RowMoving("claude4"))
            return stop_resume.NotRunning(row.current_session)

        up = stop_resume.ClaudeUp(row.current_session, "fixture-pane", "claude4")
        request_id = "c" * 32
        moves.write_latest_request(row.current_session, moves.LatestMoveRequest(request_id, "claude4"))
        with (patch.object(staff, "initial_snapshot", side_effect=lambda: record),
              patch.object(staff, "slot_operation", side_effect=acquire),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop", side_effect=stop) as stopped,
              patch.object(stop_resume, "_resume_move", return_value=up)):
            result = stop_resume.move_sessions([row.current_session], "claude4", why="move",
                request=stop_resume.DetachedMoveRequest(request_id, frozenset()))
        self.assertEqual(result, [up])
        stopped.assert_called_once_with(row.id)

    def test_staff_and_conversation_references_share_one_stop_and_resume(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        up = stop_resume.ClaudeUp(row.current_session, "fixture-pane", "claude4")
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(row.current_session)) as stop,
              patch.object(stop_resume, "_resume_move", return_value=up) as resume):
            results = stop_resume.move_sessions([row.current_session, row.id], "claude4", why="move")
        self.assertEqual(results, [up, up])
        stop.assert_called_once_with(row.id)
        resume.assert_called_once()

    def test_handoffs_report_busy_rows_without_sending_them_to_the_child(self) -> None:
        rows = tuple(staff.StaffRow(staff.StaffId(name), "showrunner", name, staff.StaffRoot(),
                                   current_session=staff.StaffId(f"native-{name}"))
                     for name in ("busy", "available"))
        busy, available = rows
        up = stop_resume.ClaudeUp(available.current_session, "fixture-pane", "claude4")
        log = self.root / "move.log"
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": available.current_session}),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(available.current_session)) as stop,
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "_send_move_push") as send):
            with staff.slot_operation(busy.id, busy.name), staff.mark_row_move(busy.id, "claude3"):
                results = stop_resume.move_sessions([busy.id, available.id], "claude4", why="move", cause="auto")
            self.assertIsInstance(results[0], moves.MoveWaitingForRow)
            self.assertIsInstance(results[1], stop_resume.MoveHandedOff)
            send.assert_not_called()
            self.detach.assert_called_once()
            argv = cast(list[str], self.detach.call_args.args[0])
            self.assertEqual(argv[argv.index("--") + 1:], [available.current_session])
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 0)
        stop.assert_called_once_with(available.id)
        send.assert_not_called()
        self.assertEqual(moves.pending_move_requests(), ())

    def test_a_self_move_by_hand_sends_its_held_rows_to_the_child_which_gives_the_batch_command(self) -> None:
        rows = tuple(staff.StaffRow(staff.StaffId(name), "showrunner", name, staff.StaffRoot(),
                                   current_session=staff.StaffId(f"native-{name}"))
                     for name in ("busy", "available"))
        busy, available = rows
        up = stop_resume.ClaudeUp(available.current_session, "fixture-pane", "claude4")
        log = self.root / "move.log"
        number = conf.ConfigRead.number
        clock = [120.0]

        def short_move_limit(settings: conf.ConfigRead, key: str) -> float:
            return 1.0 if key == "move.stuck_seconds" else number(settings, key)

        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": available.current_session}),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(available.current_session)) as stop,
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(stop_resume, "monotonic", side_effect=lambda: clock[0]),
              patch.object(conf.ConfigRead, "number", new=short_move_limit)):
            with staff.slot_operation(busy.id, busy.name):
                results = stop_resume.move_sessions([busy.id, available.id], "claude4", why="move", user_command=True)
                self.assertTrue(all(isinstance(result, stop_resume.MoveHandedOff) for result in results), results)
                self.detach.assert_called_once()
                argv = cast(list[str], self.detach.call_args.args[0])
                self.assertIn("--user-command", argv)
                self.assertEqual(argv[argv.index("--move-deadline") + 1], "121.0")
                self.assertIsInstance(cast(object, self.detach.call_args.kwargs["log_fd"]), int)
                self.assertEqual(set(argv[argv.index("--") + 1:]), {busy.current_session, available.current_session})
                clock[0] = 122.0
                with patch.object(time, "sleep", side_effect=AssertionError("the handoff extended the deadline")):
                    self.assertEqual(stop_resume.main(["batch", "--log", str(log), *argv[1:]]), 1)
        stop.assert_called_once_with(available.id)
        text = log.read_text()
        self.assertIn(moves.batch_move_command(busy.current_session, "claude4", user_command=True), text)
        self.assertNotIn(moves.RETRY_COMMAND, text)
        self.assertEqual(moves.pending_move_requests(), ())

    def test_a_dead_owner_target_is_not_a_live_move_on_a_busy_row(self) -> None:
        row = staff.StaffRow(staff.StaffId("fixed"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("current"))
        with staff.slot_operation(row.id, row.name):
            lock = self.root / "rows" / f"{row.id}.lock"
            _ = lock.write_text(json.dumps({"at": 1, "pid": 73, "start": "old", "target": "claude4"}))
            with patch.object(process_start, "process_start", return_value=process_start.Started("replacement")):
                self.assertEqual(staff.row_activity(row.id), staff.RowBusy())

    def test_freestanding_resume_failure_uses_the_saved_name(self) -> None:
        identity = self.entry["session_id"]
        with (patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
              patch.object(stop_resume, "resume", return_value=stop_resume.ResumeFailed(identity, "fixture")),
              patch.object(stop_resume, "_send_move_push") as send):
            result = stop_resume.move_sessions([identity], "claude4", why="move")
        self.assertEqual(result, [stop_resume.ResumePending(identity, "claude4", "fixture")])
        send.assert_called_once()
        pushed = cast(RenderedPush, send.call_args.args[0])
        member = moves.MoveMember(identity, "alpha")
        self.assertIn(member.name, pushed.values["body"])
        self.assertNotIn(identity, pushed.values["body"])
        self.assertEqual(tuple(item.member for item in moves.pending_move_requests()), (member,))

    def test_retry_keeps_units_with_equal_names_in_distinct_productions(self) -> None:
        parents = tuple(staff.StaffRow(staff.StaffId(name), "showrunner", name, staff.StaffRoot(),
                                      current_session=staff.StaffId(f"native-{name}"))
                        for name in ("orchard", "studio"))
        units = tuple(staff.StaffRow(staff.StaffId(f"{parent.id}-build"), "unit", "build",
                                    staff.ReportsTo(parent.id), current_session=staff.StaffId(f"native-{parent.id}-build"))
                      for parent in parents)
        record = staff.StaffSnapshot((*parents, *units))
        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "_stop", side_effect=partial(stop_resume.StopFailed, reason="fixture")),
              patch.object(stop_resume, "_send_move_push") as send):
            _ = stop_resume.move_sessions([row.id for row in units], "claude4", why="move")
        send.assert_called_once()
        pushed = cast(RenderedPush, send.call_args.args[0])
        self.assertIn("orchard/build, studio/build", pushed.values["body"])
        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "move_sessions", return_value=[stop_resume.ClaudeUp("unit", "pane", "claude4")]) as move):
            self.assertEqual(stop_resume.main(["retry"]), 0)
        self.assertCountEqual([call.args for call in move.call_args_list], [([row.current_session], "claude4") for row in units])
        for invoked in move.call_args_list:
            request = cast(moves.PendingMoveRequest, invoked.kwargs["request"])
            self.assertEqual(request.member.reference, cast(list[str], invoked.args[0])[0])

    def test_cli_prints_one_line_and_uses_the_result_exit_status(self) -> None:
        for arguments, expected in ((["stop", "alpha"], 0), (["resume", "alpha", "--why", "maintenance"], 0),
                                    (["stop", "elsewhere"], 2)):
            with self.subTest(arguments=arguments), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(shutdown.main(arguments), expected)
                self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.launched.clear()
        self.live.return_value = sessions.LiveSessionProcess(123)
        self.client.native_ids["w1:p2"] = self.entry["session_id"]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(shutdown.main(["resume", "alpha", "--why", "maintenance"]), 0)
        self.assertEqual(len(output.getvalue().splitlines()), 1)


    def test_own_pane_resume_by_old_tab_label_keeps_the_fixed_staff_reference(self) -> None:
        identity = self.entry["session_id"]
        row = staff.StaffRow(staff.StaffId("fixed-alpha"), "producer", "renamed-alpha", staff.STAFF_ROOT,
                             current_session=staff.StaffId(identity))
        self.tab_titles["w1:t9"] = "alpha"
        retained = pane_launch.retained_launch(self.entry, staff.StaffSnapshot((row,)))
        pane_record.save("agents", {"w1:p2": retained}, record=staff.StaffSnapshot((row,)))
        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}),
              patch.object(stop_resume, "_exec_in_own_pane", side_effect=SystemExit) as execute):
            with self.assertRaises(SystemExit):
                _ = stop_resume.resume(str(row.id))
        self.assertEqual(pane_record.read("agents")["w1:p2"].get("staff_id"), row.id)
        execute.assert_called_once()
        launched = cast(pane_launch.CurrentLaunch, execute.call_args.args[1])
        self.assertEqual(launched["session_id"], identity)
        self.assertEqual(launched["name"], row.name)


REAL_PREPARE_MOVE = stop_resume._prepare_move  # pyright: ignore[reportPrivateUsage]
REAL_MOVE_NOW = stop_resume._move_now  # pyright: ignore[reportPrivateUsage]
REAL_TAB_OF = stop_resume._tab_of  # pyright: ignore[reportPrivateUsage]
REAL_CURRENT_KIND = pane_launch.current_kind
REAL_RUNNING_ON_ACCOUNT = stop_resume.running_on_account
REAL_HUNG_ROW_HOLDER = stop_resume._hung_row_holder  # pyright: ignore[reportPrivateUsage]
# A slow step waits for the deadline to end the holders. Under a load of 60 that takes more than 5 s.
# This bound only stops a test that hangs; the deadline under test stays 0.5 s.
HOLDER_END_WAIT_SECONDS = 120


@final
class FreshJobStopTests(StaffTestCase):
    def test_stop_interrupts_and_cleans_a_test_job_without_a_restart(self) -> None:
        self.check_stop_and_resume_of_document_job("test_showrunner")

    def test_live_document_job_refuses_ordinary_resume_and_stops_with_cleanup(self) -> None:
        self.check_stop_and_resume_of_document_job("showrunner")

    def check_stop_and_resume_of_document_job(self, kind: Literal["showrunner", "test_showrunner"]) -> None:
        from scripts.astra import astra_work
        from scripts.lib import process_start
        from scripts.production import document_job
        from scripts.usage import collect

        parent = fixture_member(kind, name="document-job-parent" if kind == "showrunner" else f"i1716-{uuid4().hex[:8]}-parent")
        brief = astra_work.DocumentBrief(parent.id, "fixture-stop-job", "designer", "", str(self.root), "Work.", (), ())
        folder = astra_work.job_folder(astra_work.document_job_id(parent.id, brief.request_id))
        profile = astra_work.JobProfile("claude", "opus", "high", "", "claude1")
        job = astra_work.reserve_document_job(folder, brief, profile)
        home = folder / "native"
        home.mkdir()
        native = staff.native_id(fixture_runtime_id(job.name))
        started = datetime.now(timezone.utc)
        launch = astra_work.JobLaunchProved("natedev", started.isoformat(), "fixture-herdr", str(home), native,
                                           "w1:p1", "fixture-terminal", "", 123)
        astra_work.write_document_job(folder, replace(job, launch=launch))
        _ = staff.reserve_document_job_host(parent, job.id, brief.digest, "natedev")
        row = staff.publish_document_job(parent, native, job.name, staff.SessionHome(home),
            staff.NativeOwnerStart("claude", "natedev", started), job.id, brief.role)
        names = LaunchNames(staff.snapshot())
        with patch.object(herdr, "launch_prepared_agent", side_effect=AssertionError("ordinary client started")):
            resume_from_names = stop_resume._resume_from_names  # pyright: ignore[reportPrivateUsage]
            resumed = resume_from_names(row.id, names, why="fixture", to=None, requester="",
                                       keep_workers=False, client=herdr.LaunchClientSource.NEW)
        self.assertEqual(resumed, stop_resume.ResumeFailed(row.id, "a fresh document job cannot resume as a continuing worker\n" +
            "Run `/astra_review --retry <run folder>` or repeat the original `assign.sh` request with the same request ID."))
        pane: pane_reader.PaneIdentity = {"pane_id": launch.pane, "terminal_id": launch.terminal, "workspace_id": "w1",
                                   "session_id": native}
        with (patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}),
              patch.object(pane_reader, "herdr_binary", return_value="fixture-herdr"),
              patch.object(pane_reader.HerdrReader, "pane_row", return_value=pane),
              patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneRunning(("fixture",))),
              patch.object(herdr.Herdr, "quit_agent") as quit_agent,
              patch.object(herdr.Herdr, "close_terminal_pane", return_value=True) as close_pane,
              patch.object(process_start, "process_start", return_value=process_start.Gone()),
              patch.object(document_job, "_deliver_document_job_notice", return_value=True),
              patch.object(worker_panes, "start_or_resume", side_effect=AssertionError("the job restarted"))):
            result = stop_resume.stop(row.id)
            usage = collect.read_job_usage(job.id)
        self.assertEqual(result, stop_results.Stopped(native, launch.pid))
        quit_agent.assert_not_called()
        close_pane.assert_called_once_with(launch.pane, launch.terminal)
        self.assertTrue(home.exists())
        self.assertIsNone(staff.snapshot().by_id(row.id))
        self.assertEqual(usage.outcome, collect.JobUsageOutcome.INTERRUPTED)


HOLDER_CODE = """
import signal
import sys
from contextlib import ExitStack
from scripts.accounts import moves
from scripts.agents import shutdown_record
from scripts.production import staff

if sys.argv[-1] == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
row = sys.argv[2]
operation = (shutdown_record.active_operation() if sys.argv[1].startswith("restart")
             else open(sys.argv[-1], sys.argv[1]) if sys.argv[1] in ("rb", "a+b")
             else staff.slot_operation(moves.native_row_key(row), row))
with operation as activity, ExitStack() as locks:
    if isinstance(activity, shutdown_record.RestartActivity):
        if sys.argv[1] == "restart-slot":
            locks.enter_context(staff.slot_operation(row, row))
        else:
            activity.claim_rows([row])
            if sys.argv[1] == "restart-released":
                activity.release_rows([row])
    print("ready", flush=True)
    signal.pause()
"""


# Only this interpreter forks. The test can run a watcher thread.
HOLDER_SERVER = r"""
import json, os, signal, socket, subprocess, sys
from contextlib import suppress
from pathlib import Path
from scripts.accounts import moves
from scripts.agents import shutdown_record
from scripts.production import staff
from scripts.lib.fork_test_support import GroupStreams, forked_main

source = sys.argv[1]
def run():
    exec(source, {"__name__": "__main__"})

children = {}
with socket.socket(fileno=0) as server:
    try:
        while True:
            packet, descriptors, flags, _ = socket.recv_fds(server, 262144, 1)
            if not packet:
                break
            assert not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
            action, *args = json.loads(packet)
            if action == "start":
                argv, env, cwd = args
                fd, = descriptors
                with open(os.devnull) as empty, os.fdopen(fd, "w") as output, os.fdopen(os.dup(2), "w") as errors:
                    child = forked_main(run, argv, env, Path(cwd), group=GroupStreams(empty, output, errors, ()))
                children[child.pid] = child
                result = child.pid
            else:
                pid, timeout = args
                child = children[pid]
                try:
                    result = child.wait(timeout)
                except subprocess.TimeoutExpired:
                    result = None
                else:
                    del children[pid]
            server.sendall(json.dumps(result).encode())
    finally:
        for child in children.values():
            with suppress(ProcessLookupError):
                os.kill(child.pid, signal.SIGKILL)
            child.wait(5)
"""


@dataclass
class ForkedHolder:
    channel: socket.socket
    pid: int
    stdout: TextIO
    returncode: int | None = None

    def poll(self, timeout: float = 0) -> int | None:
        if self.returncode is None:
            self.channel.sendall(json.dumps(["wait", self.pid, timeout]).encode())
            self.returncode = cast(int | None, json.loads(self.channel.recv(64)))
        return self.returncode

    def wait(self, timeout: float) -> int:
        code = self.poll(timeout)
        if code is None:
            raise subprocess.TimeoutExpired("holder", timeout)
        return code

    def send_signal(self, sig: int) -> None:
        if self.returncode is None:
            os.kill(self.pid, sig)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)


type Holder = subprocess.Popen[str] | ForkedHolder


class MoveNowTests(unittest.TestCase):
    """A move stops and moves each session at once; a move by hand wins over an automatic move on the row."""
    moved: list[list[str]] = []
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        configuration = self.root / "config"
        environment = config_environment(configuration)
        environment.update(HOME=str(self.root), STAFF_FILE=str(self.root / "staff.json"), HERDR_BIN=MISSING_HERDR_BIN,
                           HERDR_PROC=str(self.root / "proc"))
        _ = write_config_fixture(configuration / "accounts.conf", "move.stop_margin_seconds=3\nmove.stuck_seconds=75\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, environment)))
        _ = self.enterContext(patch.object(sys, "platform", "linux"))
        self.moved = []

        def move_now(selected: list[str], target: str, **_options: object) -> list[stop_resume.MoveResult]:
            self.moved.append(list(selected))
            return [self.up(name, target) for name in selected]

        _ = self.enterContext(patch.object(stop_resume, "_move_now", side_effect=move_now))
        _ = self.enterContext(patch.object(pane_record, "RECORD_DIR", self.root / "panes"))
        _ = self.enterContext(patch.object(pane_launch, "current_kind", return_value="claude"))
        _ = self.enterContext(patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound))
        _ = self.enterContext(patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()))
        _ = self.enterContext(patch.object(stop_resume, "_send_move_push"))
        _ = self.enterContext(patch.object(time, "sleep"))

    @staticmethod
    def up(name: str, target: str = "claude3") -> stop_resume.ClaudeUp:
        return stop_resume.ClaudeUp(name, "w1:p1", target)

    def test_console_retry_records_the_original_batch(self) -> None:
        at = datetime.now(timezone.utc)
        original = "a" * 32
        failed = moves.MemberMoveFailed(at, timedelta(), "busy", "claude3")
        row = moves.MoveMemberProgress(moves.MoveMember("alpha", "alpha"), failed)
        move = moves.MoveProgress(original, "units", "claude3", "", moves.MoveInitiator.AUTOMATIC, at, (row,))
        moves.finish_move_progress(moves.TrackedMove(move, moves.own_claim_owner(), at))
        with patch.object(subprocess, "run") as launch:
            self.assertIsInstance(stop_resume.start_console_retry(original, "alpha"), stop_resume.ConsoleRetryStarted)
        environment = cast(dict[str, str], launch.call_args.kwargs["env"])
        self.assertEqual(environment["ACCOUNTS_RETRY_BATCH"], original)
        with patch.dict(os.environ, environment):
            _ = stop_resume.move_sessions(["alpha"], "claude3", why="retry account move",
                                          user_command=True, initiator=moves.MoveInitiator.CONSOLE)
        retry, = (entry for entry in moves.read_move_progress() if entry.batch_id != original)
        self.assertEqual(retry.retry_of, original)

    def test_mixed_move_resumes_the_live_member_before_test_preflight(self) -> None:
        live = staff.StaffId(str(uuid4()))
        test = staff.StaffId(str(uuid4()))
        record = staff.StaffSnapshot((
            staff.StaffRow(live, "showrunner", "fixture-live", staff.STAFF_ROOT, current_session=live),
            staff.StaffRow(test, "test_showrunner", "i1716-fixture-move", staff.STAFF_ROOT, current_session=test),
        ))
        resumed: list[str] = []

        def resume(identity: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            resumed.append(identity)
            return self.up(identity, target)

        def preflight(*_args: object, **_kwargs: object) -> Never:
            self.assertEqual(resumed, [live])
            raise role_map.RoleAccountUnavailable("missing claude test account")

        with (staff.supplied_snapshot(record),
              patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(live)),
              patch.object(stop_resume, "_resume_move", side_effect=resume),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                  accounts.NamedAccount("claude3", self.root / ".claude3"))),
              patch.object(moves, "test_member_account", side_effect=preflight) as check):
            results = stop_resume.move_sessions([test, live], "claude3", why="fixture", cause="auto",
                                                staff_members=(test, live), source_accounts={live: "claude2"})
        self.assertEqual(results, [stop_resume.StopFailed(test, "missing claude test account"), self.up(live)])
        check.assert_called_once_with("units", requested="claude3")

    def test_real_group_batch_skips_a_test_member_before_lock_and_progress(self) -> None:
        live, test = (staff.StaffId(str(uuid4())) for _ in range(2))
        record = staff.StaffSnapshot((
            staff.StaffRow(live, "showrunner", "fixture-live", staff.STAFF_ROOT, current_session=live),
            staff.StaffRow(test, "test_showrunner", "fixture-test", staff.STAFF_ROOT, current_session=test),
        ))
        operation = uuid4().hex
        original_lock = stop_resume._lock_move_row  # pyright: ignore[reportPrivateUsage]
        with (staff.supplied_snapshot(record),
              patch.object(stop_resume, "_lock_move_row", wraps=original_lock) as lock,
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(moves, "test_member_account", side_effect=AssertionError("test route"))):
            result = stop_resume.move_sessions([test, live], "claude3", why="fixture", cause="auto",
                intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT, staff_members=(test, live), operation=operation)
        self.assertEqual(result, [self.up(live)])
        lock.assert_called_once()
        self.assertEqual(lock.call_args.args[0], live)
        members = moves.read_tracked_move(operation).progress.members
        self.assertEqual([row.member.reference for row in members], [live])

    def test_move_progress_records_the_order_and_each_result_before_the_batch_ends(self) -> None:
        from threading import Event

        recorded = Event()
        during: list[moves.MoveProgress] = []
        publish = moves.write_move_progress

        def record(progress: moves.TrackedMove) -> None:
            publish(progress)
            if any(row.member.reference == "alpha" and isinstance(row.state, moves.MemberMoved)
                   for row in progress.progress.members):
                recorded.set()

        def resume(identity: str, target: str, *_args: object) -> stop_resume.ResumeResult:
            if identity == "alpha":
                return self.up(identity, target)
            if recorded.wait(5):
                during.extend(moves.read_move_progress())
            return stop_resume.ResumeFailed(identity, "Fixture start failed.")

        with (patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                  accounts.NamedAccount("claude3", self.root / ".claude3"))),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", side_effect=stop_resume.NotRunning),
              patch.object(stop_resume, "_resume_move", new=resume),
              patch.object(moves, "write_move_progress", new=record)):
            self.assertEqual(stop_resume.move_sessions(["beta", "alpha"], "claude3", why="fixture", cause="auto"),
                             [stop_resume.ResumePending("beta", "claude3", "Fixture start failed."), self.up("alpha")])
        active, = during
        self.assertEqual([item.member.reference for item in active.members], ["beta", "alpha"])
        self.assertEqual(active.initiator, moves.MoveInitiator.AUTOMATIC)
        self.assertIsInstance(active.members[0].state, moves.MemberMoving)
        self.assertIsInstance(active.members[1].state, moves.MemberMoved)
        final, = moves.read_move_progress()
        failure = final.members[0].state
        assert isinstance(failure, moves.MemberMoveFailed)
        self.assertEqual((failure.target, failure.reason), ("claude3", "Fixture start failed."))
        self.assertFalse(final.active)

    def test_move_prepares_multiple_members_with_one_pane_list(self) -> None:
        alpha, beta = str(uuid4()), str(uuid4())
        rows = staff.StaffSnapshot(tuple(
            staff.StaffRow(staff.StaffId(str(uuid4())), "session", name, staff.STAFF_ROOT,
                           current_session=staff.StaffId(identity))
            for name, identity in (("alpha", alpha), ("beta", beta))))
        reported: list[pane_reader.PaneIdentity] = [
            {"pane_id": f"pane-{identity}", "workspace_id": "workspace", "session_id": identity}
            for identity in (alpha, beta)]
        identities = {20: alpha, 21: beta}
        generation = "fixture-start"
        registry = self.root / "registry"
        registry.mkdir()
        for pid, row in zip(identities, rows.rows, strict=True):
            _ = (registry / f"{pid}.json").write_text(json.dumps({
                "sessionId": row.current_session, "pid": pid, "name": row.name, "messagingSocketPath": "",
                "procStart": generation, "updatedAt": 1,
            }))
        directory = pane_record.record_directory()
        directory.mkdir()
        shared = directory / "fixture.json"
        other = directory / "older.json"
        _ = shared.write_text(json.dumps({
            pane["pane_id"]: {"staff_id": row.id, "environment": {}, "written_at": "2026-12-11T10:00:00Z"}
            for pane, row in zip(reported, rows.rows, strict=True)
        }))
        _ = other.write_text(json.dumps({
            "old": {"session_id": alpha, "environment": {}, "written_at": "2026-12-10T10:00:00Z"},
        }))

        def socket_reply(method: str, *, pane_id: str) -> dict[str, object]:
            self.assertEqual(method, "pane.process_info")
            pid = next(pid for pid, identity in identities.items() if f"pane-{identity}" == pane_id)
            foreground_test_support.write_argv(self.root / "proc", pid, ["claude"])
            return {"process_info": {"shell_pid": 10, "foreground_process_group_id": pid,
                    "foreground_processes": [{"pid": pid, "name": "claude", "argv": ["claude"]}]}}

        def probe(_pid: int, signum: int) -> None:
            self.assertEqual(signum, 0)

        with ExitStack() as scope:
            _ = cast(object, scope.enter_context(patch.dict(os.environ, {
                "HERDR_BIN": "", "NOTIFIER_SESSIONS_DIR": str(registry),
            })))
            _ = scope.enter_context(patch.object(herdr, "shared_session", return_value=shared.stem))
            _ = scope.enter_context(patch.object(pane_reader, "herdr_binary", return_value=MISSING_HERDR_BIN))
            panes = scope.enter_context(patch.object(pane_reader.HerdrReader, "panes", return_value=reported))
            socket_request = scope.enter_context(patch.object(pane_reader.HerdrReader, "socket_request", side_effect=socket_reply))
            _ = scope.enter_context(patch.object(pane_reader.HerdrReader, "run",
                side_effect=AssertionError("Herdr CLI used for source preparation")))
            scan = scope.enter_context(patch.object(herdr.Herdr, "scan_row_panes", autospec=True,
                side_effect=herdr.Herdr.scan_row_panes))
            _ = scope.enter_context(patch.object(staff, "initial_snapshot", return_value=rows))
            _ = scope.enter_context(patch.object(os, "kill", side_effect=probe))
            _ = scope.enter_context(patch.object(sessions, "process_start", return_value=generation))
            _ = scope.enter_context(patch.object(session_records, "process_start", return_value=generation))
            _ = scope.enter_context(patch.object(pane_reader, "process_environment", return_value={}))
            _ = scope.enter_context(patch.object(account, "process_config_dir",
                return_value=account.ConfiguredClaudeFolder(self.root / ".claude1")))
            _ = scope.enter_context(patch.object(staff, "session_operation", return_value=nullcontext(rows)))
            _ = scope.enter_context(patch.object(staff, "mark_row_move", return_value=nullcontext()))
            _ = scope.enter_context(patch.object(stop_resume, "_own_claim_owner",
                return_value=moves.ClaimOwner(10, generation)))
            _ = scope.enter_context(patch.object(pane_launch, "current_kind", wraps=REAL_CURRENT_KIND))
            _ = scope.enter_context(patch.object(stop_resume, "_tab_of", wraps=REAL_TAB_OF))
            account_read = scope.enter_context(patch.object(stop_resume, "running_on_account", wraps=REAL_RUNNING_ON_ACCOUNT))
            launch_read = scope.enter_context(patch.object(pane_launch, "read_strict", wraps=pane_launch.read_strict))
            registry_read = scope.enter_context(patch.object(sessions, "read_registry", wraps=sessions.read_registry))
            proof = scope.enter_context(patch.object(staff, "runtime_id", wraps=staff.runtime_id))
            tab_read = scope.enter_context(patch.object(pane_record, "read", wraps=pane_record.read))
            results = stop_resume.move_sessions([alpha, beta], "claude3", why="fixture", cause="auto")
        self.assertEqual(results, [self.up(alpha), self.up(beta)],
                         [result.reason for result in results if isinstance(result, stop_resume.StopFailed)])
        panes.assert_called_once_with()
        scan.assert_called_once()
        self.assertEqual(socket_request.call_args_list, [
            call("pane.process_info", pane_id=f"pane-{alpha}"), call("pane.process_info", pane_id=f"pane-{beta}")])
        self.assertEqual(launch_read.call_args_list, [call(shared), call(shared), call(other)])
        tab_read.assert_not_called()
        registry_read.assert_called_once()
        self.assertEqual(proof.call_args_list, [call(20), call(21)])
        self.assertEqual(account_read.call_args_list, [
            call(alpha, f"pane-{alpha}", kind="claude", capture_generation=True),
            call(beta, f"pane-{beta}", kind="claude", capture_generation=True)])

    @contextmanager
    def move_pane_fixture(self, row: staff.StaffRow, reports: list[pane_reader.PaneIdentity]) -> Generator[Mock]:
        record = staff.StaffSnapshot((row,))
        identity = str(row.current_session)

        def reply(method: str, *, pane_id: str) -> dict[str, object]:
            self.assertEqual(method, "pane.process_info")
            self.assertIn(pane_id, {item["pane_id"] for item in reports})
            foreground_test_support.write_argv(self.root / "proc", 100, ["claude"])
            return {"process_info": {"shell_pid": 10, "foreground_process_group_id": 100,
                    "foreground_processes": [{"pid": 100, "name": "claude", "argv": ["claude"]}]}}

        with ExitStack() as scope:
            _ = cast(object, scope.enter_context(patch.dict(os.environ, {"HERDR_BIN": ""})))
            _ = scope.enter_context(patch.object(staff, "initial_snapshot", return_value=record))
            _ = scope.enter_context(patch.object(staff, "session_operation", return_value=nullcontext(record)))
            _ = scope.enter_context(patch.object(staff, "mark_row_move", return_value=nullcontext()))
            _ = scope.enter_context(patch.object(pane_reader, "herdr_binary", return_value=MISSING_HERDR_BIN))
            panes = scope.enter_context(patch.object(pane_reader.HerdrReader, "panes", side_effect=lambda: list(reports)))
            _ = scope.enter_context(patch.object(pane_reader.HerdrReader, "socket_request", side_effect=reply))
            _ = scope.enter_context(patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                pane_reader.EnvironmentThread(identity), "fixture-start", {})))
            _ = scope.enter_context(patch.object(staff, "runtime_id", return_value=identity))
            _ = scope.enter_context(patch.object(pane_launch, "current_kind", wraps=REAL_CURRENT_KIND))
            _ = scope.enter_context(patch.object(stop_resume, "_tab_of", wraps=REAL_TAB_OF))
            yield panes

    def test_move_refuses_two_proved_panes_when_only_one_reports_the_session(self) -> None:
        row = staff.StaffRow(staff.StaffId(str(uuid4())), "session", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(str(uuid4())))
        reports: list[pane_reader.PaneIdentity] = [
            {"pane_id": "p1", "workspace_id": "workspace", "session_id": row.current_session},
            {"pane_id": "p2", "workspace_id": "workspace", "session_id": None},
        ]
        with self.move_pane_fixture(row, reports):
            result, = stop_resume.move_sessions([row.id], "claude3", why="fixture", cause="auto")
        self.assertEqual(result, stop_resume.StopFailed(row.current_session, f"{row.id}: several tabs match"))
        self.assertEqual(self.moved, [])

    def test_move_reads_the_replacement_pane_after_the_warning(self) -> None:
        row = staff.StaffRow(staff.StaffId(str(uuid4())), "session", "fixture", staff.STAFF_ROOT,
                             current_session=staff.StaffId(str(uuid4())))
        reports: list[pane_reader.PaneIdentity] = [
            {"pane_id": "before", "workspace_id": "workspace", "session_id": row.current_session},
        ]

        def warn(*_args: object) -> None:
            reports[0] = {**reports[0], "pane_id": "after"}

        with (self.move_pane_fixture(row, reports) as panes,
              patch.object(stop_resume, "_warn_moves", side_effect=warn) as warned,
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()) as account_read):
            result, = stop_resume.move_sessions([row.id], "claude3", why="fixture", cause="auto", warn_seconds=1)
        self.assertEqual(result, self.up(row.id))
        warned.assert_called_once()
        self.assertEqual(panes.call_count, 2)
        self.assertEqual(account_read.call_args_list, [
            call(row.current_session, pane, kind="claude", capture_generation=True) for pane in ("before", "after")])

    def test_move_records_sent_when_the_relay_confirms_an_unknown_submission(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT)

    def test_answer_to_another_message_counts_while_resume_waits(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.QUEUED, proof="other message")

    def test_answer_before_the_resume_message_counts_and_the_message_follows(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.QUEUED, proof="early answer")

    def test_two_second_answer_starts_the_stay_check_immediately(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="quick answer")

    def test_copy_counts_only_a_new_answer_on_the_new_session(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="copy")

    def test_synthetic_and_api_error_records_do_not_count(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="errors", detached=True)

    def test_answer_after_thirty_seconds_counts_as_moved(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="slow answer")

    def test_process_exit_before_the_answer_fails_the_move(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="exit", detached=True)

    def test_move_deadline_limits_the_first_turn(self) -> None:
        turn = stop_resume.MoveTurn(herdr.TranscriptCursor(herdr.SessionTranscript(self.root, str(uuid4())),
            datetime.now(timezone.utc)), sessions.LiveSessionProcess(900, "generation"), 0.0)
        clock = ResumeClock()
        _ = write_config_fixture(self.root / "config" / "shutdown.conf", "stay_seconds=10\nopening_prompt_seconds=90\n")

        def advance(delay: float) -> None:
            clock.elapsed += delay

        with (patch.object(stop_resume, "monotonic", lambda: clock.elapsed),
              patch.object(time, "monotonic", lambda: clock.elapsed),
              patch.object(time, "sleep", advance),
              patch.object(stop_resume, "_same_process", return_value=True)):
            failure = turn.observe(self.up(str(uuid4())), 15.5, "", "")
        self.assertEqual(failure, "Claude did not answer the resume message.")
        self.assertEqual(clock.elapsed, 15.5)

    def test_move_restores_deferred_workers_before_a_director_answer_times_out(self) -> None:
        identity = staff.StaffId(str(uuid4()))
        director = staff.StaffRow(identity, "test_showrunner", "i1716-fixture-move", staff.STAFF_ROOT,
                                  current_session=identity)
        child = staff.StaffRow(staff.StaffId(str(uuid4())), "test_worker", "impl", staff.ReportsTo(identity),
                               current_session=staff.StaffId(str(uuid4())))
        record = staff.StaffSnapshot((director, child))
        events: list[str] = []

        def resume(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            move = stop_resume._move_resume.get()  # pyright: ignore[reportPrivateUsage]
            assert isinstance(move, stop_resume.MoveResume) and move.attempt is not None
            move.attempt.turn = stop_resume.MoveTurn(herdr.TranscriptCursor(
                herdr.SessionTranscript(self.root, session), datetime.now(timezone.utc)),
                sessions.LiveSessionProcess(900, "generation"), 0.0)
            return self.up(session, target)

        def timeout(*_args: object) -> str:
            events.append("wait")
            return "Claude did not answer the resume message."

        with (staff.supplied_snapshot(record),
              patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(stop_resume, "_read_move_source", return_value=stop_resume.StoppedMoveSource()),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(identity)),
              patch.object(stop_resume, "_group_admission_preflight", return_value=({}, {}, set())),
              patch.object(role_map, "is_role_map_host", return_value=False),
              patch.object(stop_resume, "_resume_move", side_effect=resume),
              patch.object(restart, "restore_profile_move_workers", side_effect=events.append) as restore,
              patch.object(stop_resume.MoveTurn, "observe", side_effect=timeout),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                  accounts.NamedAccount("claude3", self.root / ".claude3")))):
            result, = stop_resume.move_sessions([identity], "claude3", why="fixture", cause="auto",
                staff_members=(identity,), source_accounts={identity: "claude2"})
        self.assertIsInstance(result, stop_resume.MoveTurnPending)
        restore.assert_called_once_with(director.id)
        self.assertEqual(events, [director.id, "wait"])
        self.assertEqual(saved_move_progress().moved_count, 0)

    def test_compaction_during_submission_counts_the_copied_session(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="compaction")

    def test_compaction_before_launch_does_not_count(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="old marker", detached=True)

    def test_another_sessions_compaction_does_not_count(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="other marker", detached=True)

    def test_an_unreadable_compaction_marker_does_not_count(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="unreadable marker", detached=True)

    def test_missing_answer_keeps_the_request_and_alerts(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="no turn", detached=True)

    def test_move_records_unconfirmed_after_two_sends_without_a_receipt(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.UNCONFIRMED)

    def test_move_queues_the_message_when_the_destination_is_gone(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.QUEUED, proof="gone")

    def test_move_sends_the_message_when_the_live_account_is_unreadable(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="unreadable")

    def test_move_sends_the_message_on_the_observed_account(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="wrong")

    def test_detached_automatic_move_retries_the_member_on_the_wrong_account(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="wrong", detached=True)

    def test_live_move_records_queued_after_an_unknown_submission(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.QUEUED)

    def test_late_registration_delivers_the_original_message_after_a_page_read(self) -> None:
        for proof in ("late", "late empty"):
            with self.subTest(proof=proof), ExitStack() as scope:
                case = set_up_fixture(scope.callback, MoveNowTests())
                case._check_move_resend(moves.MoveResumeMessage.SENT, proof=proof)

    def test_unit_registers_during_the_move_after_the_start_limit(self) -> None:
        for proof in ("late live", "late unknown", "late command"):
            with self.subTest(proof=proof), ExitStack() as scope:
                case = set_up_fixture(scope.callback, MoveNowTests())
                case._check_move_resend(moves.MoveResumeMessage.SENT, proof=proof)

    def test_unregistered_unit_keeps_the_message_without_watchdog_recovery(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="late timeout")

    def test_two_completion_passes_send_one_late_resume_message(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="late concurrent")

    def test_late_registration_replaces_the_failed_journal_outcome(self) -> None:
        self._check_move_resend(moves.MoveResumeMessage.SENT, proof="late journal")

    def _check_move_resend(self, expected: moves.MoveResumeMessage, *, proof: str = "target",
                           detached: bool = False) -> None:
        identity = str(uuid4())
        tab = herdr.TabSession("w1:p1", "alpha", "w1", identity)
        folder = self.root / ".claude3"
        entry = pane_record.launch(tab.pane_id, identity, str(self.root), {"CLAUDE_CONFIG_DIR": str(folder)}, ["claude"])
        message = "Resume the last step."
        destination = str(uuid4()) if proof in ("copy", "compaction") else identity
        timeout = proof in ("no turn", "errors", "old marker", "other marker", "unreadable marker")
        delay = {"copy": 2, "quick answer": 2, "slow answer": 30}.get(proof)
        path = folder / "projects" / "fixture" / f"{destination}.jsonl"
        live = sessions.LiveSessionProcess(900, "generation")
        _ = write_config_fixture(self.root / "config" / "shutdown.conf",
            "start_seconds=20\nstay_seconds=10\n"
            + "opening_prompt_seconds=90\nresume_check_seconds=180\nresume_check_interval_seconds=5\n")
        attempts: list[herdr.OpeningPrompt] = []
        command_seconds = 21 if proof == "late command" else 0
        registers_at = {"late live": 24, "late unknown": 24, "late command": 26}.get(proof)
        moved = Event()
        progress_write = moves.write_move_progress

        def publish(record: moves.TrackedMove) -> None:
            progress_write(record)
            if record.progress.moved_count:
                moved.set()

        def herdr_run(*args: str, deadline: float = math.inf) -> str:
            del deadline
            if command_seconds and args[:2] == ("pane", "run"):
                advance(command_seconds)
            return ""

        def resume(session: str, **_options: object) -> stop_resume.ClaudeUp:
            move = stop_resume._move_resume.get()  # pyright: ignore[reportPrivateUsage]
            assert isinstance(move, stop_resume.MoveResume)
            if not proof.startswith("late"):
                move.independent_unit = True
            _ = stop_resume._start_session(tab, entry, "claude3", message)  # pyright: ignore[reportPrivateUsage]
            return self.up(session)

        def run(client: herdr.Herdr, pane: str, command: herdr.AgentLaunchCommand) -> None:
            _ = client.run("pane", "run", pane, *command)

        def submit(client: herdr.Herdr, pane: str, opening: herdr.OpeningPrompt, _since: datetime,
                   timeout_ms: int) -> herdr.PromptSubmitOutcome:
            self.assertIsInstance(client, stop_resume.MoveLaunchClient)
            self.assertEqual(pane, tab.pane_id)
            self.assertGreater(timeout_ms, 0)
            attempts.append(opening)
            path.parent.mkdir(parents=True)
            def record(kind: str, seconds: int, **fields: object) -> str:
                return json.dumps({"type": kind, "timestamp": (_since + timedelta(seconds=seconds)).isoformat(),
                                   **fields}) + "\n"

            rows = record("assistant", -1, message={"model": "opus"})
            rows += record("user", 1, message={"content": "Another task" if proof == "other message" else message})
            marker = self.root / ".local/state/compaction" / f"{destination}.json"
            if proof == "compaction":
                hook = Path(__file__).resolve().parents[1] / "hooks/pre-compact-marker.py"
                _ = write_config_fixture(self.root / "config/compaction_marker.conf", "retention_hours=24\n")
                _ = subprocess.run([sys.executable, str(hook), "--family", "claude"],
                    input=json.dumps({"session_id": destination, "hook_event_name": "PreCompact"}),
                    text=True, capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS,
                    env={**os.environ, "HOME": str(self.root), "CONF_DIR": str(self.root / "config")})
                self.assertTrue(marker.is_file())
            elif proof.endswith(" marker"):
                marker.parent.mkdir(parents=True)
                if proof == "unreadable marker":
                    marker.mkdir()
                else:
                    started = _since + timedelta(seconds=-1 if proof == "old marker" else 1)
                    _ = marker.write_text(json.dumps({"session_id": str(uuid4()) if proof == "other marker" else destination,
                        "family": "claude", "started_at": started.isoformat()}))
            elif proof == "errors":
                rows += record("assistant", 2, message={"model": "<synthetic>"})
                rows += record("assistant", 3, message={"model": "opus"}, isApiErrorMessage=True)
                rows += record("assistant", 4, message={"model": ""})
                rows += record("assistant", 5)
            elif delay is None and proof not in ("no turn", "exit"):
                rows += record("assistant", 2, message={"model": "opus"})
            _ = path.write_text(rows)
            if proof == "early answer":
                self.assertTrue(moved.wait(TEST_HANG_GUARD_SECS))
                early, = saved_move_progress().members
                self.assertIs(early.resume_message, moves.MoveResumeMessage.PENDING)
                self.assertIn("send.py", early.resume_command)
            if registers_at is not None:
                self.assertTrue(saved_move_progress().active)
                self.assertEqual(ticks[-1], registers_at)  # The delivery thread has its own clock.
                return herdr.PromptSubmitted(_since)
            return herdr.PromptNotSubmitted("no receipt", state="unknown")

        with ExitStack() as stack:
            sources = self._scheduled_sources(stack, (identity,), [])
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", return_value=sources[identity]))
            _ = stack.enter_context(patch.object(stop_resume, "resume", new=resume))
            _ = stack.enter_context(patch.object(moves, "write_move_progress", new=publish))
            _ = stack.enter_context(patch.object(stop_resume, "_pane_command", return_value=["claude"]))
            _ = stack.enter_context(patch.object(pane_reader, "herdr_binary", return_value="fixture"))
            _ = stack.enter_context(patch.object(herdr.Herdr, "run_in_pane", new=run))
            _ = stack.enter_context(patch.object(herdr.Herdr, "run", side_effect=herdr_run))
            _ = stack.enter_context(patch.object(herdr.Herdr, "submit_opening_prompt", new=submit))
            if not proof.startswith("late"):
                _ = stack.enter_context(patch.object(stop_resume, "_resume_liveness", side_effect=[
                    live, sessions.SessionNotLive() if proof == "gone" else live]))
            _ = stack.enter_context(patch.object(sessions, "process_start", return_value="generation"))
            _ = stack.enter_context(patch.object(accounts, "session_started_at", return_value=datetime.now(timezone.utc)))
            _ = stack.enter_context(patch.object(account, "process_config_dir",
                side_effect=OSError("unreadable") if proof == "unreadable" else None,
                return_value=account.ConfiguredClaudeFolder(folder)))
            _ = stack.enter_context(patch.object(accounts, "claude_config_label",
                                                 return_value="claude4" if proof == "wrong" else "claude3"))
            if destination != identity:
                _ = stack.enter_context(patch.object(stop_resume, "_continue_account_copy", return_value=self.up(destination)))
            watch = stack.enter_context(patch.object(stop_resume, "_watch_resume"))
            push = stack.enter_context(patch.object(stop_resume, "_send_move_push", return_value=True))
            clock = ResumeClock()
            checks: list[float] = []
            ticks: list[float] = []
            check_turn = stop_resume.MoveTurn.answered_or_compacting

            def check_answer(turn: stop_resume.MoveTurn) -> bool:
                checks.append(clock.elapsed)
                if delay is not None and clock.elapsed >= delay:
                    with path.open("a") as stream:
                        _ = stream.write(json.dumps({"type": "assistant", "message": {"model": "opus"},
                            "timestamp": (turn.cursor.since + timedelta(seconds=delay)).isoformat()}) + "\n")
                return check_turn(turn)

            def advance(delay: float) -> None:
                clock.elapsed += delay
                ticks.append(clock.elapsed)

            if proof == "exit":
                same = stop_resume._same_process  # pyright: ignore[reportPrivateUsage]

                def same_process(pid: int, generation: str) -> bool:
                    return clock.elapsed < 12.5 if pid == 900 else same(pid, generation)

                _ = stack.enter_context(patch.object(stop_resume, "_same_process", side_effect=same_process))
                _ = stack.enter_context(patch.object(stop_resume, "_early_exit", return_value="Claude exited."))
            _ = stack.enter_context(patch.object(stop_resume.MoveTurn, "answered_or_compacting", new=check_answer))
            _ = stack.enter_context(patch.object(stop_resume, "monotonic", lambda: clock.elapsed))
            # The hook timeout in subprocess must use the real sleep.
            _ = stack.enter_context(patch.object(stop_resume, "time", Mock(wraps=time, sleep=advance)))
            _ = stack.enter_context(patch.object(stop_resume, "wait_for_native_session", return_value=identity,
                                                 side_effect=OSError("gone") if proof == "gone" else None))
            relay = stack.enter_context(patch.object(stop_resume, "_deliver_move_prompt", return_value=expected))
            errors = stack.enter_context(redirect_stderr(io.StringIO()))
            if proof.startswith("late"):
                from scripts.accounts import refusal_watch, unit_watchdog

                def complete() -> None:
                    _ = refusal_watch._complete_groups(  # pyright: ignore[reportPrivateUsage]
                        datetime.now(timezone.utc), dry_run=False, selected_groups={}, skipped=frozenset(),
                        state={"sessions": {}, "notices": {}}, refusals_of=lambda _: {}, stale_after=timedelta())

                unit = proof == "late timeout" or registers_at is not None
                if unit:
                    _ = cast(object, stack.enter_context(patch.dict(os.environ, {"AGENT_NOTES_DIR": str(self.root / "notes")})))
                    install_launch_accounts(self.root)
                    atomic_file.write_text_atomic(fixture_groups_file(self.root), json.dumps({"units": "claude3"}))
                    parent = fixture_member("showrunner", name="linus")
                    _ = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=identity,
                                       worktree=staff.PresentWorktree(remote.local_machine(), self.root))
                    _ = stack.enter_context(patch.object(unit_lookup, "every_labeled_session",
                                                         return_value=unit_lookup.LabeledProductions({})))
                pane_checks: list[float] = []
                reports: list[float] = []

                def registry(_identity: str, **_options: object) -> sessions.SessionNotLive | sessions.LiveSessionProcess:
                    if registers_at is not None and clock.elapsed >= registers_at:
                        return live
                    return sessions.SessionNotLive()

                def pane_info(*args: str, deadline: float) -> dict[str, object]:
                    self.assertEqual(args, ("pane", "process-info", "--pane", tab.pane_id))
                    self.assertEqual(deadline, command_seconds + 180)
                    pane_checks.append(clock.elapsed)
                    if clock.elapsed == 20:
                        current, = saved_move_progress().members
                        self.assertIsInstance(current.state, moves.MemberMoving)
                        assert isinstance(current.state, moves.MemberMoving)
                        self.assertTrue(current.state.stopped)
                        self.assertEqual([row["kind"] for row in moves.read_moves()], ["requested"])
                    if proof == "late unknown":
                        raise herdr_types.HerdrFailure("no pane evidence")
                    empty = proof in ("late", "late journal", "late concurrent") or proof == "late empty" and clock.elapsed >= 25
                    if proof == "late command":
                        empty = clock.elapsed < 26
                    pid = 1234 if empty else 900
                    return {"process_info": {"shell_pid": 1234, "foreground_process_group_id": pid,
                        "foreground_processes": [{"pid": pid, "name": "zsh" if empty else "claude"}]}}

                def tell(*_args: str, sender: str) -> str:
                    reports.append(clock.elapsed)
                    return sender

                _ = stack.enter_context(patch.object(sessions, "session_liveness", side_effect=registry))
                _ = stack.enter_context(patch.object(session_records, "session_liveness_at_process", return_value=live))
                _ = stack.enter_context(patch.object(herdr.Herdr, "result", side_effect=pane_info))
                limit = stack.enter_context(patch.object(limit_stops, "record"))
                watchdog = stack.enter_context(patch.object(unit_watchdog, "run", return_value=[]))
                notice = stack.enter_context(patch.object(showrunners, "tell", side_effect=tell))
                _ = stack.enter_context(patch.object(refusal_watch, "_eligible_groups", return_value={}))
                targets = stack.enter_context(patch.object(moves, "_live_claude_targets", return_value=set()))
                result, = stop_resume.move_sessions([identity], "claude3", why="fixture", requester="" if unit else "linus")
                if proof != "late command":
                    self.assertTrue(pane_checks, repr(result))
                if registers_at is not None:
                    self.assertEqual(result, self.up(identity))
                    self.assertEqual(pane_checks, [] if proof == "late command" else [20])
                    self.assertEqual([row["kind"] for row in moves.read_moves()], ["requested", "confirmed"])
                    self.assertEqual([opening.text for opening in attempts], [message])
                    member, = saved_move_progress().members
                    self.assertIsNone(member.late_resume)
                    self.assertIs(member.resume_message, expected)
                    self.assertEqual(member.step_times[moves.MoveStep.NATIVE_PROOF], registers_at)
                    self.assertEqual(member.step_times[moves.MoveStep.COMMAND_SUBMIT], command_seconds)
                    self.assertIn(moves.MoveStep.NATIVE_START, member.step_times)
                    relay.assert_not_called()
                    notice.assert_not_called()
                    watchdog.assert_not_called()
                    limit.assert_not_called()
                    return
                notice.assert_called_once()
                text = cast(str, notice.call_args.args[2])
                if proof == "late timeout":
                    self.assertEqual(reports, [180])
                    self.assertEqual(notice.call_args.args[0], "linus")
                    self.assertEqual(pane_checks, list(range(20, 180, 5)))
                    self.assertNotIn("failed", text)
                    self.assertNotIn("never started", text)
                    self.assertIn("Claude runs on claude3", text)
                    self.assertIn("did not register within 180 s", text)
                    self.assertIn("herdr --session agents pane read w1:p1 --source visible", text)
                    self.assertEqual(result, stop_resume.ResumePending(identity, "claude3", text))
                    saved_outcome = moves.read_moves()[-1]
                    assert saved_outcome["kind"] == "failed"
                    self.assertEqual(saved_outcome["reason"], text)
                    watchdog.assert_not_called()
                    limit.assert_not_called()
                else:
                    self.assertEqual(reports, [25 if proof == "late empty" else 20])
                    self.assertIn("resume on claude3 failed: never started", text)
                    limit.assert_called_once()
                    self.assertEqual(result, stop_resume.ResumePending(identity, "claude3", "never started"))
                request_row, failure = moves.read_moves()
                self.assertEqual(failure["kind"], "failed")
                failed, = saved_move_progress().members
                self.assertIsInstance(failed.state, moves.MemberMoveFailed)
                self.assertEqual(failed.late_resume, moves.LateResume(identity, request_row["move_id"], message))
                if proof == "late timeout":
                    assert isinstance(failed.state, moves.MemberMoveFailed)
                    self.assertEqual(failed.state.reason, text)
                    self.assertFalse(failed.state.stopped)
                for step in (moves.MoveStep.EXIT_TO_SUBMIT, moves.MoveStep.COMMAND_SUBMIT,
                             moves.MoveStep.TRANSCRIPT_OFFSETS, moves.MoveStep.PROGRESS_PUBLISH):
                    self.assertGreaterEqual(failed.step_times[step], 0)
                self.assertNotIn(moves.MoveStep.NATIVE_PROOF, failed.step_times)
                complete()
                relay.assert_not_called()
                target = moves.ClaudeMoveTarget(identity, folder)
                if proof == "late concurrent":
                    barrier = Barrier(2, timeout=5)

                    def prove(wanted: set[moves.ClaudeMoveTarget]) -> set[moves.ClaudeMoveTarget]:
                        _ = barrier.wait()
                        return wanted & {target}

                    targets.side_effect = prove
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        jobs = [pool.submit(complete) for _ in range(2)]
                        for job in jobs:
                            job.result()
                    targets.side_effect = None
                else:
                    targets.return_value = {target}
                    visible, = moves.read_move_progress()
                    self.assertEqual(visible.moved_count, 1)
                    relay.assert_not_called()
                    complete()
                complete()
                if proof == "late journal":
                    self.assertEqual([(row["move_id"], row["kind"]) for row in moves.read_moves()],
                                     [(request_row["move_id"], "requested"), (request_row["move_id"], "confirmed")])
                relay.assert_called_once_with(identity, message)
                saved = saved_move_progress()
                self.assertIs(saved.members[0].resume_message, expected)
                return
            if detached:
                request = stop_resume.DetachedMoveRequest(uuid4().hex, frozenset())
                moves.write_latest_request(identity, moves.LatestMoveRequest(request.request_id, "claude3"))
                result, = stop_resume.move_sessions([identity], "claude3", why="fixture", cause="auto", request=request)
            else:
                result, = stop_resume.move_sessions([identity], "claude3", why="fixture")
        if timeout or proof == "exit":
            watch.assert_not_called()
        else:
            watch.assert_called_once()
            self.assertEqual(watch.call_args.args[0], destination)
        if proof not in ("wrong", "gone", "unreadable", "early answer"):
            self.assertEqual(checks[0], 0)
            self.assertTrue(all(b - a >= 1 for a, b in zip(checks, checks[1:])))
            if timeout:
                self.assertAlmostEqual(ticks[-1], conf.read("shutdown").number("opening_prompt_seconds"))
            elif proof == "exit":
                self.assertGreaterEqual(ticks[-1], 12.5)
                self.assertLess(ticks[-1], 12.61)
            elif delay is not None:
                self.assertAlmostEqual(ticks[-1], delay)
            else:
                self.assertEqual(len(checks), 1)
        progress = saved_move_progress()
        member, = progress.members
        self.assertIs(member.resume_message, expected)
        if timeout or proof == "exit":
            assert isinstance(result, stop_resume.ResumePending), result
            self.assertEqual(result.reason, "Claude exited." if proof == "exit" else "Claude did not answer the resume message.")
            self.assertEqual(progress.moved_count, 0)
            assert isinstance(member.state, moves.MemberMoveFailed)
            self.assertTrue(member.state.turn_pending)
            self.assertIsInstance(moves.read_latest_request(identity), moves.LatestMoveRequest)
            push.assert_called_once()

            def check_alert(args: tuple[object, ...]) -> None:
                alert = args[0]
                assert isinstance(alert, RenderedPush)
                self.assertEqual(alert.values["title"], "Some sessions still need to move")

            check_alert(push.call_args.args)
        elif proof in ("target", "other message", "early answer", "compaction") or delay is not None:
            self.assertEqual(result, self.up(destination))
            self.assertEqual(progress.moved_count, 1)
            assert isinstance(member.state, moves.MemberMoved)
            self.assertEqual(member.state, moves.MemberMoved(member.state.ended, member.state.elapsed, target="claude3"))
            for step in (moves.MoveStep.PROMPT_RETIRE, moves.MoveStep.PANE_PROOF, moves.MoveStep.COMMAND_SUBMIT,
                         moves.MoveStep.NATIVE_PROOF, moves.MoveStep.NATIVE_START, moves.MoveStep.COUNT,
                         moves.MoveStep.ADMISSION_TO_STOP, moves.MoveStep.DELIVERY_LOCK_WAIT,
                         moves.MoveStep.DIRECTOR_RELEASE, moves.MoveStep.PROGRESS_LOCK_WAIT,
                         moves.MoveStep.PROGRESS_FILE_LOCK_WAIT, moves.MoveStep.PROGRESS_PUBLISH,
                         moves.MoveStep.TRANSCRIPT_OFFSETS, moves.MoveStep.EXIT_TO_SUBMIT):
                self.assertGreaterEqual(member.step_times[step], 0)
        else:
            self.assertIsInstance(member.state, moves.MemberMoveFailed)
            assert isinstance(member.state, moves.MemberMoveFailed)
            self.assertFalse(member.state.stopped)
            self.assertIn("stop_resume.py", member.state.reason)
            self.assertEqual(progress.moved_count, 0)
            if proof == "wrong":
                self.assertIsInstance(member.state, moves.MemberRetainedOnAccount)
                if detached:
                    self.assertIsInstance(moves.read_latest_request(identity), moves.NoLatestMoveRequest)
                    command = member.state.reason.split("Run again: ")[1]
                    with (patch.object(stop_resume, "_load_batch_modules"),
                          patch.object(stop_resume, "move_sessions", return_value=[self.up(identity)]) as retry):
                        self.assertEqual(stop_resume.main(shlex.split(command.removeprefix(moves.MOVE_COMMAND))), 0)
                    self.assertEqual(retry.call_args.args, ([identity], "claude3"))
                    self.assertTrue(retry.call_args.kwargs["user_command"])
            if proof == "unreadable":
                self.assertIn("live", member.state.reason)
        relay.assert_called_once_with(identity, message)
        self.assertEqual([opening.text for opening in attempts], [] if proof == "gone" else [message])
        if expected is moves.MoveResumeMessage.UNCONFIRMED:
            self.assertIn("send.py", member.resume_command)
            self.assertIn(identity, member.resume_command)
            self.assertIn(message, member.resume_command)
            self.assertIn(f"{identity}: resume message unconfirmed. Run {member.resume_command}", errors.getvalue())
        else:
            self.assertEqual(member.resume_command, "")

    def test_47_units_count_independently_of_source_exit_and_resume_message(self) -> None:
        self._check_47_units("by hand")

    def test_automatic_move_counts_and_sends_before_the_last_admission(self) -> None:
        self._check_47_units("auto")

    def _check_47_units(self, cause: moves.MoveCause) -> None:
        identities = tuple(str(uuid4()) for _ in range(47))
        held, prompting = identities[:2]
        signals: list[int] = []
        release_source, release_message = Event(), Event()
        moved_45, moved_46, message_pending = Event(), Event(), Event()
        progress_write = moves.write_move_progress

        def publish(record: moves.TrackedMove) -> None:
            progress_write(record)
            if record.progress.moved_count == 45:
                moved_45.set()
            if record.progress.moved_count == 46:
                moved_46.set()

        def prompt() -> moves.MoveResumeMessage:
            message_pending.set()
            self.assertTrue(release_message.wait(TEST_HANG_GUARD_SECS))
            return moves.MoveResumeMessage.SENT

        def resume(identity: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            up = self.up(identity, target)
            if identity == prompting:
                move = stop_resume._move_resume.get()  # pyright: ignore[reportPrivateUsage]
                assert isinstance(move, stop_resume.MoveResume) and move.attempt is not None
                move.attempt.launched = sessions.LiveSessionProcess(900, "new-generation")
                move.attempt.launch_pane = up.pane_id
                move.attempt.resume_command = "send.py --to fixture"
                move.attempt.opening = prompt
            return up

        def live(pid: int, generation: str) -> bool:
            if generation == "new-generation":
                return True
            if pid == 123 and pid in signals:
                self.assertTrue(release_source.wait(TEST_HANG_GUARD_SECS))
            return pid not in signals

        def running(identity: str, *_args: object, **_options: object) -> stop_resume.LiveMoveSource:
            if cause == "auto" and identity == identities[-1]:
                self.assertTrue(message_pending.wait(TEST_HANG_GUARD_SECS))
            return sources[identity]

        with ExitStack() as stack:
            sources = self._scheduled_sources(stack, identities, signals)
            _ = stack.enter_context(patch.object(stop_resume, "monotonic", return_value=100.0))
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", side_effect=running))
            _ = stack.enter_context(patch.object(stop_resume, "_same_process", new=live))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", new=resume))
            _ = stack.enter_context(patch.object(stop_resume, "_watch_resume"))
            _ = stack.enter_context(patch.object(moves, "write_move_progress", new=publish))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
            operation = uuid4().hex
            intent = moves.SelectedGroupMove("units", operation) if cause == "auto" else moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
            move = pool.submit(stop_resume.move_sessions, list(identities), "claude3", why="fixture",
                               cause=cause, intent=intent, operation=operation)
            try:
                self.assertTrue(message_pending.wait(TEST_HANG_GUARD_SECS))
                self.assertTrue(moved_45.wait(TEST_HANG_GUARD_SECS))
                progress, = moves.read_move_progress()
                self.assertEqual(progress.moved_count, 45)
                states = {row.member.reference: row for row in progress.members}
                self.assertIsInstance(states[held].state, moves.MemberMoving)
                self.assertIs(states[prompting].resume_message, moves.MoveResumeMessage.PENDING)
                self.assertIn("send.py", states[prompting].resume_command)
                release_source.set()
                self.assertTrue(moved_46.wait(TEST_HANG_GUARD_SECS))
                progress, = moves.read_move_progress()
                self.assertEqual(progress.moved_count, 46)
                row = next(row for row in progress.members if row.member.reference == prompting)
                self.assertIs(row.resume_message, moves.MoveResumeMessage.PENDING)
            finally:
                release_source.set()
                release_message.set()
            self.assertEqual(move.result(), [self.up(identity) for identity in identities])
        self.assertCountEqual(signals, range(123, 170))
        progress, = moves.read_move_progress()
        row = next(row for row in progress.members if row.member.reference == prompting)
        self.assertEqual(progress.moved_count, 47)
        self.assertIs(row.resume_message, moves.MoveResumeMessage.SENT)

    def test_two_hand_moves_signal_the_shared_unit_once_and_the_second_reports_the_target(self) -> None:
        identity = str(uuid4())
        signals: list[int] = []
        first_started, release_first, second_waiting, first_ended = Event(), Event(), Event(), Event()
        up = stop_resume.ClaudeUp(identity, "w1:p1", "claude3", start_state=ClaudeStartState.ALREADY_RUNNING)

        def resume(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            first_started.set()
            self.assertTrue(release_first.wait(TEST_HANG_GUARD_SECS))
            return self.up(session, target)

        def wait_for_row(_deadline: float) -> bool:
            second_waiting.set()
            self.assertTrue(first_ended.wait(TEST_HANG_GUARD_SECS))
            return True

        def move_first() -> list[stop_resume.MoveResult]:
            try:
                return stop_resume.move_sessions([identity], "claude3", why="fixture", user_command=True)
            finally:
                first_ended.set()

        def running(*_args: object, **_options: object) -> stop_resume.LiveMoveSource:
            return stop_resume.LiveMoveSource(up, 321, "destination") if first_ended.is_set() else source

        with ExitStack() as stack:
            source = self._scheduled_sources(stack, (identity,), signals)[identity]
            _ = stack.enter_context(patch.object(stop_resume, "monotonic", return_value=100.0))
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", side_effect=running))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", new=resume))
            _ = stack.enter_context(patch.object(stop_resume, "_await_row_operation", new=wait_for_row))
            _ = stack.enter_context(patch.object(stop_resume.MoveHolderWatch, "watch_locally"))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
            first = pool.submit(move_first)
            try:
                self.assertTrue(first_started.wait(TEST_HANG_GUARD_SECS))
                second = pool.submit(stop_resume.move_sessions, [identity], "claude3", why="fixture", user_command=True)
                self.assertTrue(second_waiting.wait(TEST_HANG_GUARD_SECS))
            finally:
                release_first.set()
            self.assertEqual(first.result(), [self.up(identity)])
            self.assertEqual(second.result(), [up])
        self.assertEqual(signals, [123])

    def test_move_progress_saves_member_step_times_before_resume(self) -> None:
        identity = str(uuid4())
        source = stop_resume.LiveMoveSource(self.up(identity, "claude1"), 123, "fixture")
        proved = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), source.started, {})
        stopped = False

        def signal_process(pid: int, number: int) -> None:
            nonlocal stopped
            self.assertEqual((pid, number), (source.pid, signal.SIGTERM))
            stopped = True

        def same_process(_pid: int, _started: str) -> bool:
            return not stopped

        def resume(session: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            batch, = moves.read_move_progress()
            row, = batch.members
            self.assertIn(moves.MoveStep.TRIGGER_TO_ADMISSION, batch.step_times)
            self.assertEqual(set(row.step_times), {
                moves.MoveStep.ROW_LOCK, moves.MoveStep.CLAIM, moves.MoveStep.SOURCE_READ,
                moves.MoveStep.FIRST_SIGNAL, moves.MoveStep.CONFIRMED_EXIT,
                moves.MoveStep.ADMISSION_TO_STOP, moves.MoveStep.DELIVERY_LOCK_WAIT,
                moves.MoveStep.DIRECTOR_RELEASE, moves.MoveStep.PROGRESS_LOCK_WAIT,
            })
            self.assertTrue(stopped)
            return self.up(session, target)

        with ExitStack() as stack:
            _ = stack.enter_context(patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW))
            _ = stack.enter_context(patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                accounts.NamedAccount("claude3", self.root / ".claude3"))))
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", return_value=source))
            _ = stack.enter_context(patch.object(stop_resume, "stop_target", return_value=identity))
            _ = stack.enter_context(patch.object(stop_resume, "_stop_backend", return_value="claude"))
            _ = stack.enter_context(patch.object(stop_resume, "_record_launches"))
            _ = stack.enter_context(patch.object(herdr, "read_conversation",
                return_value=herdr.LiveConversation("claude", (source.pid,))))
            _ = stack.enter_context(patch.object(pane_reader, "native_process", return_value=proved))
            _ = stack.enter_context(patch.object(herdr, "check_native_target", return_value=True))
            _ = stack.enter_context(patch.object(stop_resume, "_same_process", new=same_process))
            _ = stack.enter_context(patch.object(stop_resume, "_signal_process", new=signal_process))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", new=resume))
            self.assertEqual(stop_resume.move_sessions([identity], "claude3", why="fixture"), [self.up(identity)])

    def test_first_scheduled_signal_precedes_the_second_members_claim_and_source_read(self) -> None:
        first, second = str(uuid4()), str(uuid4())
        target = "claude3"
        operation = "a" * 32
        intent = moves.SelectedGroupMove("units", operation)
        sources = {identity: stop_resume.LiveMoveSource(self.up(identity, "claude1"), pid, "fixture")
                   for identity, pid in ((first, 123), (second, 124))}
        signals: list[int] = []
        prepared: list[str] = []
        progress_writes: list[tuple[type[object], ...]] = []
        write_progress = moves.write_move_progress

        def save_progress(record: moves.TrackedMove) -> None:
            progress_writes.append(tuple(type(member.state) for member in record.progress.members))
            write_progress(record)

        def source(identity: str, *_args: object, **_options: object) -> stop_resume.LiveMoveSource:
            prepared.append(identity)
            return sources[identity]

        def conversation(identity: str, *_args: object, **_options: object) -> herdr.LiveConversation:
            return herdr.LiveConversation("claude", (sources[identity].pid,))

        def native(pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
            identity = first if pid == 123 else second
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), sources[identity].started, {})

        def stop_target(identity: str, *, strict: bool = False) -> str:
            self.assertTrue(strict)
            return identity

        def same_process(pid: int, _started: str) -> bool:
            return pid not in signals

        def signal_process(pid: int, number: int) -> None:
            self.assertEqual(number, signal.SIGTERM)
            if pid == 123:
                self.assertIsInstance(moves.read_latest_request(second), moves.NoLatestMoveRequest)
                self.assertEqual(prepared, [first])
                self.assertIsInstance(staff.row_activity(moves.native_row_key(second)), staff.RowAvailable)
            signals.append(pid)

        def resume(identity: str, account: str, *_args: object) -> stop_resume.ClaudeUp:
            self.assertIn(sources[identity].pid, signals)
            return self.up(identity, account)

        log = self.root / "scheduled.log"
        with ExitStack() as stack:
            _ = stack.enter_context(patch.object(role_map, "is_role_map_host", return_value=True))
            _ = stack.enter_context(patch.object(accounts, "_check_group_admission"))
            _ = stack.enter_context(patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW))
            _ = stack.enter_context(patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                accounts.NamedAccount(target, self.root / ".claude3"))))
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", new=source))
            _ = stack.enter_context(patch.object(stop_resume, "stop_target", new=stop_target))
            _ = stack.enter_context(patch.object(stop_resume, "_stop_backend", return_value="claude"))
            _ = stack.enter_context(patch.object(stop_resume, "_record_launches"))
            _ = stack.enter_context(patch.object(herdr, "read_conversation", new=conversation))
            _ = stack.enter_context(patch.object(pane_reader, "native_process", new=native))
            _ = stack.enter_context(patch.object(herdr, "check_native_target", return_value=True))
            _ = stack.enter_context(patch.object(stop_resume, "_same_process", new=same_process))
            _ = stack.enter_context(patch.object(stop_resume, "_signal_process", new=signal_process))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", new=resume))
            _ = stack.enter_context(patch.object(stop_resume, "_load_batch_modules"))
            _ = stack.enter_context(patch.object(stop_resume, "notify_ready"))
            _ = stack.enter_context(patch.object(moves, "write_move_progress", new=save_progress))
            detach = stack.enter_context(patch.object(stop_resume, "_detach", return_value=log))
            with stop_resume.detached_moves():
                self.assertEqual(stop_resume.move_sessions([first, second], target, why="weekly limit", cause="auto",
                                                           intent=intent, operation=operation),
                                 [stop_resume.MoveHandedOff(first), stop_resume.MoveHandedOff(second)])
            self.assertEqual(prepared, [])
            self.assertEqual(signals, [])
            self.assertIsInstance(moves.read_latest_request(first), moves.NoLatestMoveRequest)
            arguments = cast(list[str], detach.call_args.args[0])
            self.assertEqual(stop_resume.main(["batch", "--log", str(log), *arguments[1:]]), 0, log.read_text())

        self.assertEqual(sorted(signals), [123, 124])
        batch = moves.read_tracked_move(operation).progress
        self.assertEqual(progress_writes.count((moves.MoveQueued, moves.MoveQueued)), 2)
        self.assertEqual([type(member.state) for member in batch.members], [moves.MemberMoved, moves.MemberMoved])
        for member in batch.members:
            times = member.step_times
            self.assertGreaterEqual(times[moves.MoveStep.SIGNAL_LOCK_WAIT], 0)
            self.assertGreaterEqual(times[moves.MoveStep.CLAIM_LOCK_WAIT], 0)
            self.assertLessEqual(times[moves.MoveStep.TRIGGER_TO_SIGNAL], times[moves.MoveStep.TRIGGER_TO_EXIT])

    def _scheduled_sources(self, stack: ExitStack, identities: tuple[str, ...], signals: list[int]
                           ) -> dict[str, stop_resume.LiveMoveSource]:
        sources = {identity: stop_resume.LiveMoveSource(self.up(identity, "claude1"), pid, "fixture")
                   for pid, identity in enumerate(identities, start=123)}

        def native(pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
            identity = identities[pid - 123]
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), sources[identity].started, {})

        def send_signal(pid: int, number: int) -> None:
            self.assertEqual(number, signal.SIGTERM)
            signals.append(pid)

        def stop_target(identity: str, *, strict: bool = False) -> str:
            self.assertTrue(strict)
            return identity

        def same_process(pid: int, _started: str) -> bool:
            return pid not in signals

        def conversation(identity: str, _kind: str) -> herdr.LiveConversation:
            return herdr.LiveConversation("claude", (sources[identity].pid,))

        _ = stack.enter_context(patch.object(role_map, "is_role_map_host", return_value=True))
        _ = stack.enter_context(patch.object(accounts, "_check_group_admission"))
        _ = stack.enter_context(patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
            accounts.NamedAccount("claude3", self.root / ".claude3"))))
        _ = stack.enter_context(patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW))
        _ = stack.enter_context(patch.object(stop_resume, "stop_target", new=stop_target))
        _ = stack.enter_context(patch.object(stop_resume, "_stop_backend", return_value="claude"))
        _ = stack.enter_context(patch.object(stop_resume, "_record_launches"))
        _ = stack.enter_context(patch.object(stop_resume, "_same_process", new=same_process))
        _ = stack.enter_context(patch.object(stop_resume, "_signal_process", new=send_signal))
        _ = stack.enter_context(patch.object(herdr, "read_conversation", new=conversation))
        _ = stack.enter_context(patch.object(pane_reader, "native_process", new=native))
        _ = stack.enter_context(patch.object(herdr, "check_native_target", return_value=True))
        return sources

    def test_later_scheduled_member_error_preserves_the_first_members_restart(self) -> None:
        for where in ("prepare", "start_stops"):
            with self.subTest(where=where), ExitStack() as stack:
                first, second = str(uuid4()), str(uuid4())
                operation = uuid4().hex
                signals: list[int] = []
                sources = self._scheduled_sources(stack, (first, second), signals)

                def source(identity: str, *_args: object, **_options: object) -> stop_resume.LiveMoveSource:
                    if where == "prepare" and identity == second:
                        self.assertEqual(signals, [123])
                        raise RuntimeError("fixture preparation failed")
                    return sources[identity]

                def launches(selected: list[str]) -> None:
                    if where == "start_stops" and selected == [second]:
                        self.assertEqual(signals, [123])
                        raise RuntimeError("fixture stop startup failed")

                _ = stack.enter_context(patch.object(stop_resume, "running_on_account", new=source))
                _ = stack.enter_context(patch.object(stop_resume, "_record_launches", new=launches))
                resume = stack.enter_context(patch.object(stop_resume, "_resume_move", return_value=self.up(first)))
                restarted, failed = stop_resume.move_sessions([first, second], "claude3", why="weekly limit",
                    cause="auto", intent=moves.SelectedGroupMove("units", operation), operation=operation)
                self.assertEqual(restarted, self.up(first))
                reason = "fixture preparation failed" if where == "prepare" else "fixture stop startup failed"
                self.assertEqual(failed, stop_resume.StopFailed(second, reason))
                self.assertEqual(signals, [123])
                resume.assert_called_once()
                self.assertEqual(resume.call_args.args[:2], (first, "claude3"))
                progress = moves.read_tracked_move(operation).progress
                self.assertEqual([type(member.state) for member in progress.members],
                                 [moves.MemberMoved, moves.MemberMoveFailed])

    def test_scheduled_move_rechecks_the_row_claim_after_preparation(self) -> None:
        first, second = str(uuid4()), str(uuid4())
        operation = uuid4().hex
        signals: list[int] = []
        with ExitStack() as stack:
            sources = self._scheduled_sources(stack, (first, second), signals)

            def source(identity: str, *_args: object, **_options: object) -> stop_resume.LiveMoveSource:
                if identity == second:
                    moves.write_latest_request(second, moves.LatestMoveRequest("new-request", "claude2"))
                return sources[identity]

            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", new=source))
            resume = stack.enter_context(patch.object(stop_resume, "_resume_move", return_value=self.up(first)))
            self.assertEqual(stop_resume.move_sessions([first, second], "claude3", why="weekly limit", cause="auto",
                intent=moves.SelectedGroupMove("units", operation), operation=operation),
                [self.up(first), moves.MoveSuperseded(second)])
        resume.assert_called_once()
        self.assertEqual(signals, [123])
        self.assertEqual(moves.read_latest_request(second), moves.LatestMoveRequest("new-request", "claude2"))

    def test_scheduled_stop_wait_allows_the_next_member_and_keeps_the_late_stop(self) -> None:
        first, second = str(uuid4()), str(uuid4())
        operation = uuid4().hex
        signals: list[int] = []
        second_prepared = Event()

        with ExitStack() as stack:
            sources = self._scheduled_sources(stack, (first, second), signals)

            def source(identity: str, *_args: object, **_options: object) -> stop_resume.LiveMoveSource:
                if identity == second:
                    second_prepared.set()
                return sources[identity]

            def conversation(identity: str, _kind: str) -> herdr.LiveConversation:
                if identity == first:
                    self.assertTrue(second_prepared.wait(TEST_HANG_GUARD_SECS))
                return herdr.LiveConversation("claude", (sources[identity].pid,))

            def resume(identity: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
                self.assertIn(sources[identity].pid, signals)
                return self.up(identity, target)

            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", new=source))
            _ = stack.enter_context(patch.object(herdr, "read_conversation", new=conversation))
            _ = stack.enter_context(patch.object(stop_resume, "_move_lookup_deadline", return_value=-1.0))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", new=resume))
            results = stop_resume.move_sessions([first, second], "claude3", why="weekly limit", cause="auto",
                intent=moves.SelectedGroupMove("units", operation), operation=operation)
        self.assertEqual(sorted(signals), [123, 124])
        self.assertEqual(results, [self.up(first), self.up(second)])
        progress = moves.read_tracked_move(operation).progress
        self.assertEqual([type(member.state) for member in progress.members], [moves.MemberMoved, moves.MemberMoved])

    def test_scheduled_member_keeps_its_stop_and_restart_after_an_error_after_submit(self) -> None:
        first, second = str(uuid4()), str(uuid4())
        operation = uuid4().hex
        signals: list[int] = []
        first_signal_or_exit = Event()
        # The holder watch creates its wake event before the first scheduled stop.
        events = iter((Event(), first_signal_or_exit))

        def make_event() -> Event:
            event = next(events, None)
            return Event() if event is None else event

        def resume(identity: str, target: str, *_args: object) -> stop_resume.ClaudeUp:
            progress = moves.read_tracked_move(operation).progress
            row = next(row for row in progress.members if row.member.reference == identity)
            if not isinstance(row.state, moves.MemberMoving):
                self.fail(f"expected a stop record for {identity}, found {row.state}")
            self.assertTrue(row.state.stopped)
            self.assertIn(sources[identity].pid, signals)
            return self.up(identity, target)

        with ExitStack() as stack:
            sources = self._scheduled_sources(stack, (first, second), signals)

            def source(identity: str, *_args: object, **_options: object) -> stop_resume.LiveMoveSource:
                return sources[identity]

            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", new=source))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", new=resume))
            _ = stack.enter_context(patch.object(stop_resume, "Event", new=make_event))
            wait = stack.enter_context(patch.object(first_signal_or_exit, "wait",
                side_effect=RuntimeError("fixture failed after submit")))
            results = stop_resume.move_sessions([first, second], "claude3", why="weekly limit", cause="auto",
                intent=moves.SelectedGroupMove("units", operation), operation=operation)
        wait.assert_called_once()
        self.assertEqual(sorted(signals), [123, 124])
        self.assertEqual(results, [self.up(first), self.up(second)])
        progress = moves.read_tracked_move(operation).progress
        self.assertEqual([type(member.state) for member in progress.members], [moves.MemberMoved, moves.MemberMoved])

    def test_failed_stop_keeps_elapsed_steps_without_confirming_exit(self) -> None:
        identity = str(uuid4())
        source = stop_resume.LiveMoveSource(self.up(identity, "claude1"), 123, "fixture")
        proved = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), source.started, {})
        elapsed = 0.0

        def clock() -> float:
            nonlocal elapsed
            elapsed += 0.001
            return elapsed

        def signal_process(pid: int, number: int) -> None:
            self.assertEqual((pid, number), (source.pid, signal.SIGTERM))

        with ExitStack() as stack:
            _ = stack.enter_context(patch.object(stop_resume, "monotonic", side_effect=clock))
            _ = stack.enter_context(patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW))
            _ = stack.enter_context(patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                accounts.NamedAccount("claude3", self.root / ".claude3"))))
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", return_value=source))
            _ = stack.enter_context(patch.object(stop_resume, "stop_target", return_value=identity))
            _ = stack.enter_context(patch.object(stop_resume, "_stop_backend", return_value="claude"))
            _ = stack.enter_context(patch.object(stop_resume, "_record_launches"))
            _ = stack.enter_context(patch.object(herdr, "read_conversation",
                return_value=herdr.LiveConversation("claude", (source.pid,))))
            _ = stack.enter_context(patch.object(pane_reader, "native_process", return_value=proved))
            _ = stack.enter_context(patch.object(herdr, "check_native_target", side_effect=[True, False]))
            _ = stack.enter_context(patch.object(stop_resume, "stop_grace_seconds", return_value=-1))
            _ = stack.enter_context(patch.object(limit_stops, "record"))
            _ = stack.enter_context(patch.object(stop_resume, "_same_process", return_value=True))
            _ = stack.enter_context(patch.object(stop_resume, "_signal_process", new=signal_process))
            resume = stack.enter_context(patch.object(stop_resume, "_resume_move"))
            result, = stop_resume.move_sessions([identity], "claude3", why="fixture")
        self.assertIsInstance(result, stop_resume.StopFailed)
        resume.assert_not_called()
        batch, = moves.read_move_progress()
        row, = batch.members
        self.assertIsInstance(row.state, moves.MemberMoveFailed)
        self.assertEqual(set(row.step_times), {
            moves.MoveStep.ROW_LOCK, moves.MoveStep.CLAIM, moves.MoveStep.SOURCE_READ, moves.MoveStep.FIRST_SIGNAL,
            moves.MoveStep.ADMISSION_TO_STOP, moves.MoveStep.DELIVERY_LOCK_WAIT, moves.MoveStep.PROGRESS_LOCK_WAIT,
        })
        self.assertGreater(row.step_times[moves.MoveStep.FIRST_SIGNAL], 0)

    def test_failed_member_write_does_not_stop_the_move_and_the_end_keeps_the_result(self) -> None:
        already = stop_resume.ClaudeUp("alpha", "w1:p1", "claude3", start_state=ClaudeStartState.ALREADY_RUNNING)
        publish = moves.write_move_progress

        def record(progress: moves.TrackedMove) -> None:
            if isinstance(progress.ended, moves.MoveNotEnded) and not progress.progress.active:
                raise OSError("fixture member write failed")
            publish(progress)

        with (patch.object(stop_resume, "_prepare_move", return_value=already),
              patch.object(moves, "write_move_progress", side_effect=record),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(stop_resume.move_sessions(["alpha"], "claude3", why="fixture"), [already])
        result, = moves.read_move_progress()
        self.assertIsInstance(result.members[0].state, moves.MemberAlreadyOnTarget)
        self.assertIsInstance(moves.read_tracked_move(result.batch_id).ended, datetime)
        self.assertEqual(errors.getvalue(), "shutdown: could not write move progress (OSError)\n")
        self.assertEqual(self.moved, [])

    def test_move_progress_records_the_missing_session_kind(self) -> None:
        identity = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        missing = stop_resume.SessionNotFound(identity)
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": identity, "CODEX_THREAD_ID": ""}),
              patch.object(stop_resume, "_prepare_move", return_value=missing)):
            self.assertEqual(stop_resume.move_sessions([identity], "claude3", why="fixture"), [missing])
        batch, = moves.read_move_progress()
        member, = batch.members
        self.assertEqual(member.member, moves.MoveMember(identity, "unnamed session"))
        self.assertEqual(batch.initiator, moves.HandMoveSession("unnamed"))
        data = (moves.store_file().parent / "move-progress" / f"{batch.batch_id}.json").read_text()
        self.assertIn('"name": "unnamed session"', data)
        self.assertIn('"session": "unnamed"', data)
        failure = member.state
        assert isinstance(failure, moves.MemberMoveFailed)
        self.assertEqual(failure.reason, "No saved session was found.")
        self.assertIs(failure.failure_kind, moves.MoveFailureKind.NO_SAVED_SESSION)

    def test_group_refusal_records_the_group_name(self) -> None:
        stop_resume.record_refused_hand_move("units", "claude3", "Fixture target refused.",
                                             moves.FollowGroupAccount("units"), request_only=True)
        batch, = moves.read_move_progress()
        member, = batch.members
        self.assertEqual(member.member, moves.MoveMember("units", "units"))
        self.assertIs(member.kind, moves.MoveMemberKind.REQUEST)

    def test_move_without_a_member_lookup_keeps_the_diagnostic(self) -> None:
        identity = "c278a59b-8f28-4b73-9e28-32dbfca17648"
        reason = "Fixture staff record unavailable."
        with patch.object(staff, "initial_snapshot", side_effect=OSError(reason)):
            self.assertEqual(stop_resume.move_sessions([identity], "claude3", why="fixture"),
                             [stop_resume.StopFailed(identity, reason)])
        batch, = moves.read_move_progress()
        member, = batch.members
        self.assertEqual(member.member, moves.MoveMember(identity, "unnamed session"))
        assert isinstance(member.state, moves.MemberMoveFailed)
        self.assertEqual(member.state.reason, reason)

    def test_failed_resume_cleanup_does_not_report_the_member_as_stopped(self) -> None:
        reason = "Fixture cleanup failed for fixture@example.invalid."
        with (patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                  accounts.NamedAccount("claude3", self.root / ".claude3"))),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning("alpha")),
              patch.object(stop_resume, "_resume_move", side_effect=OSError(reason))):
            result, = stop_resume.move_sessions(["alpha"], "claude3", why="fixture")
        self.assertEqual(result, stop_resume.ResumePending("alpha", "claude3", reason))
        batch, = moves.read_move_progress()
        state = batch.members[0].state
        assert isinstance(state, moves.MemberMoveFailed)
        self.assertFalse(state.stopped)
        self.assertEqual(state.reason, "Fixture cleanup failed for [account identity].")

    def test_move_progress_survives_a_detached_batch_handoff(self) -> None:
        log = self.root / "child.log"

        def prepare(row: stop_resume.LockedMoveRow, target: str, record: staff.StaffSnapshot, *,
                    check_presence: bool) -> object:
            return (self.up("alpha", target) if row.session == "alpha"
                    else REAL_PREPARE_MOVE(row, target, record, check_presence=check_presence))

        publish = moves.write_move_progress
        attempts: list[moves.TrackedMove] = []
        adopted = moves.ClaimOwner(31, "child")

        def write(record: moves.TrackedMove) -> None:
            attempts.append(record)
            if record.owner == adopted and sum(item.owner == adopted for item in attempts) == 1:
                raise OSError("fixture adoption failed")
            publish(record)

        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "beta", "CODEX_THREAD_ID": ""}),
              patch.object(stop_resume, "_prepare_move", new=prepare),
              patch.object(stop_resume, "_record_launches"),
              patch.object(moves, "write_move_progress", side_effect=write),
              patch.object(stop_resume, "_detach", return_value=log) as detach):
            self.assertEqual(stop_resume.move_sessions(["beta", "alpha"], "claude3", why="fixture", user_command=True),
                             [stop_resume.MoveHandedOff("beta"), self.up("alpha")])
            original, = moves.read_move_progress()
            self.assertEqual(original.initiator, moves.HandMoveSession("unnamed"))
            self.assertIsInstance(original.members[0].state, moves.MoveQueued)
            self.assertIsInstance(original.members[1].state, moves.MemberMoved)
            arguments = cast(list[str], detach.call_args.args[0])
            self.assertIsInstance(moves.read_tracked_move(original.batch_id).ended, moves.MoveNotEnded)
            with (patch.object(stop_resume, "_own_claim_owner", return_value=adopted),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), *arguments[1:]]), 0)
            self.assertEqual(errors.getvalue(), "shutdown: could not write move progress (OSError)\n")
            self.assertEqual(moves.read_tracked_move(original.batch_id).owner, adopted)
        continued, = moves.read_move_progress()
        self.assertEqual(continued.initiator, original.initiator)
        self.assertEqual(continued.started, original.started)
        self.assertEqual(continued.members[1], original.members[1])
        self.assertEqual(continued.members[0].member, original.members[0].member)
        self.assertIsInstance(continued.members[0].state, moves.MemberMoved)

    def verify_call(self, session: str = "alpha", *, pid: int = 4242, start: str = "123") -> None:
        record = step_record.StepRecord("v20261116T225500-4242-1", pid, start, Path("/w"), "build",
            step_record.NamedPackage("hana"), step_record.NatedevOnly("local"),
            step_record.StepState.ON_NATEDEV, "2026-11-16T22:55:00+00:00")
        step_record.write(record)
        process = self.root / "proc" / str(pid)
        process.mkdir(parents=True, exist_ok=True)
        _ = (process / "stat").write_text(f"{pid} (bash) S 1 " + "0 " * 17 + start + "\n")
        _ = (process / "environ").write_bytes(f"CLAUDE_CODE_SESSION_ID={session}\0".encode())

    def join_before_cleanup(self, worker: Thread) -> None:
        """The thread ends while HOME is the fixture; a late write never reaches the live move files."""
        self.addCleanup(lambda: worker.join() if worker.ident is not None else None)

    def hold_row(self, session: str = "alpha") -> ExitStack:
        holder = ExitStack()
        self.addCleanup(holder.close)
        _ = holder.enter_context(staff.session_operation(session, native_key=moves.native_row_key(session)))
        return holder

    holder_channel: ClassVar[socket.socket]

    @classmethod
    def holder_server(cls, checkout: Path, env: dict[str, str]) -> socket.socket:
        if not hasattr(cls, "holder_channel"):
            channel, server = socket.socketpair(type=socket.SOCK_SEQPACKET)
            with server:
                _ = cls.enterClassContext(subprocess.Popen(
                    [sys.executable, "-c", HOLDER_SERVER, HOLDER_CODE], cwd=checkout, env=env, stdin=server.fileno()))
            channel.settimeout(5)
            cls.holder_channel = cls.enterClassContext(channel)
            cls.addClassCleanup(delattr, cls, "holder_channel")
        return cls.holder_channel

    @contextmanager
    def hung_operation(self, command: str, *, row: str = "alpha",
                       ignore_term: bool = False, cold: bool = False) -> Generator[Holder]:
        checkout = Path(__file__).resolve().parents[2]
        env = dict(os.environ)
        env.update(SHUTDOWN_STATE_DIR=str(self.root / "shutdown"), VERIFY_PROC_ROOT="/proc")
        slot = self.root / "rows" / f"{moves.native_row_key('alpha')}.lock"
        argument = str(slot) if command in ("rb", "a+b") else "ignore" if ignore_term else ""
        with ExitStack() as stack:
            child: Holder
            if cold or command not in ("resume", "restart"):
                child = stack.enter_context(subprocess.Popen([sys.executable, "-c", HOLDER_CODE, command, row, argument],
                                           cwd=checkout, env=env, stdout=subprocess.PIPE, text=True))
            else:
                channel = self.holder_server(checkout, env)
                source, output = os.pipe()
                stream = stack.enter_context(os.fdopen(source))
                with os.fdopen(output, "w"):
                    request = ["start", ["-c", command, row, argument], env, str(checkout)]
                    _ = socket.send_fds(channel, [json.dumps(request).encode()], [output])
                child = ForkedHolder(channel, int(channel.recv(64)), stream)
            try:
                assert child.stdout is not None
                ready, _, _ = select.select([child.stdout], [], [], 5)
                self.assertTrue(ready, "the fixture command did not start")
                self.assertEqual(child.stdout.readline(), "ready\n")
                def fixture_process(pid: int) -> bool:
                    return pid == child.pid

                with patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": env["SHUTDOWN_STATE_DIR"]}):
                    # The fixture owns the child. A real move runs in a separate process.
                    with patch.object(lock_holder, "_outside_move", new=fixture_process):
                        yield child
            finally:
                if child.poll() is None:
                    child.kill()
                _ = child.wait(timeout=5)

    def move_at_the_limit(self, reference: str = "alpha", *, source_account: str = "") -> stop_resume.MoveResult:
        result, = self.moves_at_the_limit(reference, source_account=source_account)
        return result

    def moves_at_the_limit(self, *references: str, source_account: str = "",
                           grace_seconds: float = 0.2, stuck_seconds: float = 0.01,
                           by_hand: bool = True) -> list[stop_resume.MoveResult]:
        clock = [0.0]
        number = conf.ConfigRead.number
        text = conf.ConfigRead.text

        def value(settings: conf.ConfigRead, key: str) -> float:
            return stuck_seconds if key == "move.stuck_seconds" else number(settings, key)

        def text_value(settings: conf.ConfigRead, key: str, *, recover_invalid: bool = True) -> str:
            return f"{grace_seconds:g}" if key == "kill_grace_seconds" else text(settings, key, recover_invalid=recover_invalid)

        def advance(seconds: float) -> None:
            clock[0] += seconds

        with (patch.object(conf.ConfigRead, "number", new=value),
              patch.object(conf.ConfigRead, "text", new=text_value),
              patch.object(stop_resume, "monotonic", side_effect=lambda: clock[0]),
              patch.object(time, "sleep", side_effect=advance)):
            return stop_resume.move_sessions(list(references), "claude3", why="by hand" if by_hand else "weekly limit",
                                             user_command=by_hand, cause="by hand" if by_hand else "refusal",
                                             source_accounts=dict.fromkeys(references, source_account))

    def group_holder(self, child: Holder, age: int) -> moves.TrackedMove:
        start = process_start.process_start(child.pid)
        assert isinstance(start, process_start.Started)
        now = datetime.now(timezone.utc)
        began = now - timedelta(minutes=3)
        rows = tuple(moves.MoveMemberProgress(moves.MoveMember(name, name),
                     moves.MemberMoving(began, "claude5", stopped=True),
                     resume_message=moves.MoveResumeMessage.PENDING,
                     resume_command=stop_resume._resume_send_command(  # pyright: ignore[reportPrivateUsage]
                         str(UUID(int=index)), "resume " + name))
                     for index, name in enumerate(("alpha", "beta"), 1))
        progress = moves.MoveProgress(uuid4().hex, "units", "claude5", "claude6 at 1%",
                                      moves.MoveInitiator.AUTOMATIC, began, rows, cause="auto",
                                      selection_id=uuid4().hex, stop_allowed=True)
        record = moves.TrackedMove(progress, moves.ClaimOwner(child.pid, start.start), now - timedelta(seconds=age))
        moves.write_move_progress(record)
        return record

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_row_deadline_spares_a_group_mover_with_recent_progress(self) -> None:
        with self.hung_operation("batch") as child:
            record = self.group_holder(child, age=5)
            result, = self.moves_at_the_limit("alpha", stuck_seconds=60, by_hand=False)
            self.assertIsInstance(result, moves.MoveWaitingForRow)
            self.assertIsNone(child.poll())
            self.assertEqual(moves.read_tracked_move(record.progress.batch_id), record)

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_takeover_records_the_stopped_member_outside_the_new_batch(self) -> None:
        with (self.hung_operation("batch") as child,
              patch.object(stop_resume, "_deliver_move_prompt", return_value=moves.MoveResumeMessage.SENT) as relay):
            record = self.group_holder(child, age=90)
            self.assertEqual(self.moves_at_the_limit("alpha", stuck_seconds=60, by_hand=False), [self.up("alpha")])
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(relay.call_count, 2)
            moves.record_ended_moves(record.owner, relay)
            self.assertEqual(relay.call_args_list, [call(str(UUID(int=1)), "resume alpha"),
                                                    call(str(UUID(int=2)), "resume beta")])
        saved = moves.read_tracked_move(record.progress.batch_id)
        self.assertIsInstance(saved.ended, datetime)
        _, other = saved.progress.members
        self.assertEqual(other.member.reference, "beta")
        assert isinstance(other.state, moves.MemberMoveFailed)
        self.assertTrue(other.state.stopped)
        self.assertEqual(other.state.failure_kind, moves.MoveFailureKind.MOVE_ENDED)
        self.assertEqual(other.resume_message, moves.MoveResumeMessage.SENT)
        self.assertEqual(other.resume_command, "")

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_hand_move_keeps_priority_over_recent_group_progress(self) -> None:
        with (self.hung_operation("batch") as child,
              patch.object(stop_resume, "_deliver_move_prompt", return_value=moves.MoveResumeMessage.SENT),
              patch.object(moves, "signal_stalled_holder", side_effect=AssertionError("automatic check"))):
            _ = self.group_holder(child, age=5)
            self.assertEqual(self.moves_at_the_limit("alpha", stuck_seconds=60), [self.up("alpha")])
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)

    def test_a_group_move_hands_off_the_codex_session_that_calls_it(self) -> None:
        identity = str(uuid4())
        operation = uuid4().hex
        signals: list[int] = []
        with ExitStack() as stack:
            sources = self._scheduled_sources(stack, (identity,), signals)
            parent = fixture_member("showrunner", name="linus")
            _ = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=identity,
                               worktree=staff.PresentWorktree(remote.local_machine(), self.root))
            _ = cast(object, stack.enter_context(patch.dict(os.environ, {
                "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": identity})))
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", return_value=sources[identity]))
            detach = stack.enter_context(patch.object(stop_resume, "_detach"))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", return_value=self.up(identity)))
            result = stop_resume.move_sessions([identity], "claude3", why="weekly limit", cause="auto",
                                               intent=moves.SelectedGroupMove("units", operation, operation))
        self.assertEqual(result, [stop_resume.MoveHandedOff(identity)])
        self.assertEqual(signals, [])
        detach.assert_called_once()

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_scheduled_move_ends_the_proved_holder_at_the_limit_then_moves_the_row(self) -> None:
        identity = str(uuid4())
        operation = uuid4().hex
        signals: list[int] = []
        _ = write_config_fixture(self.root / "config/shutdown.conf",
                                 "kill_grace_seconds=5\nupkeep_row_wait_seconds=5\n")
        _ = write_config_fixture(self.root / "config/accounts.conf", "move.stuck_seconds=0.01\n")
        with self.hung_operation("resume", row=identity) as child, ExitStack() as stack:
            sources = self._scheduled_sources(stack, (identity,), signals)
            _ = stack.enter_context(patch.object(stop_resume, "running_on_account", return_value=sources[identity]))
            _ = stack.enter_context(patch.object(stop_resume, "_resume_move", return_value=self.up(identity)))
            _ = stack.enter_context(patch.object(stop_resume, "_run_moves", side_effect=AssertionError("hand path")))
            limit = stack.enter_context(patch.object(limit_stops, "record"))
            result, = stop_resume.move_sessions([identity], "claude3", why="weekly limit", cause="auto",
                                                intent=moves.SelectedGroupMove("units", operation, operation))
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(result, self.up(identity))
            self.assertEqual(signals, [123])
            limit.assert_called_once()
            self.assertEqual(limit.call_args.args[:2], (limit_stops.ConfigLimit("accounts", "move.stuck_seconds"),
                                                        conf.read("accounts").number("move.stuck_seconds")))
            record = moves.read_tracked_move(operation)
            self.assertIsInstance(record.ended, datetime)
            self.assertEqual(record.progress.moved_count, 1)
            self.assertTrue(record.progress.members[0].waited_for)

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_ends_a_proved_slot_holder_and_moves_the_row(self) -> None:
        with (self.hung_operation("resume") as child, redirect_stdout(io.StringIO()) as output,
              patch.object(limit_stops, "record") as stop):
            self.assertEqual(self.move_at_the_limit(), self.up("alpha"))
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
        self.assertEqual(self.moved, [["alpha"]])
        self.assertEqual(output.getvalue(), f"alpha: ended a hung resume (pid {child.pid}) after 0.01 s "
                         + "and moved it to claude3\n")
        stop.assert_called_once_with(limit_stops.ConfigLimit("accounts", "move.stuck_seconds"), 0.01,
                                     f"account move ended a hung resume (pid {child.pid}) that held alpha")

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_records_an_unknown_holder_as_a_task(self) -> None:
        with self.hung_operation("fixture-task") as child, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.move_at_the_limit(), self.up("alpha"))
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
        self.assertIn("ended a hung task", output.getvalue())
        batch, = moves.read_move_progress()
        state = batch.members[0].state
        assert isinstance(state, moves.MemberMoved)
        self.assertEqual(state.recovered_holder, "task")

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_uses_the_kernel_lock_when_the_holder_record_is_stale(self) -> None:
        with (self.hung_operation("resume", cold=True) as child, self.hung_operation("a+b") as waiter,
              self.hung_operation("rb") as reader):
            slot = self.root / "rows" / f"{moves.native_row_key('alpha')}.lock"
            _ = slot.write_text(json.dumps({"pid": 2147483647, "start": "gone", "command": "restart"}))

            def fixture_process(pid: int) -> bool:
                return pid in (child.pid, waiter.pid, reader.pid)

            with patch.object(lock_holder, "_outside_move", new=fixture_process):
                self.assertEqual(self.move_at_the_limit(), self.up("alpha"))
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            self.assertIsNone(waiter.poll())
            self.assertIsNone(reader.poll())
        self.assertEqual(self.moved, [["alpha"]])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_leaves_a_holder_with_a_wrong_record_start(self) -> None:
        with self.hung_operation("resume") as child:
            path = self.root / "rows" / f"{moves.native_row_key('alpha')}.lock"
            _ = path.write_text(json.dumps({"pid": child.pid, "start": "wrong start", "command": "resume alpha"}))
            with patch.object(signal, "pidfd_send_signal", side_effect=AssertionError("unexpected signal")):
                result = self.move_at_the_limit()
            self.assertIsNone(child.poll())
        assert isinstance(result, moves.MoveWaitingForRow)
        self.assertIn(f"pid {child.pid}: resume alpha", result.reason)
        self.assertEqual(result.command, moves.batch_move_command("alpha", "claude3", user_command=True))
        self.assertEqual(self.moved, [])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_reports_a_holder_that_stays_live_after_kill(self) -> None:
        sent: list[int] = []

        def signal_fixture(_descriptor: int, number: int) -> None:
            sent.append(number)

        with (self.hung_operation("start", ignore_term=True) as child,
              patch.object(signal, "pidfd_send_signal", new=signal_fixture)):
            result = self.move_at_the_limit()
            self.assertIsNone(child.poll())
        assert isinstance(result, moves.MoveWaitingForRow)
        self.assertIn(f"pid {child.pid}:", result.reason)
        self.assertEqual(result.command, moves.batch_move_command("alpha", "claude3", user_command=True))
        self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(self.moved, [])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_ends_a_restart_and_forgets_only_its_row(self) -> None:
        row = self.restart_row()
        up = self.up(row.current_session)
        forget_moved = shutdown_record.forget_moved

        def confirm(*_args: object) -> stop_resume.ClaudeUp:
            self.assertEqual(shutdown_record.read(), [row.id, "another-row"])
            return up

        def record_outcome(*_args: object) -> None:
            self.assertEqual(shutdown_record.read(), ["another-row"])

        def forget_under_lock(row_id: str) -> None:
            path = self.root / "rows" / f"{row.id}.lock"
            with path.open("rb") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            forget_moved(row_id)

        for already_on_target in (False, True):
            source = (stop_resume.LiveMoveSource(up, 123, "fixture") if already_on_target
                      else stop_resume.StoppedMoveSource())
            with (self.subTest(already_on_target=already_on_target), self.hung_operation("restart") as child,
                  redirect_stdout(io.StringIO()) as output,
                  patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
                  patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                      accounts.NamedAccount("claude3", self.root / ".claude3"))),
                  patch.object(stop_resume, "_read_move_source", return_value=source),
                  patch.object(member_account, "repair_home", side_effect=confirm) as repair,
                  patch.object(stop_resume, "_record_launches"),
                  patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(row.current_session)) as stop,
                  patch.object(stop_resume, "_resume_move", side_effect=confirm) as resume,
                  patch.object(shutdown_record, "forget_moved", side_effect=forget_under_lock) as forget,
                  patch.object(stop_resume, "_record_move_outcome", new=record_outcome)):
                shutdown_record.save([row.id, "another-row"])
                self.assertEqual(self.move_at_the_limit(row.id), up)
                self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
                self.assertEqual(shutdown_record.read(), ["another-row"])
            forget.assert_called_once_with(row.id)
            if already_on_target:
                repair.assert_called_once()
                resume.assert_not_called()
                stop.assert_not_called()
            else:
                resume.assert_called_once()
            self.assertEqual(output.getvalue(), f"{row.name}: ended a hung restart (pid {child.pid}) after 0.01 s "
                             + "and moved it to claude3. Restart left 1 rows. Run ~/.claude/scripts/lib/py "
                             + "~/.claude/scripts/agents/shutdown.py restart to finish them\n")

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_preserves_a_restart_of_a_different_row(self) -> None:
        row = self.restart_row()
        with (self.hung_operation("restart", row="beta", cold=True) as child,
              patch.object(signal, "pidfd_send_signal") as send):
            shutdown_record.save([row.id, "beta"])
            result = self.move_at_the_limit(row.id)
            self.assertIsNone(child.poll())
            self.assertEqual(shutdown_record.read(), [row.id, "beta"])
        send.assert_not_called()
        self.assertIsInstance(result, moves.MoveWaitingForRow)
        self.assertEqual(self.moved, [])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_needs_a_current_restart_claim_or_a_recorded_slot_holder(self) -> None:
        row = self.restart_row()
        for operation in ("restart-released", "restart-slot"):
            with (self.subTest(operation=operation), self.hung_operation(operation) as child,
                  patch.object(signal, "pidfd_send_signal") as send):
                shutdown_record.save([row.id])
                if operation == "restart-slot":
                    (shutdown_record.record_path().with_suffix(".holders") / str(child.pid)).unlink()
                self.assertIsInstance(self.move_at_the_limit(row.id), moves.MoveWaitingForRow)
                self.assertIsNone(child.poll())
                send.assert_not_called()

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_keeps_the_restart_row_when_the_target_refuses(self) -> None:
        row = self.restart_row()
        with (self.hung_operation("restart") as child,
              patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveRefused("fixture refused"))):
            shutdown_record.save([row.id, "another-row"])
            result = self.move_at_the_limit(row.id)
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(shutdown_record.read(), [row.id, "another-row"])
        assert isinstance(result, stop_resume.StopFailed)
        self.assertIn("fixture refused", result.reason)

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_reports_pending_cleanup_after_restart_recovery(self) -> None:
        row = self.restart_row()
        up = self.up(row.current_session)
        with (self.hung_operation("restart") as child, redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as errors,
              patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                  accounts.NamedAccount("claude3", self.root / ".claude3"))),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(row.current_session)),
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(shutdown_record, "forget_moved", side_effect=shutdown_record.RecordBusy("fixture busy"))):
            shutdown_record.save([row.id, "another-row"])
            self.assertEqual(self.move_at_the_limit(row.id, source_account="claude1"), up)
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(shutdown_record.read(), [row.id, "another-row"])
            self.assertEqual(errors.getvalue(), f"{row.name}: could not remove the row from "
                             + f"{shutdown_record.record_path()}: fixture busy\n")
        self.assertEqual(output.getvalue(), f"{row.name}: ended a hung restart (pid {child.pid}) after 0.01 s "
                         + "and moved it to claude3\n")

    def test_an_ordinary_move_leaves_the_restart_record_alone(self) -> None:
        row = self.restart_row()
        up = self.up(row.current_session)
        with (patch.object(stop_resume, "_move_now", new=REAL_MOVE_NOW),
              patch.object(accounts, "check_move_target", return_value=accounts.MoveTargetReady(
                  accounts.NamedAccount("claude3", self.root / ".claude3"))),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning(row.current_session)),
              patch.object(stop_resume, "_resume_move", return_value=up),
              patch.object(shutdown_record, "forget_moved") as forget):
            for user_command in (False, True):
                with self.subTest(user_command=user_command):
                    shutdown_record.save([row.id])
                    self.assertEqual(stop_resume.move_sessions([row.id], "claude3", why="fixture",
                                                               user_command=user_command), [up])
                    self.assertEqual(shutdown_record.read(), [row.id])
            forget.assert_not_called()

    def test_holder_record_errors_do_not_change_the_restart_result(self) -> None:
        real_unlink = Path.unlink

        def unlink_holder(path: Path, *, missing_ok: bool = False) -> None:
            if path.parent.name == "restart.holders" and path.name == str(os.getpid()):
                raise OSError("fixture cleanup")
            real_unlink(path, missing_ok=missing_ok)

        for publishing in (True, False):
            with (self.subTest(publishing=publishing), redirect_stderr(io.StringIO()) as output,
                  patch.object(restart, "_restart", return_value=17) as action):
                error = "fixture write" if publishing else "fixture cleanup"
                failure = (patch.object(shutdown_record, "write_text_atomic", side_effect=OSError(error))
                           if publishing else patch.object(Path, "unlink", new=unlink_holder))
                with failure:
                    self.assertEqual(restart.restart(), 17)
                action.assert_called_once()
                self.assertEqual(output.getvalue(), f"restart: holder record anomaly: {error}\n")

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_hand_move_ends_both_holders_before_a_slow_first_start(self) -> None:
        with self.hung_operation("resume") as first, self.hung_operation("resume", row="beta") as second:
            sent: list[int] = []
            real_send = signal.pidfd_send_signal

            def outside_move(pid: int) -> bool:
                return pid in (first.pid, second.pid)

            def send(descriptor: int, sig: int) -> None:
                sent.append(sig)
                real_send(descriptor, sig)

            def start(selected: list[str], target: str, **_options: object) -> list[stop_resume.MoveResult]:
                if not self.moved:
                    self.assertEqual(sent, [signal.SIGTERM, signal.SIGTERM])
                    child = first if selected == ["alpha"] else second
                    self.assertEqual(child.poll(), -signal.SIGTERM)
                    time.sleep(2)
                self.moved.append(selected)
                return [self.up(name, target) for name in selected]

            with (patch.object(lock_holder, "_outside_move", new=outside_move),
                  patch.object(signal, "pidfd_send_signal", new=send),
                  patch.object(stop_resume, "_move_now", side_effect=start)):
                self.assertEqual(self.moves_at_the_limit("alpha", "beta"), [self.up("alpha"), self.up("beta")])
            self.assertEqual(first.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(second.wait(timeout=5), -signal.SIGTERM)
        self.assertCountEqual(self.moved, [["alpha"], ["beta"]])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_deadline_sends_both_terms_during_a_free_rows_start(self) -> None:
        from threading import Event

        number = conf.ConfigRead.number
        text = conf.ConfigRead.text
        sent: list[int] = []
        escalated = Event()
        starting = Event()
        real_send = signal.pidfd_send_signal
        real_at_deadline = stop_resume.MoveHolderWatch.at_deadline

        def seconds(settings: conf.ConfigRead, key: str) -> float:
            return 0.5 if key == "move.stuck_seconds" else number(settings, key)

        def grace(settings: conf.ConfigRead, key: str, *, recover_invalid: bool = True) -> str:
            return "0.2" if key == "kill_grace_seconds" else text(settings, key, recover_invalid=recover_invalid)

        def at_deadline(watch: stop_resume.MoveHolderWatch, deadline: float) -> None:
            # Enter the slow step before the fixture tests signals during that step.
            self.assertTrue(starting.wait(HOLDER_END_WAIT_SECONDS))
            real_at_deadline(watch, deadline)

        def send(descriptor: int, sig: int) -> None:
            self.assertTrue(starting.is_set())
            sent.append(sig)
            real_send(descriptor, sig)
            if sig == signal.SIGKILL:
                escalated.set()

        def prepare(row: stop_resume.LockedMoveRow, target: str, record: staff.StaffSnapshot, *,
                    check_presence: bool) -> object:
            if row.session == "free" and slow_step == "prepare":
                starting.set()
                self.assertTrue(escalated.wait(HOLDER_END_WAIT_SECONDS))
            return REAL_PREPARE_MOVE(row, target, record, check_presence=check_presence)

        def start(selected: list[str], target: str, **_options: object) -> list[stop_resume.MoveResult]:
            if selected == ["free"] and slow_step == "start":
                starting.set()
                self.assertTrue(escalated.wait(HOLDER_END_WAIT_SECONDS))
            self.moved.append(selected)
            return [self.up(name, target) for name in selected]

        for slow_step in ("prepare", "start"):
            sent.clear()
            escalated.clear()
            starting.clear()
            self.moved.clear()
            with (self.subTest(slow_step=slow_step), self.hung_operation("resume", ignore_term=True) as first,
                  self.hung_operation("resume", row="beta") as second):
                def outside_move(pid: int) -> bool:
                    return pid in (first.pid, second.pid)

                with (patch.object(lock_holder, "_outside_move", new=outside_move),
                      patch.object(conf.ConfigRead, "number", new=seconds),
                      patch.object(conf.ConfigRead, "text", new=grace),
                      patch.object(stop_resume.MoveHolderWatch, "at_deadline", new=at_deadline),
                      patch.object(signal, "pidfd_send_signal", new=send),
                      patch.object(stop_resume, "_prepare_move", side_effect=prepare),
                      patch.object(stop_resume, "_move_now", side_effect=start)):
                    names = ["alpha", "beta", "free"]
                    self.assertEqual(stop_resume.move_sessions(names, "claude3", why="fixture", user_command=True),
                                     [self.up(name) for name in names])
                self.assertEqual(first.wait(timeout=5), -signal.SIGKILL)
                self.assertEqual(second.wait(timeout=5), -signal.SIGTERM)
                self.assertEqual(sent, [signal.SIGTERM, signal.SIGTERM, signal.SIGKILL])
                self.assertEqual(self.moved[0], ["free"])
                self.assertCountEqual(self.moved[1:], [["alpha"], ["beta"]])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_row_retries_while_another_holder_still_runs(self) -> None:
        with self.hung_operation("resume", row="beta", ignore_term=True) as second, self.hung_operation("resume") as first:
            def outside_move(pid: int) -> bool:
                return pid in (first.pid, second.pid)

            def start(selected: list[str], target: str, **_options: object) -> list[stop_resume.MoveResult]:
                if selected == ["alpha"]:
                    self.assertEqual(first.poll(), -signal.SIGTERM)
                    self.assertIsNone(second.poll())
                    second.send_signal(signal.SIGKILL)
                self.moved.append(selected)
                return [self.up(name, target) for name in selected]

            with (patch.object(lock_holder, "_outside_move", new=outside_move),
                  patch.object(stop_resume, "_move_now", side_effect=start)):
                self.assertEqual(self.moves_at_the_limit("beta", "alpha", grace_seconds=5),
                                 [self.up("beta"), self.up("alpha")])
            self.assertEqual(second.wait(timeout=5), -signal.SIGKILL)
        self.assertEqual(self.moved, [["alpha"], ["beta"]])

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_the_watch_leaves_a_row_the_move_already_took(self) -> None:
        from threading import Event

        alpha = self.hold_row()
        beta = self.hold_row("beta")
        checking = Event()
        replaced = Event()
        checked = Event()
        number = conf.ConfigRead.number
        end_all = lock_holder.end_all
        children: list[Holder] = []
        proofs: list[lock_holder.ProvedLockHolder] = []

        def seconds(settings: conf.ConfigRead, key: str) -> float:
            return 0.1 if key == "move.stuck_seconds" else number(settings, key)

        def prove(row: stop_resume.RowHeld) -> lock_holder.ProvedLockHolder | None:
            if row.session == "alpha":
                checking.set()
                self.assertTrue(replaced.wait(5))
            proof = REAL_HUNG_ROW_HOLDER(row)
            if proof is not None:
                proofs.append(proof)
            return proof

        def retry(_deadline: float) -> bool:
            self.assertTrue(checking.wait(5))
            alpha.close()
            beta.close()
            return True

        def end(holders: Mapping[lock_holder.ProvedLockHolder, Callable[[], lock_holder.ProvedLockHolder | None]],
                seconds: float, *, publish: lock_holder.HolderOutcome,
                send_if_waiting: lock_holder.SignalGuard | None = None) -> None:
            try:
                end_all(holders, seconds, publish=publish, send_if_waiting=send_if_waiting)
            finally:
                checked.set()

        with ExitStack() as replacement:
            def prepare(row: stop_resume.LockedMoveRow, target: str, record: staff.StaffSnapshot, *,
                        check_presence: bool) -> object:
                if row.session == "alpha":
                    return self.up("alpha")
                children.append(replacement.enter_context(self.hung_operation("resume")))
                replaced.set()
                self.assertTrue(checked.wait(5))
                return REAL_PREPARE_MOVE(row, target, record, check_presence=check_presence)

            with (patch.object(conf.ConfigRead, "number", new=seconds),
                  patch.object(stop_resume, "_await_row_operation", new=retry),
                  patch.object(stop_resume, "_hung_row_holder", new=prove),
                  patch.object(lock_holder, "end_all", new=end),
                  patch.object(stop_resume, "_prepare_move", new=prepare)):
                self.assertEqual(stop_resume.move_sessions(["alpha", "beta"], "claude3", why="fixture", user_command=True),
                                 [self.up("alpha"), self.up("beta")])
            child, = children
            self.assertEqual([proof.record.pid for proof in proofs], [child.pid])
            self.assertIsNone(child.poll())
        self.assertEqual(self.moved, [["beta"]])

    def test_mac_rechecks_the_lock_and_process_start_before_kill(self) -> None:
        path = self.root / "slot.lock"
        path.touch()
        target = path.stat()
        record = lock_holder.HolderRecord(12345, "resume", "fixture-start")
        proof = lock_holder.ProvedLockHolder(record, path, "WRITE", target.st_dev, target.st_ino)
        for lock_held, same_start, still_waiting in ((False, True, True), (False, False, True), (True, False, True),
                                                    (True, True, True), (True, True, False)):
            with self.subTest(lock_held=lock_held, same_start=same_start, still_waiting=still_waiting):
                calls: list[str] = []
                outcomes: list[tuple[lock_holder.ProvedLockHolder, lock_holder.HolderEnd]] = []

                def publish(checked: lock_holder.ProvedLockHolder, outcome: lock_holder.HolderEnd) -> None:
                    outcomes.append((checked, outcome))

                def recheck() -> lock_holder.ProvedLockHolder | None:
                    second = bool(calls)
                    calls.append("lock")
                    return proof if not second or lock_held else None

                def read_start(pid: int) -> process_start.Started:
                    self.assertEqual(pid, record.pid)
                    second = "start" in calls
                    calls.append("start")
                    return process_start.Started("new-start" if second and not same_start else record.start)

                def send(pid: int, sig: int) -> None:
                    self.assertEqual(pid, record.pid)
                    calls.append(signal.Signals(sig).name)

                def send_if_waiting(_proof: lock_holder.ProvedLockHolder, send_signal: Callable[[], None]) -> bool:
                    if "SIGTERM" in calls and not still_waiting:
                        return False
                    send_signal()
                    return True

                def observe(pending: list[lock_holder.SignalGroup],
                            report: lock_holder.HolderOutcome,
                            _seconds: float) -> None:
                    if "SIGKILL" in calls:
                        report(proof, lock_holder.HolderEnd.ENDED)
                        pending.clear()

                with (patch.object(sys, "platform", "darwin"),
                      patch.object(process_start, "process_start", new=read_start),
                      patch.object(lock_holder, "_wait_for_exits", new=observe),
                      patch.object(os, "kill", new=send)):
                    lock_holder.end_all({proof: recheck}, 0.2, publish=publish, send_if_waiting=send_if_waiting)
                expected = ["lock", "start", "SIGTERM", "lock"]
                if lock_held:
                    expected.append("start")
                if lock_held and same_start and still_waiting:
                    expected.append("SIGKILL")
                else:
                    expected.append("start")
                self.assertEqual(calls, expected)
                ended = not same_start or (lock_held and still_waiting)
                self.assertEqual(outcomes, [(proof, lock_holder.HolderEnd.ENDED if ended
                                             else lock_holder.HolderEnd.RELEASED)])

    def test_an_automatic_move_with_a_live_step_moves_at_once(self) -> None:
        from scripts.build_queue import admission_client

        # A live verify call and a queue row exist; the move reads neither.
        live_step = {"VERIFY_STEPS_DIR": str(self.root / "records"), "VERIFY_PROC_ROOT": str(self.root / "proc")}
        with patch.dict(os.environ, live_step):
            self.verify_call()
        for cause in ("auto", "refusal", "credits off"):
            with self.subTest(cause=cause), \
                    patch.object(admission_client, "view", side_effect=AssertionError("queue read")):
                self.moved = []
                results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="auto: head", cause=cause)
                self.assertEqual(results, [self.up("alpha"), self.up("beta")])
                self.assertEqual(self.moved, [["alpha", "beta"]])

    def test_a_caller_hands_the_whole_batch_to_a_child(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "alpha"}), \
                patch.object(stop_resume, "_record_launches"), \
                patch.object(stop_resume, "_handoff_batch") as handoff:
            results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="auto: head", cause="auto")
        self.assertEqual(results, [stop_resume.MoveHandedOff("alpha"), stop_resume.MoveHandedOff("beta")])
        self.assertEqual(handoff.call_args.args[:2], (["alpha", "beta"], "claude3"))
        self.assertEqual(self.moved, [])

    def test_failed_handoff_reports_each_member(self) -> None:
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "alpha"}), \
                patch.object(stop_resume, "_record_launches"), \
                patch.object(stop_resume, "_detach", side_effect=OSError("fixture launch failed")):
            results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="move", cause="auto")
        self.assertEqual(results, [stop_resume.StopFailed("alpha", "fixture launch failed"),
                                   stop_resume.StopFailed("beta", "fixture launch failed")])
        self.assertEqual(self.moved, [])
        progress, = moves.read_move_progress()
        saved = moves.read_tracked_move(progress.batch_id)
        self.assertIsInstance(saved.ended, datetime)
        self.assertEqual([row.state.reason for row in saved.progress.members
                          if isinstance(row.state, moves.MemberMoveFailed)], ["fixture launch failed"] * 2)

    def test_linux_launch_refusal_ends_the_batch(self) -> None:
        refusal = subprocess.CalledProcessError(1, ["systemd-run"], stderr=
            "Failed to start transient service unit: Access denied for fixture@example.invalid.\n")
        reason = "Failed to start transient service unit: Access denied for [account identity]."
        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "alpha", "CODEX_THREAD_ID": ""}),
              patch.object(stop_resume, "_record_launches"),
              patch.object(showrunners, "own_name", return_value=""),
              patch.object(subprocess, "run", side_effect=refusal) as launch):
            results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="fixture")
        self.assertEqual(launch.call_count, 1)
        argv = cast(list[str], launch.call_args.args[0])
        self.assertEqual(argv[0], "systemd-run")
        self.assertIn("--service-type=notify", argv)
        self.assertEqual(results, [stop_resume.StopFailed(member, reason) for member in ("alpha", "beta")])
        self.assertEqual(self.moved, [])
        progress, = moves.read_move_progress()
        saved = moves.read_tracked_move(progress.batch_id)
        self.assertIsInstance(saved.ended, datetime)
        self.assertEqual([row.state.reason for row in saved.progress.members
                          if isinstance(row.state, moves.MemberMoveFailed)], [reason] * 2)

    def test_an_unconfirmed_linux_launch_preserves_the_childs_record(self) -> None:
        child_owner = moves.ClaimOwner(31, "child")
        launcher = ["systemd-run"]
        for error in (subprocess.CalledProcessError(-signal.SIGTERM, launcher),
                      subprocess.TimeoutExpired(launcher, 15),
                      subprocess.CalledProcessError(1, launcher, stderr="Failed to request invocation ID for unit: fixture")):
            adopted: list[moves.TrackedMove] = []

            def launch(argv: list[str], **_options: object) -> Never:
                batch = argv[argv.index("--request-id") + 1]

                def read_adopted(*_args: object, **_kwargs: object) -> list[stop_resume.MoveResult]:
                    adopted.append(moves.read_tracked_move(batch))
                    return []

                with (patch.dict(os.environ), patch.object(stop_resume, "notify_ready"),
                      patch.object(stop_resume, "_own_claim_owner", return_value=child_owner),
                      patch.object(stop_resume, "move_sessions", new=read_adopted)):
                    self.assertEqual(Context().run(stop_resume.main, argv[argv.index("batch"):]), 0)
                raise error

            with (self.subTest(error=error),
                  patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "alpha", "CODEX_THREAD_ID": ""}),
                  patch.object(stop_resume, "_record_launches"),
                  patch.object(showrunners, "own_name", return_value=""),
                  patch.object(subprocess, "run", new=launch),
                  patch.object(limit_stops, "record") as stop):
                results = stop_resume.move_sessions(["alpha"], "claude3", why="fixture", user_command=True)
                self.assertEqual(results, [stop_resume.StopFailed("alpha", "The launcher could not confirm the move start.")])
                self.assertEqual(stop.call_args_list, [call(
                    limit_stops.CodeLimit("scripts/agents/stop_resume.py _DETACHED_START_SECONDS"), 15,
                    "detached batch start not confirmed")] if isinstance(error, subprocess.TimeoutExpired) else [])
                record, = adopted
                self.assertEqual(record.owner, child_owner)
                self.assertIsInstance(record.ended, moves.MoveNotEnded)
                self.assertEqual(moves.read_tracked_move(record.progress.batch_id), record)
                claim = moves.read_latest_request("alpha")
                self.assertIsInstance(claim, moves.LatestMoveRequest)
                assert isinstance(claim, moves.LatestMoveRequest)
                self.assertEqual(claim.owner, child_owner)

    def test_a_replacement_conversation_during_the_warning_is_not_moved(self) -> None:
        row = staff.StaffRow(staff.StaffId("alpha"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("conversation-before"))
        snapshot = staff.StaffSnapshot((row,))
        request_id = "c" * 32
        moves.write_latest_request(row.current_session, moves.LatestMoveRequest(request_id, "claude3"))

        def warn(*_args: object) -> None:
            nonlocal snapshot
            self.assertIsInstance(staff.row_activity(moves.native_row_key(row.current_session)), staff.RowBusy)
            snapshot = staff.StaffSnapshot((replace(row, current_session=staff.StaffId("conversation-after")),))

        with (patch.object(staff, "initial_snapshot", side_effect=lambda: snapshot),
              patch.object(stop_resume, "_warn_moves", side_effect=warn) as warned):
            results = stop_resume.move_sessions([row.id], "claude3", why="move", cause="refusal", warn_seconds=1,
                request=stop_resume.DetachedMoveRequest(request_id, frozenset({row.id})))
        self.assertEqual(results, [moves.MoveWaitingForRow(row.current_session, "the move owner changed while holding its row")])
        warned.assert_called_once()
        self.assertEqual(self.moved, [])
        self.assertEqual(moves.read_latest_request(row.current_session), moves.LatestMoveRequest(request_id, "claude3"))

    def test_batch_retires_a_prompt_after_an_import_changes_on_disk(self) -> None:
        module = self.root / "unit_lookup.py"
        _ = module.write_bytes(Path(unit_lookup.__file__).read_bytes())
        checkout = Path(__file__).resolve().parents[2]
        code = r"""
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd()))
from scripts import production

root = Path(sys.argv[1])
production.__path__ = [str(root), *production.__path__]
from scripts.agents import stop_resume

def replace_module(*_args):
    (root / "unit_lookup.py").write_text("# This revision lacks LiveSession.\n")

def move_now(selected, target, **_options):
    stop_resume._retire_prompt(selected[0])
    return [stop_resume.ClaudeUp(selected[0], "w1:p1", target)]

with (patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
      patch.object(stop_resume, "running_on_account", return_value=stop_resume.sessions.SessionNotLive()),
      patch.object(stop_resume, "_warn_moves", side_effect=replace_module),
      patch.object(stop_resume, "_move_now", side_effect=move_now)):
    raise SystemExit(stop_resume.main(["batch", "--target", "claude3", "--cause", "auto", "--warn-seconds", "1",
                                      "--log", str(root / "batch.log"), "alpha"]))
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(self.root)], cwd=checkout,
            env={"HOME": str(self.root), "TMPDIR": str(self.root), "CONF_DIR": str(self.root / "config"),
                 "STALL_WATCH_STATE_DIR": str(self.root)}, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("lacks LiveSession", module.read_text())
        cancellations = list(self.root.glob("*.prompt.cancel.json"))
        self.assertEqual(len(cancellations), 1, result.stderr)
        cancellation = cast(dict[str, object], json.loads(cancellations[0].read_text()))
        self.assertEqual(cancellation["session_id"], "alpha")

    def test_batch_moves_every_member_when_main_changes_during_its_warning(self) -> None:
        checkout = Path(__file__).resolve().parents[2]
        code = """
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from scripts.agents.test_stop_resume import StopResumeTests

case = StopResumeTests()
try:
    case.setUp()
    case.check_batch_moves_across_main_change()
finally:
    case.doCleanups()
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=checkout,
            env={"HOME": str(self.root), "TMPDIR": str(self.root), "PATH": os.environ.get("PATH", "")},
            capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_move_by_hand_takes_the_row_of_an_automatic_move(self) -> None:
        from threading import Event, current_thread, main_thread

        for target in ("claude3", "claude4"):
            with self.subTest(target=target):
                self.moved = []
                moves.latest_request_path("alpha").unlink(missing_ok=True)
                hand: list[list[stop_resume.MoveResult]] = []
                workers: list[Thread] = []

                def prepare(row: stop_resume.LockedMoveRow, account: str, record: staff.StaffSnapshot, *,
                            check_presence: bool) -> object:
                    prepared = REAL_PREPARE_MOVE(row, account, record, check_presence=check_presence)
                    if current_thread() is main_thread() and not workers:
                        automatic = moves.read_latest_request("alpha")
                        worker = Thread(target=lambda: hand.append(
                            stop_resume.move_sessions(["alpha"], target, why="by hand", user_command=True)))
                        workers.append(worker)
                        self.join_before_cleanup(worker)
                        worker.start()
                        limit = time.monotonic() + 10
                        while moves.read_latest_request("alpha") == automatic and time.monotonic() < limit:
                            _ = Event().wait(0.01)
                    return prepared

                with patch.object(stop_resume, "_prepare_move", side_effect=prepare):
                    automatic = stop_resume.move_sessions(["alpha"], "claude3", why="auto: head", cause="auto")
                    workers[0].join(30)
                self.assertEqual(automatic, [moves.MoveSuperseded("alpha")])
                self.assertEqual(hand, [[self.up("alpha", target)]])
                self.assertEqual(self.moved, [["alpha"]])

    def automatic_move_at_a_poll(self, *, past_limit: bool = False,
                                 child: stop_resume.DetachedHandMoveRequest | None = None) -> list[stop_resume.MoveResult]:
        """The holder ends, and an automatic move tries the row before the next try of the waiting hand move."""
        holder = self.hold_row()
        clock = [0.0]
        automatic: list[list[stop_resume.MoveResult]] = []

        def poll(_seconds: float) -> None:
            if past_limit:
                clock[0] = conf.read("accounts").number("move.stuck_seconds") + 1
            if not automatic:
                holder.close()
                automatic.append(stop_resume.move_sessions(["alpha"], "claude3", why="auto: head", cause="auto"))

        with patch.object(stop_resume, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(time, "sleep", side_effect=poll) as sleep:
            hand = stop_resume.move_sessions(["alpha"], "claude4", why="by hand", user_command=True,
                                             request=child or stop_resume.NewMoveRequest())
        sleep.assert_called_once()
        self.assertEqual(automatic, [[moves.MoveSuperseded("alpha")]])
        self.assertEqual(self.moved, [["alpha"]])
        return hand

    def test_an_automatic_move_never_takes_the_row_of_a_waiting_move_by_hand(self) -> None:
        self.assertEqual(self.automatic_move_at_a_poll(), [self.up("alpha", "claude4")])

    def test_a_waiting_move_by_hand_takes_its_row_at_the_last_try_after_an_automatic_move(self) -> None:
        self.assertEqual(self.automatic_move_at_a_poll(past_limit=True), [self.up("alpha", "claude4")])

    def test_the_child_of_a_self_move_by_hand_keeps_its_row_from_an_automatic_move(self) -> None:
        request = stop_resume.DetachedHandMoveRequest("d" * 32, frozenset(), conf.read("accounts").number("move.stuck_seconds"))
        # The parent wrote the claim before the handoff and then ended; the child takes the claim at its first try.
        parent = moves.ClaimOwner(os.getpid(), "the parent process ended")
        moves.write_latest_request("alpha", moves.LatestMoveRequest(request.request_id, "claude4", owner=parent))
        self.assertEqual(self.automatic_move_at_a_poll(child=request), [self.up("alpha", "claude4")])

    def test_the_child_takes_the_claims_of_its_parent_before_it_confirms_its_start(self) -> None:
        parent = moves.ClaimOwner(os.getpid(), "the parent process ended")
        moves.write_latest_request("alpha", moves.LatestMoveRequest("d" * 32, "claude3", owner=parent), name="alpha")
        confirmed: list[moves.LatestMoveRequest | moves.NoLatestMoveRequest] = []

        def confirm(ready_fd: int | None, *, systemd: bool, acknowledge: bool) -> None:
            self.assertEqual((ready_fd, systemd, acknowledge), (7, True, True))
            confirmed.append(moves.read_latest_request("alpha"))

        with patch.object(stop_resume, "notify_ready", side_effect=confirm), \
                patch.object(stop_resume, "_load_batch_modules"), \
                patch.object(stop_resume, "move_sessions", return_value=[self.up("alpha")]) as batch:
            self.assertEqual(stop_resume.main(["batch", "--log", str(self.root / "move.log"), "--ready-fd", "7",
                                               "--notify-systemd", "--user-command", "--request-id", "d" * 32,
                                               "--move-deadline", "100", "--target", "claude3", "--", "alpha"]), 0)
        claim, = confirmed
        assert isinstance(claim, moves.LatestMoveRequest)
        self.assertEqual(claim.owner, moves.own_claim_owner())
        self.assertTrue(moves.claim_is_live(claim))
        batch.assert_called_once()

    def test_the_child_does_not_confirm_a_batch_when_one_claim_cannot_transfer(self) -> None:
        request_id = "d" * 32
        for failure in (False, OSError("fixture write failed")):
            with (self.subTest(failure=failure), redirect_stderr(io.StringIO()) as errors,
                  patch.object(moves, "set_claim_owner", side_effect=[True, failure]) as transfer,
                  patch.object(stop_resume, "notify_ready") as confirm,
                  patch.object(stop_resume, "move_sessions") as move):
                self.assertEqual(stop_resume.main(["batch", "--notify-systemd", "--user-command",
                                                   "--request-id", request_id, "--move-deadline", "100", "--target", "claude3",
                                                   "--", "alpha", "beta"]), 1)
                self.assertIn("beta: cannot take the move request:", errors.getvalue())
            self.assertEqual(transfer.call_args_list, [call(name, request_id, moves.own_claim_owner())
                                                       for name in ("alpha", "beta")])
            confirm.assert_not_called()
            move.assert_not_called()

    def test_failed_handoff_removes_the_partially_transferred_held_claim(self) -> None:
        _ = self.hold_row()
        transfer_owner = moves.ClaimOwner(os.getpid(), "fixture child")
        take = moves.set_claim_owner
        requests: list[str] = []

        def transfer(identity: str, request_id: str, owner: moves.ClaimOwner | None) -> bool:
            if identity == "beta" and owner == transfer_owner:
                claim = moves.read_latest_request("alpha")
                assert isinstance(claim, moves.LatestMoveRequest)
                self.assertEqual(claim.owner, transfer_owner)
                return False
            return take(identity, request_id, owner)

        def launch(argv: list[str], *_args: object, **_options: object) -> None:
            boundary = argv.index("--")
            requests.append(argv[argv.index("--request-id") + 1])
            with (patch.object(stop_resume, "_own_claim_owner", return_value=transfer_owner),
                  patch.object(moves, "set_claim_owner", new=transfer),
                  redirect_stderr(io.StringIO())):
                self.assertEqual(stop_resume.main([*argv[:boundary + 1], "alpha", "beta"]), 1)
            raise OSError("fixture handoff failed")

        with (patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "beta"}),
              patch.object(stop_resume, "_record_launches"),
              patch.object(stop_resume, "_detach", side_effect=launch)):
            results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="fixture", user_command=True)
        self.assertEqual(results, [stop_resume.StopFailed(name, "fixture handoff failed") for name in ("alpha", "beta")])
        request_id, = requests
        self.assertIsInstance(moves.read_latest_request("alpha"), moves.NoLatestMoveRequest)
        self.assertEqual(moves.read_latest_request("beta"), moves.LatestMoveRequest(request_id, "claude3"))
        for name in ("alpha", "beta"):
            self.assertFalse(moves.hand_move_is_queued(name, request_id))
        self.assertEqual(self.moved, [])

    def test_the_child_starts_no_move_when_the_parent_cannot_acknowledge(self) -> None:
        for close_parent in (True, False):
            parent, child = socket.socketpair()
            with (self.subTest(close_parent=close_parent), parent, child,
                  patch.object(stop_resume, "move_sessions") as move, redirect_stderr(io.StringIO()) as output):
                if close_parent:
                    parent.close()
                else:
                    parent.shutdown(socket.SHUT_WR)
                self.assertEqual(stop_resume.main(["batch", "--ready-fd", str(child.detach()),
                                                   "--target", "claude3", "--", "alpha"]), 1)
                move.assert_not_called()
                self.assertIn("could not confirm readiness", output.getvalue())

    @unittest.skipUnless(process_stop.supported(), "requires Linux pidfds")
    def test_a_handed_off_held_row_is_recovered_and_reported_by_the_child(self) -> None:
        from threading import Event

        clock = [0.0]
        limit = conf.read("accounts").number("move.stuck_seconds")
        real_send = signal.pidfd_send_signal
        for caller in ("alpha", "free"):
            clock[0] = 0.0
            self.moved.clear()
            log = self.root / f"move-{caller}.log"
            names = ["alpha"] if caller == "alpha" else ["alpha", caller]
            signaled = Event()
            with (self.subTest(caller=caller), self.hung_operation("resume") as holder,
                  patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller}),
                  patch.object(stop_resume, "monotonic", side_effect=lambda: clock[0]),
                  patch.object(stop_resume, "_record_launches"),
                  patch.object(stop_resume, "_detach") as detach,
                  patch.object(stop_resume, "_load_batch_modules")):
                with patch.object(stop_resume, "_prepare_move", side_effect=AssertionError("parent source lookup")):
                    self.assertEqual(stop_resume.move_sessions(names, "claude3", why="fixture", user_command=True),
                                     [stop_resume.MoveHandedOff(name) for name in names])
                self.assertIsNone(holder.poll())
                self.assertEqual(self.moved, [])
                argv = cast(list[str], detach.call_args.args[0])

                def send(descriptor: int, sig: int) -> None:
                    real_send(descriptor, sig)
                    signaled.set()

                def prepare(row: stop_resume.LockedMoveRow, target: str, record: staff.StaffSnapshot, *,
                            check_presence: bool) -> object:
                    if row.session == "free":
                        self.assertTrue(signaled.wait(10), "the child did not signal during source lookup")
                        return self.up("free")
                    return REAL_PREPARE_MOVE(row, target, record, check_presence=check_presence)

                clock[0] = limit + 1
                with (patch.object(stop_resume, "_prepare_move", new=prepare),
                      patch.object(signal, "pidfd_send_signal", new=send)):
                    result = stop_resume.main(["batch", "--log", str(log), *argv[1:]])
                self.assertEqual(result, 0, log.read_text())
                self.assertEqual(holder.wait(timeout=5), -signal.SIGTERM)
                self.assertIn(f"alpha: ended a hung resume (pid {holder.pid}) after {limit:g} s "
                              + "and moved it to claude3\n", log.read_text())
                self.assertEqual(self.moved, [["alpha"]])

    def test_detached_hand_and_automatic_moves_take_different_deadline_arguments(self) -> None:
        common = ["batch", "--request-id", "d" * 32, "--target", "claude3"]
        for options in (["--user-command"], ["--move-deadline", "100"],
                        ["--user-command", "--move-deadline", "nan"]):
            with (self.subTest(options=options), patch.object(stop_resume, "move_sessions") as move,
                  redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failed):
                _ = stop_resume.main([*common, *options, "--", "alpha"])
            self.assertEqual(failed.exception.code, 2)
            move.assert_not_called()

    def test_a_claim_with_no_start_is_live_while_its_pid_exists(self) -> None:
        with patch.object(process_start, "process_start", return_value=process_start.Unreadable("fixture")) as read:
            owner = moves.own_claim_owner()
        self.assertEqual(read.call_count, 2)
        self.assertEqual(owner, moves.ClaimOwner(os.getpid(), ""))
        ended = subprocess.Popen(["true"])
        _ = ended.wait()
        self.assertTrue(moves.claim_is_live(moves.LatestMoveRequest("e" * 32, "claude3", owner=owner)))
        self.assertFalse(moves.claim_is_live(moves.LatestMoveRequest("e" * 32, "claude3",
                                                                     owner=moves.ClaimOwner(ended.pid, ""))))

    def test_the_child_counts_the_limit_from_the_start_of_its_parent(self) -> None:
        limit = conf.read("accounts").number("move.stuck_seconds")
        request = stop_resume.DetachedHandMoveRequest("d" * 32, frozenset(), deadline=limit)
        moves.write_latest_request("alpha", moves.LatestMoveRequest(request.request_id, "claude3",
                                                                    owner=moves.own_claim_owner()))
        _ = self.hold_row()
        with patch.object(stop_resume, "monotonic", return_value=limit + 1), patch.object(time, "sleep") as sleep:
            waiting, = stop_resume.move_sessions(["alpha"], "claude3", why="by hand", user_command=True, request=request)
        # The parent used the whole limit, so the child makes its last try at once.
        sleep.assert_not_called()
        assert isinstance(waiting, moves.MoveWaitingForRow)
        self.assertEqual(waiting.command, moves.batch_move_command("alpha", "claude3", user_command=True))
        self.assertEqual(self.moved, [])

    def test_only_a_live_user_claim_stops_an_automatic_move(self) -> None:
        ended = subprocess.Popen(["true"])
        _ = ended.wait()
        for owner, stops in ((moves.own_claim_owner(), True), (moves.ClaimOwner(os.getpid(), "an older process"), False),
                             (moves.ClaimOwner(ended.pid, "a killed process"), False)):
            with self.subTest(owner=owner):
                self.moved = []
                claim = moves.LatestMoveRequest("e" * 32, "claude4", owner=owner)
                moves.write_latest_request("alpha", claim, name="alpha")
                result = stop_resume.move_sessions(["alpha"], "claude3", why="auto: head", cause="auto")
                self.assertEqual(result, [moves.MoveSuperseded("alpha")] if stops else [self.up("alpha")])
                self.assertEqual(self.moved, [] if stops else [["alpha"]])

    def moves_remove_their_requests(self) -> list[Callable[[], None]]:
        """Like the real _move_now, a success removes the request of its own batch; a hook runs during the move."""
        hooks: list[Callable[[], None]] = []

        def move_now(selected: list[str], target: str, **_options: object) -> list[stop_resume.MoveResult]:
            self.moved.append([*selected, target])
            while hooks:
                hooks.pop(0)()
            request_id = stop_resume._move_batch.get().request_id  # pyright: ignore[reportPrivateUsage]
            for name in selected:
                moves.remove_latest_request(name, request_id)
            return [self.up(name, target) for name in selected]

        _ = self.enterContext(patch.object(stop_resume, "_move_now", side_effect=move_now))
        return hooks

    def test_hand_moves_take_the_row_in_arrival_order(self) -> None:
        from threading import Event, current_thread, main_thread

        _ = self.moves_remove_their_requests()
        holder = self.hold_row()
        newer_is_waiting = Event()
        older_finished = Event()
        newer: list[list[stop_resume.MoveResult]] = []
        worker = Thread(target=lambda: newer.append(
            stop_resume.move_sessions(["alpha"], "claude4", why="second", user_command=True)), daemon=True)
        self.join_before_cleanup(worker)

        def poll(_seconds: float) -> None:
            if current_thread() is main_thread():
                before = moves.read_latest_request("alpha")
                worker.start()
                self.assertTrue(newer_is_waiting.wait(5))
                self.assertEqual(moves.read_latest_request("alpha"), before)
                holder.close()
            else:
                newer_is_waiting.set()
                self.assertTrue(older_finished.wait(5))

        with patch.object(time, "sleep", side_effect=poll):
            try:
                older = stop_resume.move_sessions(["alpha"], "claude3", why="first", user_command=True)
            finally:
                older_finished.set()
                worker.join(5)
        self.assertEqual(older, [self.up("alpha", "claude3")])
        self.assertEqual(newer, [[self.up("alpha", "claude4")]])
        self.assertEqual(self.moved, [["alpha", "claude3"], ["alpha", "claude4"]])

    def test_the_claim_stays_live_through_a_long_pass(self) -> None:
        hooks = self.moves_remove_their_requests()
        holder = self.hold_row()
        clock = [0.0]
        automatic: list[list[stop_resume.MoveResult]] = []

        def during_beta() -> None:
            # The move of beta ends after the limit; the holder of alpha ends during it.
            clock[0] = conf.read("accounts").number("move.stuck_seconds") + 5
            holder.close()
            automatic.append(stop_resume.move_sessions(["alpha"], "claude5", why="auto: head", cause="auto"))

        hooks.append(during_beta)
        with patch.object(stop_resume, "monotonic", side_effect=lambda: clock[0]):
            hand = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="by hand", user_command=True)
        self.assertEqual(automatic, [[moves.MoveSuperseded("alpha")]])
        self.assertEqual(hand, [self.up("alpha"), self.up("beta")])
        self.assertEqual(self.moved, [["beta", "claude3"], ["alpha", "claude3"]])

    def test_a_move_by_hand_waits_for_an_operation_in_flight_then_moves(self) -> None:
        holder = self.hold_row()

        def operation_ends(_seconds: float) -> None:
            holder.close()

        with patch.object(time, "sleep", side_effect=operation_ends) as sleep:
            results = stop_resume.move_sessions(["alpha"], "claude3", why="by hand", user_command=True)
        self.assertEqual(results, [self.up("alpha")])
        sleep.assert_called_once()
        self.assertEqual(self.moved, [["alpha"]])

    def test_a_move_by_hand_moves_the_free_rows_before_it_waits(self) -> None:
        holder = self.hold_row()

        def operation_ends(_seconds: float) -> None:
            self.assertEqual(self.moved, [["beta"]])
            self.assertIsInstance(staff.row_activity(moves.native_row_key("beta")), staff.RowAvailable)
            self.assertEqual(moves.read_latest_request("alpha"), moves.read_latest_request("beta"))
            holder.close()

        with patch.object(time, "sleep", side_effect=operation_ends) as sleep:
            results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="by hand", user_command=True)
        self.assertEqual(results, [self.up("alpha"), self.up("beta")])
        sleep.assert_called_once()
        self.assertEqual(self.moved, [["beta"], ["alpha"]])

    def restart_row(self) -> staff.StaffRow:
        row = staff.StaffRow(staff.StaffId("alpha"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId("conversation-alpha"))
        _ = self.enterContext(patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))))
        return row

    def test_a_move_by_hand_that_starts_in_a_restart_gap_waits_for_the_start(self) -> None:
        row = self.restart_row()
        # The restart stopped the row and holds no row lock now; the row is in its record.
        shutdown_record.save([row.id])
        _ = self.enterContext(shutdown_record.active_operation())
        polls: list[bool] = []

        def restart_runs(_seconds: float) -> None:
            polls.append(True)
            self.assertEqual(self.moved, [])
            self.assertIsInstance(moves.read_latest_request(row.current_session), moves.LatestMoveRequest)
            # The restart starts the row; it still runs for other rows.
            shutdown_record.save([])

        with patch.object(time, "sleep", side_effect=restart_runs):
            results = stop_resume.move_sessions([row.id], "claude3", why="by hand", user_command=True)
        self.assertEqual(results, [self.up(row.id)])
        self.assertEqual(len(polls), 1)
        self.assertEqual(self.moved, [[row.id]])

    def test_a_restart_pauses_only_the_rows_in_its_record(self) -> None:
        row = self.restart_row()
        _ = self.enterContext(shutdown_record.active_operation())
        with patch.object(time, "sleep", side_effect=AssertionError("the move waited")):
            shutdown_record.save([row.id])
            waiting, = stop_resume.move_sessions([row.id], "claude3", why="auto: head", cause="auto")
            assert isinstance(waiting, moves.MoveWaitingForRow)
            self.assertEqual(waiting.reason, "a restart holds this row")
            self.assertFalse(moves.latest_request_path(row.current_session).exists())
            self.assertEqual(self.moved, [])

            shutdown_record.save(["another-row"])
            results = stop_resume.move_sessions([row.id], "claude3", why="by hand", user_command=True)
        self.assertEqual(results, [self.up(row.id)])
        self.assertEqual(self.moved, [[row.id]])

    def test_an_interrupted_move_by_hand_removes_its_claim(self) -> None:
        _ = self.hold_row()

        def interrupt(_seconds: float) -> None:
            self.assertTrue(moves.latest_request_path("alpha").exists())
            raise KeyboardInterrupt

        with patch.object(time, "sleep", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            _ = stop_resume.move_sessions(["alpha"], "claude3", why="by hand", user_command=True)
        self.assertFalse(moves.latest_request_path("alpha").exists())
        self.assertEqual(self.moved, [])

    def test_an_interrupt_in_the_first_pass_ends_each_claim(self) -> None:
        _ = self.hold_row()

        def interrupted(*_args: object, **_options: object) -> list[stop_resume.MoveResult]:
            raise KeyboardInterrupt

        with patch.object(stop_resume, "_move_now", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            _ = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="by hand", user_command=True)
        # The held row was never taken; the free row keeps its request for a retry, as a plain request.
        self.assertFalse(moves.latest_request_path("alpha").exists())
        pending, = moves.pending_move_requests()
        self.assertEqual(pending.member.reference, "beta")
        self.assertIsNone(pending.request.owner)
        self.assertEqual(stop_resume.move_sessions(["beta"], "claude4", why="auto: head", cause="auto"),
                         [self.up("beta", "claude4")])

    def test_a_failed_move_by_hand_leaves_a_plain_request(self) -> None:
        with patch.object(stop_resume, "_move_now", return_value=[stop_resume.StopFailed("alpha", "fixture")]):
            failed, = stop_resume.move_sessions(["alpha"], "claude3", why="by hand", user_command=True)
        self.assertEqual(failed, stop_resume.StopFailed("alpha", "fixture"))
        pending = moves.read_latest_request("alpha")
        assert isinstance(pending, moves.LatestMoveRequest)
        self.assertIsNone(pending.owner)

    def test_a_retry_by_hand_waits_for_a_busy_row(self) -> None:
        saved = moves.LatestMoveRequest("a" * 32, "claude3")
        moves.write_latest_request("alpha", saved, name="alpha")
        holder = self.hold_row()

        def operation_ends(_seconds: float) -> None:
            waiting = moves.read_latest_request("alpha")
            assert isinstance(waiting, moves.LatestMoveRequest)
            self.assertEqual(waiting, saved)
            self.assertIsNone(waiting.owner)
            self.assertIsNotNone(moves.hand_move_ahead("alpha", ""))
            holder.close()

        def stopped(row: stop_resume.LockedMoveRow, *_args: object, **_options: object) -> stop_resume.MoveStopTarget:
            claim = moves.read_latest_request("alpha")
            assert isinstance(claim, moves.LatestMoveRequest)
            self.assertIsNotNone(claim.owner)
            return stop_resume.MoveStopTarget(row.member, row.identity, stop_resume.StoppedMoveSource())

        with patch.object(time, "sleep", side_effect=operation_ends) as sleep, redirect_stdout(io.StringIO()), \
                patch.object(stop_resume, "_prepare_move", side_effect=stopped):
            self.assertEqual(stop_resume._pending_move_command("retry", ""), 0)  # pyright: ignore[reportPrivateUsage]
        sleep.assert_called_once()
        self.assertEqual(self.moved, [["alpha"]])

    def test_moves_without_a_native_id_log_pending_rows_without_retry_advice(self) -> None:
        row = staff.StaffRow(staff.StaffId("alpha"), "showrunner", "fixture", staff.StaffRoot(),
                             current_session=staff.StaffId(""))
        pending = self.root / "pending.log"

        @contextmanager
        def changed_owner(_session: str, *, native_key: str) -> Generator[staff.StaffSnapshot]:
            self.assertEqual(native_key, moves.native_row_key(""))
            yield staff.StaffSnapshot(())

        with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
              patch.object(stop_resume, "_load_batch_modules"),
              patch.object(sys, "argv", ["fixture", "resume"])):
            arguments = ["batch", "--log", str(pending), "--target", "claude3", "--", row.id]
            with staff.slot_operation(row.id, row.name):
                self.assertEqual(stop_resume.main(arguments), 1)
                with staff.mark_row_move(row.id, "claude3"):
                    self.assertEqual(stop_resume.main(arguments), 0)
            with patch.object(staff, "session_operation", new=changed_owner):
                self.assertEqual(stop_resume.main(arguments), 1)

        busy, moving, changed = [cast(dict[str, object], json.loads(line)) for line in pending.read_text().splitlines()]
        self.assertEqual(busy["result"], "MoveWaitingForRow")
        self.assertIn("Move pending: another operation holds this row", cast(str, busy["reason"]))
        self.assertEqual(moving["result"], "MoveInProgress")
        self.assertEqual(moving["reason"], "Move pending.")
        self.assertEqual(changed["result"], "MoveWaitingForRow")
        self.assertEqual(changed["reason"], "Move pending: the move owner changed while acquiring its row.")
        self.assertEqual([result["command"] for result in (busy, moving, changed)], ["", "", ""])
        self.assertNotIn("Run again", pending.read_text())
        self.assertEqual(self.moved, [])

    def test_timeouts_without_a_native_id_keep_the_pending_reason(self) -> None:
        member = stop_resume.ResolvedMoveMember(pane_launch.NativeLaunchReference(""), "alpha")
        held = stop_resume.RowHeld("alpha", member, "", "fixture row is busy", "", stop_resume.UnprovedRowHolder())
        holder = lock_holder.HolderRecord(123, "resume alpha", "fixture-start")
        recovered = stop_resume.HolderRecovery(held, holder, lock_holder.HolderEnd.ENDED, 75.0)
        wait_again = moves.MoveWaitingForRow("alpha", "fixture operation deadline expired")

        def mark_watch(watch: stop_resume.MoveHolderWatch) -> None:
            if watch.held:
                completed = Future[None]()
                completed.set_result(None)
                watch.future = completed

        for after_recovery in (False, True):
            with (self.subTest(after_recovery=after_recovery),
                  patch.object(stop_resume, "_load_batch_modules"),
                  patch.object(stop_resume, "_lock_move_row", side_effect=[held, wait_again]),
                  patch.object(stop_resume, "_await_row_operation", return_value=False),
                  patch.object(stop_resume.MoveHolderWatch, "watch_locally", new=mark_watch if after_recovery else Mock()),
                  patch.object(stop_resume.MoveHolderWatch, "ready_rows", return_value=iter([("alpha", recovered)]))):
                log = self.root / f"pending-{after_recovery}.log"
                self.assertEqual(stop_resume.main(["batch", "--log", str(log), "--target", "claude3",
                                                   "--user-command", "--", "alpha"]), 1)
                text = log.read_text()
                result = cast(dict[str, object], json.loads(text))
                self.assertEqual(result["result"], "MoveWaitingForRow")
                expected = f"{wait_again.reason} ({holder.description})" if after_recovery else held.reason
                self.assertEqual(result["reason"], f"Move pending: {expected}.")
                self.assertEqual(result["command"], "")
                self.assertNotIn("Run again", text)
        self.assertEqual(self.moved, [])

    def test_local_retry_reports_pending_when_there_is_no_retry_command(self) -> None:
        identity = "alpha"
        saved = moves.LatestMoveRequest("a" * 32, "claude3")
        moves.write_latest_request(identity, saved, name=identity)
        cases = (
            (moves.MoveWaitingForRow(identity, "fixture operation deadline expired"),
             "Move pending: fixture operation deadline expired."),
            (moves.MoveInProgress(identity, "claude3"), "Move pending."),
        )
        pending = stop_resume.MoveStillPending(saved.target, moves.ExplicitMoveTarget.REQUESTED_ACCOUNT)
        for result, expected in cases:
            with (self.subTest(result=result), patch.object(stop_resume, "move_sessions", return_value=[result]),
                  patch.object(stop_resume, "_reconcile_move", return_value=pending),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(stop_resume.main(["retry", saved.request_id, identity]), 1)
                self.assertEqual(output.getvalue().splitlines(), ["The retry starts a new move request.", expected])
                self.assertEqual(errors.getvalue(), "")

    def test_a_move_by_hand_names_a_hung_holder_after_its_limit(self) -> None:
        arguments = ["fixture", "resume", "x" * 6000]
        with patch.object(sys, "argv", arguments):
            _ = self.hold_row()
        clock = [0.0]

        def advance(seconds: float) -> None:
            clock[0] += max(seconds, 1.0)

        with patch.object(stop_resume, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(time, "sleep", side_effect=advance):
            waiting, = stop_resume.move_sessions(["alpha"], "claude3", why="by hand", user_command=True)
        assert isinstance(waiting, moves.MoveWaitingForRow)
        self.assertEqual(waiting.reason, f"another operation holds this row (pid {os.getpid()}: {shlex.join(arguments)})")
        self.assertEqual(waiting.command, moves.batch_move_command("alpha", "claude3", user_command=True))
        self.assertGreaterEqual(clock[0], conf.read("accounts").number("move.stuck_seconds"))
        self.assertFalse(moves.latest_request_path("alpha").exists())
        self.assertEqual(self.moved, [])
        # The command at the limit runs as a user command.
        argv = shlex.split(waiting.command)
        with patch.object(stop_resume, "move_sessions", return_value=[self.up("alpha")]) as again:
            self.assertEqual(stop_resume.main(["batch", "--log", str(self.root / "again.log"),
                                               *argv[argv.index("batch") + 1:]]), 0)
        self.assertTrue(again.call_args.kwargs["user_command"])

    def test_an_automatic_move_with_the_cause_by_hand_does_not_wait_or_claim(self) -> None:
        _ = self.hold_row()
        with patch.object(time, "sleep", side_effect=AssertionError("an automatic move waited")):
            waiting, = stop_resume.move_sessions(["alpha"], "claude3", why="group completion", cause="by hand")
        self.assertIsInstance(waiting, moves.MoveWaitingForRow)
        self.assertFalse(moves.latest_request_path("alpha").exists())
        self.assertEqual(self.moved, [])

    def test_an_automatic_move_checks_the_holder_at_the_same_limit_as_a_hand_move(self) -> None:
        _ = self.hold_row()
        limit = conf.read("accounts").number("move.stuck_seconds")

        def expire(deadline: float) -> bool:
            self.assertEqual(deadline, 10 + limit)
            return False

        with (patch.object(stop_resume, "monotonic", return_value=10),
              patch.object(stop_resume, "_await_row_operation", side_effect=expire) as pause,
              patch.object(stop_resume, "_hung_row_holder", return_value=None) as prove):
            waiting, = stop_resume.move_sessions(["alpha"], "claude3", why="next move", cause="auto")
        pause.assert_called_once()
        prove.assert_called_once()
        self.assertIsInstance(waiting, moves.MoveWaitingForRow)
        progress, = moves.read_move_progress()
        self.assertFalse(progress.active)
        self.assertIsInstance(progress.members[0].state, moves.MemberMoveFailed)

    def test_an_automatic_move_takes_a_busy_row_after_the_free_rows(self) -> None:
        with patch.object(sys, "argv", ["scripts/maintenance/herdr_upkeep.py", "--work"]):
            holder = self.hold_row()

        def release(_seconds: float) -> None:
            self.assertEqual(self.moved, [["beta"]])
            progress, = moves.read_move_progress()
            waiting = progress.members[0].state
            assert isinstance(waiting, moves.MemberWaiting)
            self.assertEqual(waiting.holder, "the check of the session tabs")
            holder.close()

        with patch.object(time, "sleep", side_effect=release) as pause:
            results = stop_resume.move_sessions(["alpha", "beta"], "claude3", why="auto: head", cause="auto")
        pause.assert_called_once()
        self.assertEqual(results, [self.up("alpha"), self.up("beta")])
        self.assertEqual(self.moved, [["beta"], ["alpha"]])
        completed, = moves.read_move_progress()
        self.assertEqual(completed.members[0].waited_for, "the check of the session tabs")
        self.assertEqual(completed.moved_count, 2)
