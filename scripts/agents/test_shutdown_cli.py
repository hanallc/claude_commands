"""Test the agents CLI with private staff rows and temporary repositories."""
from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process

import fcntl
import io
import json
import math
import os
import re
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context
from dataclasses import replace
from datetime import datetime, timezone
from functools import cached_property
from enum import Enum
from pathlib import Path
from typing import ClassVar, Literal, cast, final, override
from unittest import mock

from scripts.accounts import accounts, role_map
from scripts.lib.state_home_test_support import isolate_state_home
from scripts.herdr import herdr_types
from scripts.agents import code_mode, set_model, shutdown_record, status_entry, test_stop_resume, worker_lifecycle
from scripts.build_queue import admission_records
from scripts.direct import progress_history
from scripts.copies import copies
from scripts.copies import remote_test_support
from scripts.copies.workspace_test_support import registered_workspace
from scripts.copies.copies_test_support import fake_remote_removal, publish_mirror
from scripts.copies.remote_test_support import local_mirror_removal_transport
from scripts.herdr import herdr, pane_launch, worker_panes
from scripts.herdr.herdr import HerdrPlace
from scripts.herdr import test_worker_panes
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib import folder_publication
from scripts.lib import (
    atomic_file, build_folder_lock, build_folders, build_copies, build_copies_test_support, conf, conf_fixture, git_files,
    merged_branch, models_registry, origin_deletion, peer_reach, process_group, process_start, scratch, unit_runs,
)
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.git_test_support import fixture_git_environment as shared_fixture_git_environment
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib.helper_tree_test_support import copy_helpers
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lib.unit_runs_test_support import bind_private_run_roots
from scripts.mac_test import mac_transport
from scripts.message import roster, session_records, sessions, session_send
from scripts.message.sessions import SessionRecord
from scripts.production import (
    unit_lookup, unit_move, staff, staff_test_support, unit_config, worker,
    change_review, production_admission, production_doc, production_lifecycle, rename_unit_test_support, the_list,
    update_registration,
)
from scripts.production.change_review_test_support import pictured_changes
from scripts.production.cli_fixture import ImmutableGitSeed
from scripts.production.production_doc import Production, Refusal, read_production
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.production.staff import StaffId
from scripts.production.staff_test_support import (
    foreign_hostname,
    stop_at_staff_write,
    fixture_member,
    fixture_unit_saved_name,
    fixture_worker,
    SharedStaffOwner, StaffTestCase,
    fixture_runtime_id,
    CHECKOUT,
)
from scripts.agents import shutdown, remote, stop_resume, restart, pane_record as staff_pane_record, pane_record, producer_lifecycle, producer_transfer
from scripts.agents.stop_results import StopResult
from scripts.worktree import worktree_links, worktree_records, worktrees

from scripts.production import rename_test_support as support
from scripts.production.rename_test_support import (
    FAIL_GIT_MOVE_INDEX, NEW, OLD, ProductionRenameFixture, RenameDisplays,
)
from scripts.production.rename_rerun_test_support import file_versions, final_files, saved_fixture
from scripts.production.cli_fixture import invoke_cli
from scripts.production.rename_unit_test_support import FolderRenameFixture, FolderSessionFixture, UnitRenameFixture
from scripts.usage import agents_log

class AgentsUsageTests(unittest.TestCase):
    def test_resume_forwards_a_mac_staff_row_through_ssh(self) -> None:
        for kind in ("unit", "showrunner"):
            with self.subTest(kind=kind):
                self._check_mac_resume(kind)

    def _check_mac_resume(self, kind: staff.Kind) -> None:
        host = "Nates-MacBook-Pro-2023"
        row = staff.StaffRow(StaffId("alpha-row"), kind, "alpha", staff.StaffRoot(),
            current_session=StaffId("alpha-session"), worktree=staff.PresentWorktree(host, Path("/mac/alpha")),
            unit_type=staff.UnitDetails("direct") if kind == "unit" else staff.NotUnit())
        record = staff.StaffSnapshot((row,))

        def row_operation(identity: str) -> nullcontext[None]:
            self.assertEqual(identity, row.id)
            self.assertTrue(shutdown.unit_machine_is_local(host))
            return nullcontext()

        def run_ssh(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:6], ["ssh", *peer_reach.ssh_options(), "mac"])
            command = shlex.split(argv[6].partition(";")[0])
            self.assertEqual(command[-6:],
                ["resume", "--here", "--why=retry after exit", "--to=claude 4", "--", row.id])
            with (mock.patch.object(shutdown, "local_machine", return_value=host),
                  mock.patch.object(shutdown, "other_machine", return_value="natedev")):
                code, output, errors = self.invoke(command[2:])
            self.assertEqual((code, errors), (0, ""))
            return subprocess.CompletedProcess(argv, 0, output + f"rc={code}\n", "")

        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.dict(os.environ, shutdown_fixture_configuration(Path(folder))),
              mock.patch.object(shutdown, "local_machine", return_value="natedev"),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(remote, "other_machine", return_value="mac"),
              mock.patch.object(staff, "initial_snapshot", return_value=record),
              mock.patch.object(staff, "row_operation", side_effect=row_operation) as operation,
              mock.patch.object(herdr, "reboot_lock", return_value=nullcontext()),
              mock.patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(row.current_session, "pane", "claude4")) as resume,
              mock.patch.object(subprocess, "run", side_effect=run_ssh) as ssh):
            code, output, errors = self.invoke(["resume", row.name, "--to", "claude 4", "--why", "retry after exit"])
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("Claude is up on claude4", output)
        resume.assert_called_once_with(str(row.id), why="retry after exit", to="claude 4")
        operation.assert_called_once_with(str(row.id))
        ssh.assert_called_once()

    def test_resume_refuses_unknown_or_unreachable_machines(self) -> None:
        cases: tuple[tuple[str, list[str], str, int], ...] = (
            ("", [], "the staff row has no machine", 0),
            ("unlisted-host", [], "unknown machine 'unlisted-host'", 0),
            ("mac", ["--here"], "session is on mac", 0),
            ("mac", [], "cannot reach mac to resume the session", 1),
        )
        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.dict(os.environ, shutdown_fixture_configuration(Path(folder))),
              mock.patch.object(shutdown, "local_machine", return_value="natedev"),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(remote, "other_machine", return_value="mac"),
              mock.patch.object(herdr, "reboot_lock", return_value=nullcontext()),
              mock.patch.object(stop_resume, "resume") as resume):
            for host, flags, message, calls in cases:
                with self.subTest(host=host, flags=flags):
                    location = staff.PresentWorktree(host, Path("/fixture/alpha")) if host else staff.WorktreeUnfilled()
                    row = staff.StaffRow(StaffId("unit-row"), "unit", "alpha", staff.StaffRoot(),
                        current_session=StaffId("alpha-session"), worktree=location, unit_type=staff.UnitDetails("direct"))
                    with (mock.patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))),
                          mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                              ["ssh"], 255, "", "connection refused")) as ssh):
                        code, output, errors = self.invoke(["resume", row.name, *flags])
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn(message, errors)
                    self.assertEqual(ssh.call_count, calls)
            resume.assert_not_called()

    def test_resume_of_a_worker_restores_it_under_its_parent_on_the_parent_machine(self) -> None:
        from scripts.production import worker

        for host, calls in (("natedev", 0), ("mac", 1)):
            with self.subTest(host=host):
                parent = staff.StaffRow(StaffId("unit-row"), "unit", "alpha", staff.StaffRoot(),
                    current_session=StaffId("alpha-session"), worktree=staff.PresentWorktree(host, Path("/fixture/alpha")),
                    unit_type=staff.UnitDetails("direct"))
                child = staff.StaffRow(StaffId("worker-row"), "worker", "p40-tooltip", staff.ReportsTo(parent.id),
                    current_session=StaffId("worker-row"))
                with (tempfile.TemporaryDirectory() as folder,
                      mock.patch.dict(os.environ, shutdown_fixture_configuration(Path(folder))),
                      mock.patch.object(shutdown, "local_machine", return_value="natedev"),
                      mock.patch.object(shutdown, "other_machine", return_value="mac"),
                      mock.patch.object(remote, "other_machine", return_value="mac"),
                      mock.patch.object(herdr, "reboot_lock", return_value=nullcontext()),
                      mock.patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((parent, child))),
                      mock.patch.object(worker, "restore", return_value=worker.ExitCode.OK) as restore,
                      mock.patch.object(stop_resume, "resume") as resume,
                      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                          ["ssh"], 0, "p40-tooltip: restored under alpha\nrc=0\n", "")) as ssh):
                    code, output, errors = self.invoke(["resume", child.id])
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("p40-tooltip: restored under alpha", output)
                self.assertEqual(ssh.call_count, calls)
                if calls:
                    restore.assert_not_called()
                    self.assertEqual(shlex.split(cast(list[str], ssh.call_args.args[0])[6].partition(";")[0])[-2:],
                                     ["--", child.id])
                else:
                    restore.assert_called_once_with(parent.id, only=frozenset({child.id}))
                resume.assert_not_called()

    def test_resume_dwight_retains_the_live_conversation_of_the_first_start(self) -> None:
        configuration = test_stop_resume.profile_switch_configuration()
        with (mock.patch.object(test_stop_resume, "write_config_fixture", write_shutdown_fixture_setting),
              test_stop_resume.producer_first_fixture("claude", configuration=configuration) as world):
            first = test_stop_resume.resume_dwight()
            self.assertIsInstance(first, stop_resume.ClaudeUp, first)
            code, output, errors = self.invoke(["resume", "dwight"])
            self.assertEqual(code, 0, errors + output)
            self.assertIn(world.identity, output)
            row = staff.initial_snapshot().rows[0]
            self.assertEqual((row.name, row.kind, row.current_session), ("dwight", "producer", world.identity))
            self.assertEqual(len(world.arguments), 1)
            self.assertEqual(world.openings, [herdr.NoOpeningPrompt()])

    def test_status_excludes_a_retired_unit_whose_process_still_runs(self) -> None:
        from scripts.agents.test_inventory import InventoryTests, TARGET_LOGIN, UNIT_ID, DESKTOP_ID
        from scripts.whoami.account import Account

        fixture = InventoryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        row = staff.snapshot().by_current_session(UNIT_ID)
        assert row is not None and isinstance(row.worktree, staff.PresentWorktree)
        _ = staff.set_worktree(row.id, staff.RemovedWorktree(row.worktree.machine, row.worktree.path),
                               expected=row.worktree)
        with mock.patch.object(status_entry, "_selected_account", return_value=Account("claude", TARGET_LOGIN, "claude2")):
            code, output, errors = self.invoke(["status", "--here", "--json"])
            self.assertEqual(code, 0, errors)
            report = cast(dict[str, object], json.loads(output))
            observed = cast(list[dict[str, object]], report["sessions"])
            self.assertNotIn(UNIT_ID, {item["session_id"] for item in observed})
            self.assertIn(DESKTOP_ID, {item["session_id"] for item in observed})
            code, output, errors = self.invoke(["status", "--here"])
            self.assertEqual(code, 0, errors)
            self.assertNotRegex(output, rf"(?m)^  \S+ {re.escape(row.name)} · ")
        self.assertIn(UNIT_ID, {item["sessionId"] for item in sessions.live_sessions()})

    def invoke(self, arguments: list[str]) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            try:
                status = shutdown.main(arguments)
            except SystemExit as error:
                self.assertIsInstance(error.code, int)
                status = int(str(error.code))
        return status, output.getvalue(), errors.getvalue()

    def test_duty_list_shows_unknown_duties_after_known_duties(self) -> None:
        identity = StaffId("s00000000001")
        row = staff.StaffRow(identity, "producer", "fixture", staff.StaffRoot(), current_session=identity,
                             unknown_duties=("future-duty", "another-future-duty"))
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((row,))):
            status, output, errors = self.invoke(["duty", "list"])
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(output.splitlines(), [
            *(f"{duty}: no holder" for duty in staff.Duty),
            f"future-duty: fixture ({identity}) (unknown to this copy)",
            f"another-future-duty: fixture ({identity}) (unknown to this copy)",
        ])

    def test_no_arguments_print_the_help_usage_and_exit_zero(self) -> None:
        empty = self.invoke([])
        self.assertEqual(empty[0], 0)
        self.assertEqual(empty, self.invoke(["help"]))
        self.assertTrue(empty[1].startswith("usage: agents"))
        self.assertEqual(empty[2], "")

    def test_transfer_gives_the_name_to_the_producer_transfer(self) -> None:
        with mock.patch.object(producer_transfer, "transfer", return_value=0) as transfer:
            self.assertEqual(self.invoke(["transfer", "brain"])[0], 0)
        self.assertEqual(transfer.call_args_list, [mock.call("brain")])
        with mock.patch.object(producer_transfer, "transfer", side_effect=ValueError("morty: no producer row")):
            code, output, errors = self.invoke(["transfer", "morty"])
        self.assertEqual((code, output), (2, ""))
        self.assertIn("morty: no producer row", errors)

    def test_help_option_prints_the_same_public_usage(self) -> None:
        option = self.invoke(["--help"])
        self.assertEqual(option[0], 0)
        self.assertTrue(option[1].startswith("usage: agents"))
        self.assertEqual(option, self.invoke(["help"]))

        root = Path(__file__).resolve().parents[2]
        status_help = subprocess.run(
            [str(root / "scripts/lib/py"), "-c", """
import runpy
import sys

sys.modules["scripts.agents.producer_lifecycle"] = None
sys.argv = [sys.argv[1], "status", "--help"]
runpy.run_path(sys.argv[0], run_name="__main__")
""", str(root / "scripts/agents/shutdown.py")],
            cwd=root, capture_output=True, text=True, check=False, timeout=30,
        )
        code, output, errors = self.invoke(["status", "--help"])
        self.assertEqual((status_help.returncode, status_help.stdout, status_help.stderr),
                         (code, output, errors))
        self.assertEqual(code, 0)
        self.assertIn("positional arguments:\n  account", output)

        with (mock.patch.object(set_model, "COMMAND", "select-model"),
              mock.patch.object(set_model, "ARGUMENTS", "TARGET MODEL")):
            for arguments in (["--help"], ["status", "--help"]):
                with self.subTest(arguments=arguments):
                    code, output, errors = self.invoke(arguments)
                    self.assertEqual((code, errors), (0, ""))
                    self.assertIn("agents select-model TARGET MODEL", output)

    def test_set_model_reports_usage_for_invalid_options(self) -> None:
        from scripts.accounts import moves

        identity = staff.native_id(fixture_runtime_id("live-option-unit"))
        test_id = fixture_runtime_id("i1716-gomez-8-option-unit")
        for arguments, diagnostic in (
            (["units"], "the following arguments are required: MODEL"),
            (["units", "sol", "--member"], "argument --member: expected one argument"),
            (["units", "sol", "--member", "i1716-00e4a339-5-unit", "--remove-override"],
             "--remove-override needs --member and accepts no model, effort or account"),
            (["producers", "fable", "high", "--account", "claude2"], "--account requires --dry-run"),
            (["units", "sol", "high", "--account", "codex2", "--preview-id", "fixture-preview"],
             "--account requires --dry-run"),
            (["units", "sol", "high", "--account", "codex2", "--request-id", "fixture-request"],
             "--account requires --dry-run"),
            (["units", "--member", identity, "--account", "codex2", "--dry-run"],
             "the following arguments are required: MODEL"),
            (["units", "--member", test_id, "--account", "codex2", "--dry-run"],
             "the following arguments are required: MODEL"),
            (["units", "sol", "--member", identity, "--account", "codex2", "--request-id", "request", "--preview-id", "preview"],
             "--account requires --dry-run"),
            (["units", "sol", "--member", test_id, "--account", "codex2", "--request-id", "request", "--preview-id", "preview"],
             "--account requires --dry-run"),
            (["units", "sol", "--member", "live-option-unit", "--account", "codex2", "--request-id", "request", "--preview-id", "preview"],
             "--account requires --dry-run"),
        ):
            with (self.subTest(arguments=arguments), staff.supplied_snapshot(staff.StaffSnapshot(())),
                  mock.patch.object(staff, "authority_snapshot", side_effect=AssertionError("read the staff authority")),
                  mock.patch.object(moves, "profile_submission_for_request", return_value=None)):
                status, output, errors = self.invoke(["set-model", *arguments])
                self.assertEqual((status, output), (2, ""))
                self.assertTrue(errors.startswith("usage: agents"))
                self.assertIn(diagnostic, errors)

    def test_combined_director_submissions_replay_after_the_reply_is_lost(self) -> None:
        for kind in ("unit", "showrunner", "producer"):
            with self.subTest(kind=kind):
                self.check_combined_director_submission(kind)

    def test_set_model_switch_restores_a_real_peer_revision_for_a_producer_without_a_run(self) -> None:
        from scripts.lib.conf_fixture import APPROVED_MODEL_PROFILES
        from scripts.lib.fixture_test_support import set_up_fixture

        configuration = test_stop_resume.profile_switch_configuration()
        fixture = set_up_fixture(self.addCleanup, test_stop_resume.StopResumeTests(configuration=configuration))
        machine = remote.local_machine()
        name = "i1716-gomez-13-peer-producer"
        member = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, fixture.root))
        member = staff.set_home(member.id, staff.SessionHome(fixture.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        self.assertIsInstance(member.run, staff.NoRun)
        registry = models_registry.registry_path()
        _ = write_registry(registry, {"roles": {f"producer.{name}.model": "claude:opus:high"}},
                           base_text=registry.read_text() + APPROVED_MODEL_PROFILES)
        fixture.select_launch_account("workers", "codex1")
        fixture.set_test_accounts()
        account = accounts.CodexWorkersAccount("codex1", fixture.root / ".codex1")
        peer = test_stop_resume.ProfileSwitchRevision(self)
        with (peer.connected((member,)), mock.patch.object(accounts, "check_profile_switch_account", return_value=account)):
            code, output, errors = self.invoke(["set-model", "producers", "gpt-test", "high", "--member", name])
            self.assertEqual(code, 0, errors or output)
            report = cast(set_model.ModelPreview, json.loads(output))
            self.assertEqual(report.get("status"), "confirmed", report)
            self.assertEqual(peer.preflight_attempts, [frozenset({member.id})])
            _ = peer.assert_revision(report.get("operation_id", ""), (member,))
            published = staff.authority_snapshot().by_id(member.id)
            assert published is not None
            self.assertIsInstance(published.run, staff.NoRun)

    def test_i1716_named_model_command_resumes_its_open_switch_without_a_request_id(self) -> None:
        from scripts.accounts import moves
        from scripts.lib.conf_fixture import APPROVED_MODEL_PROFILES
        from scripts.lib.fixture_test_support import set_up_fixture

        configuration = test_stop_resume.profile_switch_configuration()
        fixture = set_up_fixture(self.addCleanup, test_stop_resume.StopResumeTests(configuration=configuration))
        machine = remote.local_machine()
        name = "i1716-gomez-8-cli-open-switch"
        member = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, fixture.root))
        member = staff.set_home(member.id, staff.SessionHome(fixture.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        registry = models_registry.registry_path()
        _ = write_registry(registry, {"roles": {f"producer.{name}.model": "claude:opus:high"}},
                           base_text=registry.read_text() + APPROVED_MODEL_PROFILES)
        fixture.select_launch_account("workers", "codex1")
        fixture.set_test_accounts()
        destination = staff.native_id(fixture_runtime_id(name + "-destination"))
        account = accounts.CodexWorkersAccount("codex1", fixture.root / ".codex1")
        pane = "w1:p6"
        arguments = ["set-model", "producers", "gpt-test", "high", "--member", name]
        peer = test_stop_resume.ProfileSwitchPeer(fixture.root)
        unreachable = True

        def start(launch: restart.ProfileSwitchLaunch, reserved: str, _client: herdr.Herdr, *,
                  started_at: datetime) -> restart.ProvedSwitchDestination:
            nonlocal unreachable
            if unreachable:
                unreachable = False
                raise OSError("Fixture could not reach the destination pane.")
            proof = restart.ProvedSwitchDestination(destination, reserved, staff.NativeOwnerStart("codex", machine, started_at))
            peer.prove(member.id, proof, launch.home)
            return proof

        with (peer.connected(), mock.patch.object(accounts, "check_profile_switch_account", return_value=account),
              mock.patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(member.current_session, 123)) as stop,
              mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              mock.patch.object(restart, "profile_switch_pane", return_value=pane) as reserve,
              mock.patch.object(fixture.client, "command_terminal", return_value="terminal-w1:p6"),
              mock.patch.object(restart, "start_profile_destination", side_effect=start),
              mock.patch.object(restart, "resume_profile_work", return_value=herdr.PromptSubmitted(datetime.now(timezone.utc)))):
            code, output, errors = self.invoke(arguments)
            self.assertEqual(code, 1, errors or output)
            pending = cast(set_model.ModelPreview, json.loads(output))
            self.assertEqual(pending.get("status"), "pending")
            self.assertIn("Fixture could not reach the destination pane.", pending["reason"])
            claim = moves.read_member_move_claims(member.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim), claim
            self.assertEqual(pending.get("operation_id"), claim.request.operation)

            code, output, errors = self.invoke(arguments)
            self.assertEqual(code, 0, errors or output)

        confirmed = cast(set_model.ModelPreview, json.loads(output))
        self.assertEqual((confirmed.get("status"), confirmed.get("operation_id"), confirmed["request_id"]),
                         ("confirmed", claim.request.operation, pending["request_id"]))
        stop.assert_called_once_with(member.current_session, "claude")
        reserve.assert_called_once()
        self.assertEqual(peer.imports, [(claim.request.operation, member.id)])
        self.assertIs(moves.read_member_move_claims(member.id).admitted, moves.NoAdmittedMemberMove.NONE)
        owner = staff.resolve_owner(staff.authority_snapshot(), member.id)
        assert isinstance(owner, staff.StaffOwner), owner
        self.assertEqual((owner.native_session, owner.family, owner.generation), (destination, "codex", 2))

    def test_account_only_cli_binds_source_and_replays_the_same_move(self) -> None:
        from scripts.accounts import role_map
        from scripts.agents.test_set_model import FakeHerdr, FakePane, SetModelTests, set_fixture_test_route
        from scripts.agents.test_stop_resume import profile_switch_configuration
        from scripts.lib.fixture_test_support import set_up_fixture

        fixture = set_up_fixture(self.addCleanup, SetModelTests())
        configuration = profile_switch_configuration()
        _ = (fixture.registry.parent / "accounts.conf").write_bytes(dict(configuration.files)["accounts.conf"])
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(fixture.root)})))
        _ = self.enterContext(mock.patch.object(role_map, "is_role_map_host", return_value=True))
        set_fixture_test_route(fixture.root, claude="claude2")
        name = "i1716-gomez-2-cli-account"
        row = replace(fixture.member(name), id=staff.native_id(fixture_runtime_id(name + "-staff")),
                      current_session=staff.native_id(fixture_runtime_id(name + "-source")),
                      ownership=staff.RecordedOwnership(1, "claude", remote.local_machine()))
        _ = fixture.row(name, FakePane("claude", "Fixture history", status="Opus 5.5 high",
                                       conversation=row.current_session), member=row)
        home = fixture.root / ".claude1"
        destination = accounts.NamedAccount("claude2", fixture.root / ".claude2")
        operations: list[str] = []
        prove = False
        observed_home = destination.dir

        def account_source(_identity: str, _name: str) -> tuple[Literal["claude"], dict[str, str], list[str]]:
            return "claude", {"CLAUDE_CONFIG_DIR": str(home)}, ["--model", "claude-opus-5-5", "--effort", "high"]

        def move_native(_ids: list[str], target: str, *, operation: str, **_options: object) -> list[stop_resume.ClaudeUp]:
            nonlocal home
            operations.append(operation)
            home = destination.dir
            return [stop_resume.ClaudeUp(row.current_session, name, target)]

        def native_process(_pane: str, _family: str, _timeout: float, *,
                           pane_row: object = None) -> herdr.NativeAgentProcess:
            del pane_row
            thread = row.current_session if prove else "fixture-unproved"
            return herdr.NativeAgentProcess(herdr.EnvironmentThread(thread), "fixture-start",
                                            {"CLAUDE_CONFIG_DIR": str(observed_home)})

        arguments = ("producers", "--member", row.name, "--account", "claude2", "--request-id", name)
        with (mock.patch.object(accounts, "check_profile_switch_account", return_value=destination),
              mock.patch.object(restart, "session_launch", side_effect=account_source),
              mock.patch.object(stop_resume, "move_sessions", side_effect=move_native),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(FakeHerdr, "native_pane_process", side_effect=native_process)):
            preview = fixture.profile_preview(*arguments, "--dry-run", members=(row,))
            self.assertEqual((preview.get("actual_account"), preview["actual_profile"]),
                             ("claude1", {"family": "claude", "model": "claude-opus-5-5", "effort": "high"}))
            submit = (*arguments, "--preview-id", preview["preview_id"])
            for changed, source in ((row, fixture.root / ".claude3"),
                                    (replace(row, ownership=staff.RecordedOwnership(2, "claude", remote.local_machine())), home)):
                home = source
                code, _, errors = fixture.invoke(*submit, absent=(changed,))
                self.assertEqual(code, 2, errors)
                self.assertIn("preview is stale", errors)
            self.assertEqual(operations, [])
            home = fixture.root / ".claude1"
            code, pending, errors = fixture.invoke(*submit, absent=(row,))
            self.assertEqual(code, 1, errors or pending)
            self.assertNotIn("observed_profile", cast(set_model.ModelPreview, json.loads(pending)))
            prove = True
            observed_home = fixture.root / ".claude3"
            code, pending, errors = fixture.invoke(*submit, absent=(row,))
            self.assertEqual(code, 1, errors or pending)
            wrong_account = cast(set_model.ModelPreview, json.loads(pending))
            self.assertNotIn("observed_account", wrong_account)
            self.assertNotIn("observed_profile", wrong_account)
            observed_home = destination.dir
            result = fixture.profile_preview(*submit, members=(row,))
            self.assertEqual((result.get("observed_account"), result.get("observed_profile")),
                             ("claude2", {"family": "claude", "model": "opus-5-5", "effort": "high"}))
            with (mock.patch.object(staff, "local_snapshot", side_effect=AssertionError("read local staff")),
                  mock.patch.object(staff, "initial_snapshot", side_effect=AssertionError("read initial staff")),
                  mock.patch.object(staff, "authority_snapshot", side_effect=AssertionError("read staff authority"))):
                self.assertEqual(fixture.profile_preview(*submit, members=()), result)
            self.assertEqual(operations, [result.get("operation_id")])

    def check_combined_director_submission(self, kind: staff.Kind) -> None:
        from scripts.accounts import moves, role_map
        from scripts.agents.test_set_model import FakeHerdr, SetModelTests, set_fixture_test_route
        from scripts.lib import conf_fixture
        from scripts.lib.fixture_test_support import set_up_fixture

        fixture = set_up_fixture(self.addCleanup, SetModelTests())
        root = fixture.root
        prefix = f"i1716-gomez-2-cli-{kind}-"
        parent = replace(fixture.member(prefix + "parent", "showrunner"), worktree=staff.WorktreeUnfilled(),
                         id=staff.native_id(fixture_runtime_id(prefix + "parent-staff")),
                         current_session=staff.native_id(fixture_runtime_id(prefix + "parent-source")))
        relation = staff.ReportsTo(parent.id) if kind == "unit" else staff.StaffRoot()
        director = replace(fixture.member(prefix + "owner", kind), parent=relation,
                           id=staff.native_id(fixture_runtime_id(prefix + "owner-staff")),
                           current_session=staff.native_id(fixture_runtime_id(prefix + "source")),
                           ownership=staff.RecordedOwnership(1, "claude", remote.local_machine()),
                           worktree=staff.PresentWorktree(remote.local_machine(), root),
                           home=staff.SessionHome(root / ".claude2"))
        if kind == "showrunner":
            director = replace(director, worktree=staff.WorktreeUnfilled(),
                               doc=staff.LiveDoc(remote.local_machine(), root / "showrunner.md"))
        members = (parent, director) if kind == "unit" else (director,)
        source = root / "staff.json"
        write_text_atomic(source, json.dumps({"schema": 2, "rows": [row.to_json() for row in members]}))
        profiles = conf_fixture.APPROVED_MODEL_PROFILES.replace("unit.model=claude:opus:xhigh", "unit.model=claude:opus:high")
        registry_before = fixture.registry.read_text().replace("sol=gpt-6.1-sol", "sol=gpt-6.2-sol") + profiles
        _ = fixture.registry.write_text(registry_before)
        selector = f"{parent.name}/{director.name}" if kind == "unit" else director.name
        request = [kind + "s", "sol", "high", "--member", selector, "--account", "codex2", "--request-id", prefix + "request"]
        destination = staff.native_id(fixture_runtime_id(prefix + "destination"))
        stopped = False
        starts: list[tuple[str, str]] = []
        accepted: list[str] = []
        committed: list[str] = []
        peer = test_stop_resume.ProfileSwitchPeer(root)
        save_result = moves.finish_profile_submission

        def stop_source(identity: str, family: str) -> stop_resume.Stopped:
            nonlocal stopped
            self.assertFalse(stopped)
            self.assertEqual((identity, family), (director.current_session, "claude"))
            self.assertIsInstance(staff.resolve_owner(staff.authority_snapshot(), director.id), staff.OwnerFenced)
            stopped = True
            return stop_resume.Stopped(identity, 12)

        def start_destination(launch: restart.ProfileSwitchLaunch, pane: str, _client: herdr.Herdr, *,
                              started_at: datetime) -> restart.ProvedSwitchDestination:
            self.assertTrue(stopped)
            starts.append((launch.account.label, launch.settings.model))
            claim = moves.read_member_move_claims(director.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim)
            self.assertEqual(claim.request.account, launch.account.label)
            proof = restart.ProvedSwitchDestination(destination, pane,
                staff.NativeOwnerStart(launch.settings.kind, remote.local_machine(), started_at))
            peer.prove(director.id, proof, launch.home)
            return proof

        def accept_work(launch: restart.ProfileSwitchLaunch, owner: staff.StaffRow, _pane: str, prior: staff.StaffRow,
                        family: staff.NativeFamily, operation: str, since: datetime, _client: herdr.Herdr) -> herdr.PromptSubmitted:
            self.assertEqual((owner.current_session, prior.current_session, family), (destination, director.current_session, "claude"))
            self.assertEqual(owner.home, launch.home)
            accepted.append(operation)
            return herdr.PromptSubmitted(since)

        def lose_reply(submission: moves.ProfileSubmission, result: str) -> None:
            save_result(submission, result)
            committed.append(submission.operation_id)
            raise BrokenPipeError("Fixture lost the response after commit.")

        with (peer.connected(), mock.patch.dict(os.environ, {"HOME": str(root), "STAFF_FILE": str(source),
                                           "SHUTDOWN_STATE_DIR": str(root / "shutdown")}),
              mock.patch.object(staff, "is_owner", return_value=True),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              mock.patch.object(accounts, "check_profile_switch_account",
                                return_value=accounts.CodexWorkersAccount("codex2", root / ".codex2")),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr, "row_workspace", return_value="fixture"),
              mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              mock.patch.object(stop_resume, "stop", side_effect=stop_source),
              mock.patch.object(restart, "profile_switch_pane", return_value="fixture:p2"),
              mock.patch.object(FakeHerdr, "command_terminal", return_value="terminal-fixture:p2"),
              mock.patch.object(restart, "start_profile_destination", side_effect=start_destination),
              mock.patch.object(restart, "resume_profile_work", side_effect=accept_work),
              mock.patch.object(pane_launch, "staff_admitted", return_value=director),
              mock.patch.object(moves, "queue_member_move", wraps=moves.queue_member_move) as queued,
              mock.patch.object(models_registry, "apply_profile_edit", wraps=models_registry.apply_profile_edit) as published):
            at = datetime.now(timezone.utc).isoformat()
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture workers.", at))
            set_fixture_test_route(root, claude="claude2")
            members = staff.authority_snapshot().rows
            before = source.read_bytes(), fixture.registry.read_bytes()
            preview = fixture.profile_preview(*request, "--dry-run", members=members)
            self.assertEqual((preview["account"], preview["eligible"]), ("codex2", True))
            self.assertEqual(preview["profile"]["model"], "gpt-6.2-sol")
            self.assertEqual((source.read_bytes(), fixture.registry.read_bytes()), before)
            submitted = [*request, "--preview-id", preview["preview_id"]]
            wrong = ["claude2" if argument == "codex2" else argument for argument in request]
            ineligible = fixture.profile_preview(*wrong, "--dry-run", members=members)
            status, _output, errors = fixture.invoke(*wrong, "--preview-id", ineligible["preview_id"], absent=members)
            self.assertEqual(status, 2, errors)
            self.assertIn("the codex test account is codex2", errors)
            self.assertEqual((source.read_bytes(), fixture.registry.read_bytes()), before)
            stale = registry_before + "\n# Change the preview revision.\n"
            _ = fixture.registry.write_text(stale)
            status, _output, errors = fixture.invoke(*submitted, absent=members)
            self.assertEqual(status, 2, errors)
            self.assertIn("the preview is stale", errors)
            self.assertEqual((source.read_bytes(), fixture.registry.read_text()), (before[0], stale))
            _ = fixture.registry.write_text(registry_before)
            with mock.patch.object(moves, "finish_profile_submission", side_effect=lose_reply):
                status, output, errors = fixture.invoke(*submitted, absent=members)
            self.assertEqual(status, 2, errors or output)
            self.assertIn("Fixture lost the response", errors)
            self.assertIs(moves.read_member_move_claims(director.id).admitted, moves.NoAdmittedMemberMove.NONE)
            _ = source.write_text(json.dumps({"schema": 2, "rows": []}))
            with (mock.patch.object(models_registry, "preview_snapshot", side_effect=AssertionError("replayed the preview")),
                  mock.patch.object(staff, "local_snapshot", side_effect=AssertionError("read local staff")),
                  mock.patch.object(staff, "initial_snapshot", side_effect=AssertionError("read initial staff")),
                  mock.patch.object(staff, "authority_snapshot", side_effect=AssertionError("read staff authority"))):
                status, output, errors = fixture.invoke(*submitted)
                changed = ["codex3" if argument == "codex2" else argument for argument in submitted]
                rejected, _, diagnostic = fixture.invoke(*changed)
            self.assertEqual((status, errors), (0, ""), errors)
            result = cast(set_model.ModelPreview, json.loads(output))
            self.assertEqual((result.get("operation_id"), result.get("status")), (committed[0], "confirmed"))
            self.assertEqual((rejected, diagnostic.strip()),
                             (2, "set-model: the request ID already belongs to a different submission or preview"))
        queued.assert_called_once()
        published.assert_called_once()
        self.assertEqual(starts, [("codex2", preview["profile"]["model"])])
        self.assertEqual(accepted, committed)
        self.assertEqual(peer.imports, [(committed[0], director.id)])

    def test_unknown_command_prints_usage_and_exits_two(self) -> None:
        status, output, errors = self.invoke(["unknown-command"])
        self.assertEqual(status, 2)
        self.assertEqual(output, "")
        usage = self.invoke(["help"])[1]
        self.assertTrue(usage.startswith("usage: agents"))
        self.assertIn(usage, errors)


DIRECTOR = "11111111-1111-1111-1111-111111111111"

RUN_COMMAND = shutdown.retirement_run

SEAT = "22222222-2222-2222-2222-222222222222"

STOP_SESSION = stop_resume.stop

SHUTDOWN_FIXTURE_SETTINGS = {
    "accounts": "trust.folders=\n",
    "staff": """\
# range: 0.001..
operation_lock_seconds=30
# range: 0.001..
remote_seconds=20
producer_workspace=producers
producer_folder_root=~/rust/hanadocs
""",
    "shutdown": """\
# whole: 1..300
stop_grace_seconds=2
# whole: 1..300
kill_grace_seconds=5
# whole: 1..300
move_stop_margin_seconds=3
# range: 5e-324..
start_seconds=20
# range: 5e-324..
opening_prompt_seconds=90
# range: 5e-324..
stay_seconds=10
# range: 0..300
own_pane_shell_seconds=30
# whole: 1..64
worker.stop_attempts=2
# range: 0..3600
resume_check_seconds=180
# range: 5e-324..300
resume_check_interval_seconds=5
""",
    "production": """\
# range: 5e-324..
retire_poll_seconds=0.2
# range: 5e-324..
retire_term_wait_seconds=10
# range: 5e-324..
retire_command_timeout_seconds=900
# whole: 1..
worker.history_bytes=65536
# range: 5e-324..
rename_live_wait_seconds=180
# range: 5e-324..
rename_run_stop_wait_seconds=120
# range: 5e-324..
rename_poll_seconds=1
# range: 5e-324..
rename_command_timeout_seconds=900
# whole: 1..
unit_port_first=15720
# whole: 1..
unit_port_last=15789
# whole: 1..
smoke_port=15790
# whole: 1..
mac_run_port=15710
""",
    "direct": """\
# range: 0.1..0.9
worker_split_ratio=0.667
worker_first_turn_text=Reply with ready. Do not use tools.
# range: 1..600
worker_first_turn_seconds=120
# range: 1..1800
worker_compact_seconds=300
# range: 0.01..600
worker_publish_lock_seconds=15
# range: 1..600
pane_agent_start_seconds=90
# whole: 1..
unit_compact_above_tokens=200000
""",
    "build_folders": """\
# whole: 1..
names.suffix_length=8
# whole: 1..64
names.repository_key_length=8
names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_
roots.system=/tmp
roots.temporary=${TMPDIR}/builds
roots.session=~/session
roots.workspace=~/worktrees
roots.scratch=~/scratch
roots.copies=~/copies
roots.build=~/build
# whole: 1..
folders.unused_days=2
# one of: report, enforce
folders.check=report
patterns.temporary={repository}/{owner}-{purpose}-{suffix}
patterns.tool={purpose}{suffix}
patterns.legacy-unique={purpose}{suffix}
patterns.legacy-stable={purpose}
patterns.editable={repository}-{owner}/{purpose}
patterns.named={showrunner}-{unit}/{work}-{purpose}
patterns.gate={purpose}-{suffix}
patterns.scratch={purpose}-{suffix}
patterns.target={purpose}
# range: 0.001..1
locks.probe_retry_seconds=0.005
# range: 0.001..60
locks.probe_wait_seconds=0.001
# whole: 0..1
seed.enabled=0
# whole: 1..
seed.max_gib=24
# whole: 0..
seed.min_free_gib=350
prefixes.copies-index=copies-index-
""",
    "copies": """\
remote_registry=~/remote-mirrors
# range: 0.001..
wait_seconds=0.01
# range: 5e-324..
git_timeout_seconds=10
# range: 5e-324..
guard_timeout_seconds=10
# whole: 1..
guard_choice_limit=32
owner.verify=verify
""",
    "machines": """\
aliases=natedev mac
# one of: linux, darwin
natedev.platform=linux
natedev.hosts=natedev
# one of: linux, darwin
mac.platform=darwin
mac.hosts=Nates-MacBook-Pro-2023
# range: 1..60
peer.connect_seconds=5
# range: 0..600
peer.not_reached_seconds=60
""",
    "scratch": """\
holds_file=~/.local/state/scratch/holds.json
# whole: 1..
default_life_seconds=86400
# whole: 1..
repo_depth=3
# whole: 1..
suffix_length=6
repo_skip=target node_modules .git
# whole: 1..
record_lock_attempts=3
# whole: 1..
removal_remote_timeout_seconds=30
""",
    "codex_daemon": """\
# range: 0.001..
timeout_seconds=5.0
# range: 0.001..
queue_timeout_seconds=30
agents_slice=app-agents.slice
""",
    "postmaster": """\
# range: 0.001..
wait_seconds=3.0
# range: 0.001..
claim_grace_seconds=15.0
# range: 0.001..
heartbeat_max_age_seconds=2.0
# range: 0.001..
poll_seconds=0.05
""",
    "send": """\
# range: 0.001..
waits_review_seconds=30
# range: 0.001..
delivery_timeout=40
# range: 0.001..
kill_grace=10
# range: 0.001..
user_cancel_timeout=30
# range: 0.001..
check_timeout=20
# range: 0.001..
caller_margin_seconds=15
# range: 0.001..
remote_transport_seconds=30
""",
    "build_steps": """\
names.test-affected=test affected
names.gate=gate
names.integrate=integrate
names.test-all=test all
names.test-modules=test named
prose.gate=the gate
prose.build=release build
""",
    "showrunners": """\
# range: 0..100
threshold_percent=2
# range: 0..
repeat_minutes=30
# range: 0..
stall_minutes=5
""",
    "script_prompts": """\
# whole: 1..
max_records=4096
""",
    "change_review": """\
# text: nonempty path
lists_directory=RENAME_FIXTURE/change-review
# text: nonempty path
review_links_directory=RENAME_FIXTURE/review-links
""",
}


def write_shutdown_fixture_setting(path: Path, overrides: str = "") -> int:
    """Write private fixture settings and apply the requested values."""
    pinned = SHUTDOWN_FIXTURE_SETTINGS.get(path.stem, "")
    defaults = conf_fixture.config_lines(path.name, "", overrides=pinned, settings=conf.settings, decimal=conf.decimal)
    existing = path.read_text() if path.exists() else ""
    lines = conf_fixture.config_lines(path.name, "\n".join(defaults), existing, overrides, settings=conf.settings,
                                     decimal=conf.decimal, explicit=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.write_text("\n".join(lines) + "\n")


def shutdown_fixture_configuration(root: Path) -> dict[str, str]:
    """Supply fixed settings to the shared repository fixtures."""
    root.mkdir(parents=True, exist_ok=True)
    write_session_retries_fixture(root)
    for stem in SHUTDOWN_FIXTURE_SETTINGS:
        destination = root / f"{stem}.conf"
        if not destination.exists():
            overrides = ""
            if stem == "copies":
                overrides = f"remote_registry={root / 'remote-mirrors'}\n"
            elif stem == "change_review":
                overrides = SHUTDOWN_FIXTURE_SETTINGS[stem].replace("RENAME_FIXTURE", str(root))
            _ = write_shutdown_fixture_setting(destination, overrides)
    return {"CONF_DIR": str(root)}


def retirement_copies_environment(root: Path) -> dict[str, str]:
    private = build_copies_test_support.private_copy_config(root, configuration=root)
    # The retirement fixture already selects the staff file and its operation lock.
    environment = {key: value for key, value in private.environment.items() if key != "STAFF_FILE"}
    return {**environment, "HOME": str(root), "SCRATCH_COPIES_ROOT": str(root / "copies")}


def copy_shutdown_fixture_setting(_source: Path, destination: Path) -> Path:
    _ = write_shutdown_fixture_setting(destination)
    return destination


def copy_shutdown_remote_helpers(root: Path, *paths: str) -> Path:
    config = "config/build_folders.conf"
    installed = copy_helpers(root, *(path for path in paths if path != config))
    if config in paths:
        _ = write_shutdown_fixture_setting(installed / config)
    return installed


def fixture_git_environment() -> dict[str, str]:
    """Use private Git settings and ignore the caller's Git repository."""
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TEMPLATE_DIR": "",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "maintenance.auto",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "commit.gpgsign",
        "GIT_CONFIG_VALUE_1": "false",
    }


def setUpModule() -> None:
    unittest.enterModuleContext(foreign_hostname())
    unittest.enterModuleContext(mock.patch.dict(os.environ, {"USER_ZONE": "America/New_York"}))
    isolate_state_home()
    root = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory(prefix="shutdown-config-")))
    environment = {**fixture_git_environment(), **shutdown_fixture_configuration(root)}
    ShutdownStaffFixture.owner_server = SharedStaffOwner(root)
    unittest.addModuleCleanup(ShutdownStaffFixture.owner_server.close)
    unittest.enterModuleContext(mock.patch.dict(os.environ, environment, clear=True))
    _ = unittest.enterModuleContext(mock.patch.object(staff_test_support, "config_environment", shutdown_fixture_configuration))
    _ = unittest.enterModuleContext(mock.patch.object(staff_test_support, "write_config_fixture", write_shutdown_fixture_setting))
    _ = unittest.enterModuleContext(mock.patch.object(build_copies_test_support, "config_environment", shutdown_fixture_configuration))
    _ = unittest.enterModuleContext(mock.patch.object(build_copies_test_support, "write_config_fixture", write_shutdown_fixture_setting))
    _ = unittest.enterModuleContext(mock.patch.object(rename_unit_test_support, "config_environment", shutdown_fixture_configuration))
    _ = unittest.enterModuleContext(mock.patch.object(rename_unit_test_support, "copy_config_file_fixture", copy_shutdown_fixture_setting))
    _ = unittest.enterModuleContext(mock.patch.object(remote_test_support, "copies_environment", retirement_copies_environment))
    _ = unittest.enterModuleContext(mock.patch.object(remote_test_support, "copy_helpers", copy_shutdown_remote_helpers))
    _ = unittest.enterModuleContext(mock.patch.object(PaneWorld, "setup", setup_pinned_panes))

def git(where: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(where), *arguments], check=True, capture_output=True,
                          text=True, env=fixture_git_environment()).stdout.strip()

def session(session_id: str, name: str, pid: int) -> SessionRecord:
    return SessionRecord(pid=pid, sessionId=session_id, name=name, messagingSocketPath="/nonexistent.sock",
                         updatedAt=0, tmux="", formerNames=[])

class NamedModelCommandTests(StaffTestCase):
    def test_a_live_role_or_profile_refuses_a_named_model_edit(self) -> None:
        row = fixture_member("producer", name="fixture-i1716-model-5-producer")
        name = "i1716-model-live-producer"
        _ = staff.rename(row.id, name)
        registry = write_registry(self.root / "models.conf", {"producer_defaults": {"model": "claude:opus:high"}})
        before = registry.read_bytes()
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}):
            for role, selector, flags in (("producers", name, []), ("producers", str(row.id), ["--dry-run"]),
                                          ("astra-designer", "fixture-i1716-design-5", []),
                                          ("astra-reviewer", "fixture-i1716-review-5", ["--dry-run"])):
                with self.subTest(role=role, selector=selector), redirect_stderr(io.StringIO()) as errors:
                    status = shutdown.main(["set-model", role, "opus", "high", "--member", selector, *flags])
                    self.assertEqual(status, 2)
                    self.assertIn("--member requires a test role", errors.getvalue())
                    self.assertEqual(registry.read_bytes(), before)


class RetiredTestStateTests(StaffTestCase):
    def test_retiring_a_test_producer_removes_its_override_and_pins(self) -> None:
        _ = fixture_member("producer", name="morty")
        folder = self.root / "retiring-producer"
        folder.mkdir()
        (folder / "handoff.md").touch()
        member = fixture_member("test_producer", name="retiring-producer",
                                doc=staff.LiveDoc("natedev", folder))
        with (mock.patch.object(producer_lifecycle, "_machinery_stop") as stopped,
              mock.patch.object(staff, "require_stopped"),
              mock.patch.object(update_registration, "question_records_for_document", return_value=[]),
              mock.patch.object(the_list, "records", return_value=[]),
              mock.patch.object(the_list, "require_no_open_producer_items", return_value=nullcontext())):
            self.check_cleanup(member, ["retire", member.name])
        stopped.assert_called_once_with(member)
        self.assertIsNone(staff.authority_snapshot().by_id(member.id))

    def test_retry_cleans_up_a_removed_legacy_test_producer(self) -> None:
        enrolled = fixture_member("test_producer", name="fixture-retiring-producer")
        member = staff_test_support.legacy_producer_fixture(enrolled.id, "codex:sol:high")
        with (mock.patch.object(producer_lifecycle, "_machinery_stop"),
              mock.patch.object(staff, "require_stopped"),
              mock.patch.object(producer_lifecycle, "_require_local"),
              mock.patch.object(producer_lifecycle, "_protect_morty")):
            self.check_cleanup(member, ["retire", member.name], retry=True)
        self.assertIsNone(staff.authority_snapshot().by_id(member.id))

    def test_prune_keeps_a_named_override_without_staff_evidence(self) -> None:
        member = replace(fixture_member("producer", name="live-source"),
                         kind="test_producer", id=staff.native_id(fixture_runtime_id("absent-test-producer")),
                         name="i1716-absent-producer")
        self.check_cleanup(member, ["prune-test-state"], keep_profile=True)

    def test_prune_uses_test_showrunner_retirement_receipts_and_keeps_live_namesakes(self) -> None:
        registry = self.root / "models.conf"
        profile = "claude:opus:high"
        removed = fixture_member("test_showrunner", name="retired-showrunner",
                                 doc=staff.LiveDoc("natedev", self.root / "retired.md"))
        shared = fixture_member("test_showrunner", name="shared-showrunner",
                                doc=staff.LiveDoc("natedev", self.root / "shared.md"))
        enrolled = fixture_member("test_showrunner", name="enrolled-showrunner")
        unit = fixture_member("test_unit", name="enrolled-unit", parent=enrolled.id)
        absent_unit = fixture_runtime_id("absent-test-unit")
        preserved = (f"showrunner.{shared.name}", f"unit.%00/{unit.id}", f"unit.%00{enrolled.id}/prospective")
        stale = (f"showrunner.{removed.name}", f"unit.%00/{absent_unit}", f"unit.%00{removed.id}/prospective")
        _ = registry.write_text("[roles]\n" + "".join(f"{key}={profile}\n" for key in (*preserved, *stale)))
        groups = self.root / "groups.json"
        _ = groups.write_text("{}")
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
              mock.patch.object(role_map, "groups_file", return_value=groups),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              mock.patch.object(shutdown, "release_retirement_groups", return_value=True),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            for row in (removed, shared):
                token = "a" * 32
                original = staff.authority_snapshot()
                staff.remove_showrunner_for_retirement(row, (), token)
                members = shutdown.ShowrunnerCleanupMembers(row, token, ())
                with (mock.patch.object(models_registry, "remove_retired_test_models", side_effect=OSError("registry unavailable")),
                      self.assertRaisesRegex(staff.StaffRefused, "Run agents prune-test-state")):
                    _ = shutdown.finish_showrunner_retirement(shutdown.CompletedShowrunnerCleanup(members), original)
            live = fixture_member("showrunner", name=shared.name)
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"],
                         dict.fromkeys(preserved, profile))
        self.assertEqual(staff.authority_snapshot().by_id(live.id), live)

    def test_prune_removes_only_worker_rows_with_test_pin_evidence(self) -> None:
        _ = fixture_member("producer", name="live-producer")
        test_id = staff.native_id(fixture_runtime_id("retired-test-worker"))
        unknown_id = staff.native_id(fixture_runtime_id("retired-unknown-worker"))
        registry = self.root / "models.conf"
        profiles = {"worker.implement": "codex:sol:high", f"worker.{unknown_id}": "codex:sol:high"}
        _ = write_registry(registry, {"roles": {**profiles, f"worker.{test_id}": "codex:sol:high"}},
                           replace_sections=("assignments",))
        groups = self.root / "groups.json"
        pins = {"codex": {"label": "codex2"}}
        _ = groups.write_text(json.dumps({role_map.TEST_MEMBER_PINS: {test_id: pins}}))
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
              mock.patch.object(role_map, "groups_file", return_value=groups),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
            saved = registry.read_bytes(), groups.read_bytes()
            self.assertEqual(shutdown.main(["prune-test-state"]), 0)
            self.assertEqual((registry.read_bytes(), groups.read_bytes()), saved)
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"], profiles)
        self.assertEqual(json.loads(groups.read_text()), {role_map.TEST_MEMBER_PINS: {}})

    def check_cleanup(self, member: staff.StaffRow, command: list[str], *, retry: bool = False,
                      keep_profile: bool = False) -> None:
        live = replace(fixture_member("producer", name="fixture-live-producer"), name="i1716-live-producer")
        other = fixture_member("producer", name="i1716-enrolled-producer")
        snapshot = staff.authority_snapshot()
        _ = self.staff_file.write_text(replace(snapshot, rows=tuple(
            live if row.id == live.id else row for row in snapshot.rows)).encode())
        registry = self.root / "models.conf"
        retired_key = f"producer.{member.name}"
        live_key = f"producer.{live.name}"
        other_key = f"producer.{other.name}"
        profiles = {"producer": "claude:opus:high", live_key: "claude:opus:high",
                    other_key: "claude:opus:high"}
        _ = write_registry(registry, {"roles": {**profiles, retired_key: "codex:sol:high"}},
                           replace_sections=("assignments",))
        groups = self.root / "groups.json"
        pins = {"claude": {"label": "claude2"}, "codex": {"label": "codex2"}}
        accounts_before = {
            "producers": "claude2", role_map.LIVE_MEMBER_PINS: {live.id: pins, member.id: pins},
            role_map.TEST_MEMBER_PINS: {member.id: pins, other.id: pins, live.id: pins},
        }
        _ = groups.write_text(json.dumps(accounts_before))
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
              mock.patch.object(role_map, "groups_file", return_value=groups),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            if retry:
                with mock.patch.object(models_registry, "remove_retired_test_models",
                                       side_effect=OSError("registry unavailable")):
                    self.assertNotEqual(shutdown.main(command), 0)
                self.assertIsNone(staff.authority_snapshot().by_id(member.id))
            self.assertEqual(shutdown.main(command), 0, output.getvalue() + errors.getvalue())
        saved = models_registry.parse_registry(registry.read_text())["roles"]
        if keep_profile:
            self.assertEqual(saved[retired_key], "codex:sol:high")
        else:
            self.assertNotIn(retired_key, saved)
        for key, value in profiles.items():
            self.assertEqual(saved[key], value)
        self.assertEqual(json.loads(groups.read_text()), {
            **accounts_before, role_map.TEST_MEMBER_PINS: {other.id: pins, live.id: pins},
        })


@final
class MoveTests(unittest.TestCase):
    def test_session_delegates_once_with_the_reason_and_preserves_the_result(self) -> None:
        with mock.patch.object(accounts, "main", return_value=1) as move:
            code = shutdown.main(["move", "TEST-nightly-review", "claude 2", "--why", "weekly limit"])
        self.assertEqual(code, 1)
        move.assert_called_once_with(["move", "TEST-nightly-review", "claude2", "--why", "weekly limit"])

    def test_group_and_preview_delegate_to_the_same_accounts_command(self) -> None:
        for group in ("units", "showrunners"):
            for preview in (False, True):
                with self.subTest(group=group, preview=preview), mock.patch.object(
                        accounts, "main", return_value=0) as move:
                    argv = ["move", group, "claude1"] + (["--dry-run"] if preview else [])
                    self.assertEqual(shutdown.main(argv), 0)
                move.assert_called_once_with(argv)

    def test_session_id_preview_keeps_the_reason_output_and_error(self) -> None:
        identity = "11111111-2222-4333-8444-555555555555"

        def move(arguments: list[str]) -> int:
            self.assertEqual(arguments, ["move", identity, "claude2", "--dry-run", "--why", "TEST reason"])
            print("TEST move report")
            print("TEST move anomaly", file=sys.stderr)
            return 2

        with (mock.patch.object(accounts, "main", side_effect=move) as delegated,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
            code = shutdown.main(["move", identity, "claude 2", "--dry-run", "--why", "TEST reason"])
        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "TEST move report\n")
        self.assertEqual(errors.getvalue(), "TEST move anomaly\n")
        self.assertEqual(delegated.call_count, 1)


SETUP_PANES = PaneWorld.setup


def setup_pinned_panes(world: PaneWorld, test: StaffTestCase) -> None:
    with mock.patch.object(test_worker_panes, "write_config_fixture", write_shutdown_fixture_setting):
        SETUP_PANES(world, test)


class ShutdownStaffFixture(StaffTestCase):
    owner_server: ClassVar[SharedStaffOwner]

    @cached_property
    @override
    def shared_owner(self) -> SharedStaffOwner:
        return self.owner_server


class ShutdownRepositoryFixture(unittest.TestCase):
    repository_root: ClassVar[Path]
    repository_snapshot: ClassVar[Path]
    snapshot_available: ClassVar[bool] = False
    root: Path = Path()
    checkout: Path = Path()
    worktree: Path = Path()
    doc: Path = Path()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        folder = cls.enterClassContext(tempfile.TemporaryDirectory(prefix="shutdown-repository-"))
        cls.repository_root = Path(folder).resolve() / "case"
        cls.repository_snapshot = cls.repository_root.with_name("snapshot")
        cls.repository_root.mkdir()
        builder = cls()
        builder.root = cls.repository_root
        with mock.patch.dict(os.environ, {"HOME": str(builder.root)}):
            builder.build_repository()
        _ = shutil.copytree(cls.repository_root, cls.repository_snapshot)
        shutil.rmtree(cls.repository_root)
        cls.snapshot_available = True
        cls.addClassCleanup(setattr, cls, "snapshot_available", False)

    def bind_repository(self) -> None:
        self.checkout = self.root / "checkout"
        self.worktree = self.root / "alpha-wt"
        self.doc = self.checkout / "alpha-production.md"

    def restore_repository(self) -> None:
        cls = type(self)
        if cls.snapshot_available:
            cls.snapshot_available = False
            self.addCleanup(setattr, cls, "snapshot_available", True)
            self.root = cls.repository_root
            self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
            _ = shutil.copytree(cls.repository_snapshot, self.root)
            self.bind_repository()
        else:
            # Nested fixtures need separate roots to preserve the outer repository.
            self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
                self.build_repository()

    def build_repository(self) -> None:
        raise NotImplementedError


class RetireUnitTests(ShutdownRepositoryFixture):
    def test_unit_retirement_hands_over_its_duty_before_cleanup_and_retries(self) -> None:
        record = staff.snapshot()
        unit = record.by_id(self.unit_staff_id)
        assert unit is not None
        parent = record.parent_of(unit)
        assert parent is not None
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, unit.id)
        before = self.staff.staff_file.read_bytes()
        code, output = self.retire()
        self.assertNotEqual(code, 0, output)
        self.assertIn(duty.value, output)
        self.assertIn(f"showrunner {parent.name} ({parent.id})", output)
        self.assertIn(f"agents retire {unit.id} --duty-to {parent.id}", output)
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual(self.stops(), [])
        with mock.patch.object(shutdown, "retirement_list_ownership", side_effect=OSError("fixture check failed")):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 1, output)
        self.assertIn("fixture check failed", output)
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertFalse(shutdown.retirement_journal(unit).exists())
        with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=OSError("fixture interrupted retirement")):
            code, output = self.retire("--duty-to", parent.id)
        self.assertNotEqual(code, 0, output)
        self.assertIn("fixture interrupted retirement", output)
        self.assertEqual(staff.by_id(unit.id), unit)
        holder = replace(parent, duties=(duty,))
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), holder)
        with mock.patch.object(shutdown, "retirement_production_of", return_value=read_production(holder)):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(unit.id))
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), holder)

    def test_showrunner_retirement_requires_and_moves_its_duty(self) -> None:
        document = self.root / "old-show.md"
        _ = document.write_text("# Old show\n", encoding="utf-8")
        row = fixture_member("showrunner", name="old-show", doc=staff.LiveDoc("natedev", document))
        producer = fixture_member("producer", name="cleaner")
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        before = self.staff.staff_file.read_bytes()
        code, output = self.retire(reference=row.id)
        self.assertNotEqual(code, 0, output)
        self.assertIn(duty.value, output)
        self.assertIn(f"producer {producer.name} ({producer.id})", output)
        self.assertIn(f"agents retire {row.id} --duty-to {producer.id}", output)
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual(self.stops(), [])
        code, output = self.retire("--duty-to", producer.name, reference=row.id)
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), replace(producer, duties=(duty,)))

    remote_protection_document: Path | None = None
    @cached_property
    def pane_world(self) -> PaneWorld:
        return PaneWorld()

    def test_retirement_retains_the_checkout_and_row_when_publication_is_held(self) -> None:
        before = self.staff.staff_file.read_bytes()
        with mock.patch.object(build_folders, "hold_checkout_publication",
                               side_effect=BlockingIOError("publication name is held")) as hold:
            code, output = self.retire()
        hold.assert_called_once_with(self.worktree)
        self.assertEqual(code, 0, output)
        self.assertIn("publication name is held", output)
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.staff.staff_file.read_bytes(), before)

    def test_showrunner_retirement_names_the_directors_that_block_it(self) -> None:
        unit = staff.by_id(self.unit_staff_id)
        assert unit is not None and isinstance(unit.parent, staff.ReportsTo)
        _ = fixture_member("unit", name="beta", parent=unit.parent.id)
        parent = fixture_member("showrunner", name="parent-production")
        child = fixture_member("showrunner", name="child-production", parent=parent.id)
        unknown = fixture_member("showrunner", name="unknown-machine")
        before = self.staff.staff_file.read_bytes()
        for scenario, reference, messages in (
            ("two active units", unit.parent.id, ("Retire or transfer these units first: alpha, beta.",)),
            ("child showrunner", parent.name, (f"Detach or retire these child showrunners first: {child.name}.",)),
            ("a shared bare name", "alpha", (unit.id, unit.parent.id, "Use a staff ID")),
            ("unknown session machine", unknown.name, ("the showrunner's session machine is unknown",)),
        ):
            with self.subTest(scenario=scenario):
                code, output = self.retire(reference=reference)
                self.assertNotEqual(code, 0, output)
                for message in messages:
                    self.assertIn(message, output)
                self.assertEqual(self.staff.staff_file.read_bytes(), before)
                self.assertEqual(self.stops(), [])

    def test_showrunner_retirement_checks_and_removes_its_old_unit_records(self) -> None:
        for scenario in ("unmerged local tip", "merged tips", "child changes before removal", "child cleanup remains pending"):
            with self.subTest(scenario=scenario), ExitStack() as cleanup:
                case = RetireUnitTests()
                _ = cleanup.callback(case.doCleanups)
                case.setUp()
                case.park_without_worktree()
                _ = case.stop_session(DIRECTOR)
                _ = case.stop_session(SEAT)
                record = staff.snapshot()
                unit = record.by_id(case.unit_staff_id)
                assert unit is not None
                parent = record.parent_of(unit)
                assert parent is not None
                workers = record.find(kind="worker", parent=unit.id)
                branch_refusals = shutdown.retired_branch_refusals

                def rename_before_removal(checked: shutdown.RetiringUnit, tips: merged_branch.BranchTips,
                                          targets: merged_branch.BranchTips, *,
                                          settings: conf.ConfigRead) -> list[str]:
                    reasons = branch_refusals(checked, tips, targets, settings=settings)
                    _ = staff.rename(checked.staff_member.id, "renamed-alpha")
                    return reasons

                if scenario == "unmerged local tip":
                    _ = git(case.checkout, "checkout", "alpha-branch")
                    _ = (case.checkout / "work.txt").write_text("Unmerged unit work\n", encoding="utf-8")
                    _ = git(case.checkout, "commit", "-qam", "Unmerged unit work")
                    _ = git(case.checkout, "checkout", "main")
                if scenario == "child changes before removal":
                    _ = cleanup.enter_context(mock.patch.object(shutdown, "retired_branch_refusals", rename_before_removal))
                with copies.standing(str(unit.id), case.checkout, copies.CommittedSource("HEAD")) as tree:
                    kept_file = tree / case.doc.name
                    contents = kept_file.read_bytes()
                    first_stop = len(case.stops())
                    before = case.staff.staff_file.read_bytes()
                    local_refs = git(case.checkout, "for-each-ref")
                    origin_refs = git(case.root / "origin.git", "for-each-ref")
                    if scenario == "child cleanup remains pending":
                        seed = ImmutableGitSeed.create(case.root / "child-source", "main", "Fixture",
                                                       "fixture@example.invalid", {"work.txt": "child copy\n"})
                        with registered_workspace(unit.id, seed.checkout, "HEAD", name="child", branch="child") as workspace:
                            code, output = case.retire(reference=parent.id)
                            self.assertNotEqual(code, 0, output)
                            self.assertIn("cleanup pending", output)
                            current = staff.authority_snapshot()
                            self.assertIsNone(current.by_id(unit.id))
                            self.assertEqual(current.by_id(parent.id), parent)
                            receipt = current.retirement_cleanup.get(unit.id)
                            self.assertIsInstance(receipt, staff.RetiredUnitCopyCleanup)
                            self.assertEqual(case.stops()[first_stop:], [])
                        code, output = case.retire(reference=parent.id)
                        self.assertIn(f"removed {workspace}", output)
                        self.assertNotIn(unit.id, staff.authority_snapshot().retirement_cleanup)
                        self.assertFalse(workspace.exists())
                    else:
                        code, output = case.retire(reference=parent.id)
                    current = staff.authority_snapshot()
                    if scenario == "unmerged local tip":
                        self.assertNotEqual(code, 0, output)
                        self.assertIn(unit.name, output)
                        self.assertIn("unmerged", output)
                        self.assertEqual(case.staff.staff_file.read_bytes(), before)
                        self.assertEqual(case.stops()[first_stop:], [])
                    elif scenario == "child changes before removal":
                        self.assertNotEqual(code, 0, output)
                        self.assertIn(f"{parent.name}: cannot remove retired unit {unit.name} ({unit.id}).", output)
                        self.assertIn(f"Run agents retire {unit.id} again.", output)
                        self.assertNotIn("Traceback", output)
                        self.assertEqual(current.by_id(parent.id), parent)
                        self.assertEqual(current.by_id(unit.id), replace(unit, name="renamed-alpha", former_names=(unit.name,)))
                        self.assertEqual(case.stops()[first_stop:], [])
                    else:
                        self.assertEqual(code, 0, output)
                        self.assertIsNone(current.by_id(parent.id))
                        self.assertIsNone(current.by_id(unit.id))
                        self.assertEqual(current.find(kind="worker", parent=unit.id), [])
                        for worker in workers:
                            self.assertIsNone(current.by_id(worker.id))
                        self.assertEqual(case.stops()[first_stop:], [["stop_resume.stop", parent.current_session]])
                    self.assertEqual(git(case.checkout, "for-each-ref"), local_refs)
                    self.assertEqual(git(case.root / "origin.git", "for-each-ref"), origin_refs)
                    self.assertEqual(kept_file.read_bytes(), contents)

    def test_showrunner_retirement_stops_its_workers_and_keeps_the_production_files(self) -> None:
        merge_tip = git(self.checkout, "rev-parse", "main")
        origin_tip = git(self.root / "origin.git", "rev-parse", "main")
        unit = staff.by_id(self.unit_staff_id)
        assert unit is not None
        workers = staff.snapshot().find(kind="worker", parent=self.unit_staff_id)
        world = self.pane_world
        process_root = self.root / "showrunner-processes"

        def read_process(pid: int) -> process_start.ProcessStart:
            return process_start.proc_table_start(pid, process_root)

        def read_agent_start(pid: int) -> str | None:
            observed = read_process(pid)
            return observed.start if isinstance(observed, process_start.Started) else None

        def read_agent_session(config_dir: str, pid: int) -> str:
            self.assertEqual(config_dir, str(self.config))
            return world.processes[pid].current_identity

        def read_agent_environment(pid: int) -> dict[str, str]:
            return {**world.processes[pid].environment, "CLAUDE_CONFIG_DIR": str(self.config)}

        def stop_fixture_process(identity: str, kind: str = "", *,
                                 codex: herdr.CodexConversations | None = None) -> StopResult:
            del kind, codex
            return self.stop_session(identity)

        _ = self.enterContext(mock.patch.object(process_start, "process_start", side_effect=read_process))
        _ = self.enterContext(mock.patch.object(sessions, "process_start", side_effect=read_agent_start))
        _ = self.enterContext(mock.patch.object(pane_record, "_process_environment", side_effect=read_agent_environment))
        _ = self.enterContext(mock.patch.object(pane_record, "_account_local_conversation", side_effect=read_agent_session))
        _ = self.enterContext(mock.patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, ())))
        _ = self.enterContext(mock.patch.object(stop_resume, "stop", STOP_SESSION))
        _ = self.enterContext(mock.patch.object(stop_resume, "_stop", side_effect=stop_fixture_process))

        def process_stat(pid: int) -> Path:
            return process_root / str(pid) / "stat"

        def publish_process(pid: int) -> str:
            path = process_stat(pid)
            path.parent.mkdir(parents=True, exist_ok=True)
            start = str(pid * 10)
            _ = path.write_text(f"{pid} (fixture) S " + "0 " * 18 + f"{start}\n", encoding="utf-8")
            return start

        def publish_pane(member: staff.StaffRow, pane: str, *, live: bool = True, tab: str = "w2:t2",
                         publish: bool = True) -> None:
            world.add(member, pane, live=live, workspace="w2", tab=tab)
            world.shells[pane] = 998300 + int(pane.rsplit(":p", 1)[1])
            _ = publish_process(world.shells[pane])
            if publish:
                world.record(member, pane)
            if live:
                pid = world.foreground[pane][0]
                started = publish_process(pid)
                if publish:
                    entry = pane_record.read_strict(world.session)[pane]
                    entry["pid"], entry["proc_start"] = pid, started
                    pane_record.write(world.session, entry)

        pane_path = pane_record.record_path(world.session)
        owned_panes = {"w2:p1", "w2:p2"}

        def read_owned_publications() -> dict[str, pane_launch.PaneLaunch]:
            return {pane: entry for pane, entry in pane_record.read_strict(world.session).items() if pane in owned_panes}

        def remove_fixture_panes() -> None:
            for pane in tuple(world.locations):
                if pane != "w1:p2":
                    world.remove_pane(pane)
            for pane in tuple(world.shells):
                if pane.startswith("w2:"):
                    del world.shells[pane]

        for scenario, machine in (("stop creates the showrunner publication", remote.local_machine()),
                                  ("local", remote.local_machine()), ("remote", "mac"),
                                  ("retry", remote.local_machine())):
            with self.subTest(scenario=scenario), ExitStack() as patches:
                name = scenario.replace(" ", "-")
                doc = self.checkout / f"{name}-production.md"
                document = self.doc.read_bytes()
                _ = doc.write_bytes(document)
                owner = fixture_member("showrunner", name=f"{name}-production", doc=staff.LiveDoc(machine, doc))
                worker = fixture_member("worker", name="reviewer", parent=owner.id)
                publish_pane(owner, "w2:p1", publish=scenario != "stop creates the showrunner publication")
                publish_pane(worker, "w2:p2")
                self.claude.extend([session(owner.current_session, owner.name, 4201),
                                    session(worker.current_session, worker.name, 4202)])
                first_stop = len(self.stops())
                if scenario == "remote":
                    _ = patches.enter_context(mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call))
                if scenario == "stop creates the showrunner publication":
                    self.assertNotIn("w2:p1", read_owned_publications())
                    close = world.close_tab_confirmed

                    def close_after_publication(pane: str, *, target: str = "", terminal: str = "") -> bool:
                        if pane == "w2:p1":
                            self.assertTrue(read_owned_publications()[pane].get("ended"))
                        return close(pane, target=target, terminal=terminal)

                    _ = patches.enter_context(mock.patch.object(world, "close_tab_confirmed", side_effect=close_after_publication))
                if scenario == "retry":
                    with mock.patch.object(staff, "finish_unit_retirement", side_effect=OSError("fixture receipt write failed")):
                        code, output = self.retire(reference=owner.name)
                    self.assertNotEqual(code, 0, output)
                    self.assertIn(f"Run agents retire {owner.id} again.", output)
                    self.assertIsNone(staff.by_id(owner.id))
                    self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                    code, output = self.retire(reference=str(owner.id))
                else:
                    code, output = self.retire(reference=owner.name)
                self.assertEqual(code, 0, output)
                current = staff.authority_snapshot()
                self.assertIsNone(current.by_id(owner.id))
                self.assertIsNone(current.by_id(worker.id))
                self.assertNotIn(owner.id, current.retirement_cleanup)
                self.assertEqual(current.by_id(self.unit_staff_id), unit)
                self.assertEqual(current.find(kind="worker", parent=self.unit_staff_id), workers)
                self.assertCountEqual(self.stops()[first_stop:], [
                    ["stop_resume.stop", owner.current_session],
                    ["stop_resume.stop", worker.current_session],
                ])
                self.assertEqual({pane["pane_id"] for pane in self.pane_world.panes()}, {"w1:p2"})
                self.assertEqual(read_owned_publications(), {})
                self.assertEqual(doc.read_bytes(), document)
                self.assertEqual(git(self.checkout, "rev-parse", "main"), merge_tip)
                self.assertEqual(git(self.root / "origin.git", "rev-parse", "main"), origin_tip)

        for scenario in ("retry after stop changes publications", "retry keeps a resumed publication",
                         "retry after a publication write is interrupted"):
            with self.subTest(scenario=scenario), ExitStack() as cleanup:
                _ = cleanup.callback(remove_fixture_panes)
                name = scenario.replace(" ", "-")
                doc = self.checkout / f"{name}.md"
                _ = doc.write_bytes(self.doc.read_bytes())
                owner = fixture_member("showrunner", name=name, doc=staff.LiveDoc(remote.local_machine(), doc))
                worker = fixture_member("worker", name="reviewer", parent=owner.id)
                publish_pane(owner, "w2:p1")
                publish_pane(worker, "w2:p2")
                self.claude.extend([session(owner.current_session, owner.name, 4201),
                                    session(worker.current_session, worker.name, 4202)])
                before = read_owned_publications()

                if scenario == "retry after a publication write is interrupted":
                    publish = atomic_file.write_text_atomic

                    def interrupt_after_publish(path: Path, content: str, *, new_file_mode: int | None = None,
                                                before_replace: Callable[[], None] | None = None) -> None:
                        publish(path, content, new_file_mode=new_file_mode, before_replace=before_replace)
                        if path == pane_path:
                            raise KeyboardInterrupt("fixture interruption after publication")

                    with (mock.patch.object(atomic_file, "write_text_atomic", side_effect=interrupt_after_publish),
                          self.assertRaisesRegex(KeyboardInterrupt, "fixture interruption after publication")):
                        _ = self.retire(reference=owner.name)
                    self.assertNotEqual(read_owned_publications()["w2:p1"]["written_at"], before["w2:p1"]["written_at"])
                else:
                    with mock.patch.object(world, "close_tab_confirmed", side_effect=OSError("fixture pane close failed")):
                        code, output = self.retire(reference=owner.name)
                    self.assertNotEqual(code, 0, output)
                    self.assertIn("fixture pane close failed", output)
                    after = read_owned_publications()
                    for pane in owned_panes:
                        self.assertNotEqual(after[pane]["written_at"], before[pane]["written_at"])
                        self.assertTrue(after[pane].get("ended"))
                self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)

                remaining: dict[str, pane_launch.PaneLaunch] = {}
                if scenario == "retry keeps a resumed publication":
                    resumed = read_owned_publications()["w2:p2"]
                    resumed["ended"] = False
                    pane_record.write(world.session, resumed)
                    remaining["w2:p2"] = resumed
                code, output = self.retire(reference=owner.id)
                self.assertEqual(code, 0, output)
                self.assertNotIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                self.assertEqual({pane["pane_id"] for pane in world.panes()}, {"w1:p2"})
                self.assertEqual(read_owned_publications(), remaining)

        for scenario, machine in (
            ("two published idle worker panes", remote.local_machine()),
            ("a stale publication points to an unrelated idle shell", remote.local_machine()),
            ("retry from the peer", "mac"),
            ("receipt without a session host journal", "mac"),
            ("restart record write fails", remote.local_machine()),
            ("timer removal fails", remote.local_machine()),
        ):
            with self.subTest(scenario=scenario), ExitStack() as cleanup:
                _ = cleanup.callback(remove_fixture_panes)
                name = scenario.replace(" ", "-")
                doc = self.checkout / f"{name}.md"
                _ = doc.write_bytes(self.doc.read_bytes())
                owner = fixture_member("showrunner", name=name, doc=staff.LiveDoc(machine, doc))
                worker = fixture_member("worker", name="reviewer", parent=owner.id)
                publish_pane(owner, "w2:p1")
                two_idle_panes = scenario == "two published idle worker panes"
                stale_publication = scenario == "a stale publication points to an unrelated idle shell"
                publish_pane(worker, "w2:p2", live=not two_idle_panes)
                self.claude.append(session(owner.current_session, owner.name, 4201))
                if two_idle_panes:
                    publish_pane(worker, "w2:p3", live=False, tab="w2:t3")
                    publish_pane(owner, "w2:p4", live=False, tab="w2:t4")
                elif stale_publication:
                    process_stat(world.foreground["w2:p2"][0]).unlink()
                    world.remove_pane("w2:p2")
                    world.add(unit, "w2:p2", live=False, terminal="unrelated-terminal", workspace="w2", tab="w2:t2")
                    world.shells["w2:p2"] = 998500
                    _ = publish_process(world.shells["w2:p2"])
                else:
                    self.claude.append(session(worker.current_session, worker.name, 4202))
                if two_idle_panes or stale_publication:
                    before_staff = staff.record_path().read_bytes()
                    before_panes = world.panes()
                    before_stops = self.stops()
                    before_publications = pane_record.read_strict(world.session)
                    code, output = self.retire(reference=owner.name)
                    self.assertNotEqual(code, 0, output)
                    self.assertEqual(staff.record_path().read_bytes(), before_staff)
                    self.assertEqual(world.panes(), before_panes)
                    self.assertEqual(self.stops(), before_stops)
                    self.assertEqual(pane_record.read_strict(world.session), before_publications)
                    self.assertIn(f"{world.session}:w2:p2", output)
                    if two_idle_panes:
                        self.assertIn(f"{world.session}:w2:p3", output)
                    self.assertIn("Close these panes, then retire again.", output)
                    continue
                restart_ids = [str(owner.id), str(worker.id)]
                timer = Path(os.environ["NOTIFIER_STATE_DIR"]) / f"showrunner-{owner.id}"
                if machine == "mac":
                    with mock.patch.object(staff, "finish_unit_retirement", side_effect=OSError("fixture receipt write failed")):
                        code, output = self.remote_call(["retire", owner.name])
                    self.assertNotEqual(code, 0, output)
                    self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                    if scenario == "receipt without a session host journal":
                        peer_journal = self.root / "remote-shutdown/retire-worktrees" / f"{owner.id}.json"
                        peer_journal.unlink()
                    with mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call):
                        code, output = self.retire(reference=owner.id)
                    if scenario == "receipt without a session host journal":
                        self.assertNotEqual(code, 0, output)
                        self.assertIn("cleanup facts are missing", output)
                        self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                        continue
                else:
                    with ExitStack() as failures:
                        if scenario == "restart record write fails":
                            shutdown_record.update(started=[], pending=restart_ids)
                            def fail_restart_write(path: Path, content: str) -> None:
                                self.assertIsInstance(staff.worktree_write_lock_status(), staff.StaffWorktreeWriteAvailable)
                                raise OSError(f"fixture restart record write failed at {path} for {content.strip()}")
                            _ = failures.enter_context(mock.patch.object(shutdown_record, "write_text_atomic",
                                side_effect=fail_restart_write))
                        else:
                            timer.mkdir()
                            _ = (timer / "conf").write_text(f"TARGET=session:{owner.id}\n", encoding="utf-8")
                            def fail_timer(argv: list[str], cwd: Path | None = None, *,
                                           settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                                           ) -> subprocess.CompletedProcess[str]:
                                if Path(argv[0]).name == "notifier.sh":
                                    raise OSError("fixture timer removal failed")
                                return self.fake_run(argv, cwd, settings=settings)
                            _ = failures.enter_context(mock.patch.object(shutdown, "retirement_run", side_effect=fail_timer))
                        code, output = self.retire(reference=owner.name)
                    code_before_retry, output_before_retry = code, output
                    self.assertNotEqual(code_before_retry, 0, output_before_retry)
                    self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                    if scenario == "restart record write fails":
                        self.assertIn("fixture restart record write failed", output_before_retry)
                        self.assertTrue(set(restart_ids) <= set(shutdown_record.read()))
                    code, output = self.retire(reference=owner.id)
                self.assertEqual(code, 0, output)
                self.assertNotIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                self.assertEqual(read_owned_publications(), {})
                if scenario == "restart record write fails":
                    self.assertFalse(set(restart_ids) & set(shutdown_record.read()))
                elif scenario == "timer removal fails":
                    self.assertEqual(list(timer.glob("*")), [])

        for member, behavior in (
            ("worker", "terminal was replaced"),
            ("showrunner", "terminal was replaced"),
            ("worker", "idle terminal moved"),
            ("showrunner", "idle terminal moved"),
            ("worker", "terminal moved with live work"),
            ("worker", "terminal moved with unreadable process evidence"),
        ):
            with self.subTest(scenario=f"{member} {behavior}"), ExitStack() as cleanup:
                _ = cleanup.callback(remove_fixture_panes)
                name = f"{member} {behavior}".replace(" ", "-")
                doc = self.checkout / f"{name}.md"
                _ = doc.write_bytes(self.doc.read_bytes())
                owner = fixture_member("showrunner", name=name, doc=staff.LiveDoc(remote.local_machine(), doc))
                worker = fixture_member("worker", name="reviewer", parent=owner.id)
                publish_pane(owner, "w2:p1")
                publish_pane(worker, "w2:p2")
                self.claude.extend([session(owner.current_session, owner.name, 4201),
                                    session(worker.current_session, worker.name, 4202)])
                old = "w2:p2" if member == "worker" else "w2:p1"
                replaced = behavior == "terminal was replaced"
                two_live_panes = member == "worker" and behavior == "idle terminal moved"
                with ExitStack() as failures:
                    _ = failures.enter_context(mock.patch.object(world, "close_tab_confirmed",
                        side_effect=OSError("fixture pane close failed")))
                    if two_live_panes:
                        publish_pane(worker, "w2:p4", tab="w2:t4")
                    if replaced or two_live_panes:
                        exit_pane = old if replaced else "w2:p4"
                        remove_staff = staff.remove_showrunner_for_retirement

                        def remove_staff_as_one_process_exits(
                            row: staff.StaffRow, workers: Sequence[staff.StaffRow], token: str,
                        ) -> None:
                            remove_staff(row, workers, token)
                            pid = world.foreground[exit_pane][0]
                            if replaced:
                                exited = world.processes[pid].current_identity
                                self.claude = [item for item in self.claude if item["sessionId"] != exited]
                            process_stat(pid).unlink()
                            world.end_agent(exit_pane)

                        _ = failures.enter_context(mock.patch.object(staff, "remove_showrunner_for_retirement",
                            side_effect=remove_staff_as_one_process_exits))
                    code, output = self.retire(reference=owner.name)
                self.assertNotEqual(code, 0, output)
                self.assertIn("fixture pane close failed", output)
                self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                journal = shutdown.retirement_journal(owner)
                before_journal = journal.read_bytes()
                terminal = str(world.locations[old]["terminal_id"])
                shell = world.shells[old]
                world.remove_pane(old)
                world.add(unit, old, live=False, terminal="replacement-terminal", workspace="w2", tab="w2:t2")
                world.shells[old] = 998500
                moved = "w2:p3"
                if replaced:
                    process_stat(shell).unlink()
                else:
                    world.add(unit, moved, live=False, terminal=terminal, workspace="w2", tab="w2:t3")
                    world.shells[moved] = shell
                    world.record(unit, old)
                replacement_publication = pane_record.read_strict(world.session)[old]
                if behavior == "terminal moved with live work":
                    world.activate(unit.current_session, moved, "claude")
                elif behavior == "terminal moved with unreadable process evidence":
                    _ = process_stat(shell).write_text("unreadable", encoding="utf-8")

                code, output = self.retire(reference=owner.id)
                self.assertEqual(world.locations.get(old, {}).get("terminal_id"), "replacement-terminal")
                self.assertIn(f"{old}: terminal identity changed", output)
                if behavior in ("terminal moved with live work", "terminal moved with unreadable process evidence"):
                    self.assertNotEqual(code, 0, output)
                    self.assertIn("Pane cleanup is incomplete", output)
                    self.assertIn(f"{world.session}:{moved}", output)
                    self.assertEqual(world.locations[moved]["terminal_id"], terminal)
                    self.assertEqual(journal.read_bytes(), before_journal)
                    self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                else:
                    self.assertEqual(code, 0, output)
                    self.assertNotIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                    self.assertEqual({pane["pane_id"] for pane in world.panes()}, {"w1:p2", old})
                if replaced:
                    self.assertNotIn(old, pane_record.read_strict(world.session))
                else:
                    self.assertEqual(pane_record.read_strict(world.session)[old], replacement_publication)

    def test_retirement_removes_the_unit_record_worktree_and_branch(self) -> None:
        from scripts.production import census, unit_phases, live_units
        from scripts.production import session_staff

        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        record = staff.snapshot()
        self.assertIsNone(record.by_id(row.id))
        self.assertFalse(self.worktree.exists())
        self.assertEqual(git(self.checkout, "branch", "--list", "alpha-branch"), "")
        self.assertEqual(git(self.checkout, "ls-remote", "--heads", "origin", "alpha-branch"), "")
        self.assertNotIn(row.id, {item.id for item in staff.active(record, "unit")})
        self.assertEqual(session_staff.production_members(record)["alpha"], ())
        observed = session_staff.group_labeled_sessions((), record=record, sources=session_staff.MemberSources(()))
        listing = live_units.units_in("alpha", observed)
        rendered = unit_phases.table(listing, {}, snapshot=record, census_read=census.Census((), (), ()),
                                     repository=self.checkout)
        self.assertEqual(rendered.splitlines(), [
            "working 0 · waiting to merge 0 · waiting on other work 0 · idle 0 · 0 units",
        ])


        for foreign, placement in ((False, "retained unit shells"), (True, "foreign row"),
                                   (False, "director gone"), (False, "worker in another tab")):
            with self.subTest(tab=placement):
                case = RetireUnitTests()
                case.setUp()
                try:
                    owner = staff.by_id(case.unit_staff_id)
                    assert owner is not None
                    case.pane_world.session = "alpha"
                    worker = staff.snapshot().find(kind="worker", parent=owner.id)[0]
                    case.pane_world.record(worker, "w1:p2")
                    if placement != "director gone":
                        case.pane_world.add(owner, "w1:p1", live=False)
                    if placement == "worker in another tab":
                        case.pane_world.add(worker, "w1:p4", live=False, tab="w1:t2")
                    sibling = (fixture_member("unit", name="other", parent=owner.parent.id)
                               if foreign and isinstance(owner.parent, staff.ReportsTo) else owner)
                    if placement in ("retained unit shells", "foreign row"):
                        case.pane_world.add(sibling, "w1:p3", live=False)
                        case.pane_world.record(sibling, "w1:p3")
                    code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    panes = {pane["pane_id"] for pane in case.pane_world.panes() if pane.get("tab_id") == "w1:t1"}
                    case.assertEqual(panes, {"w1:p3"} if foreign else set())
                    case.assertNotIn("w1:p4", case.pane_world.locations)
                    case.assertIsNone(staff.by_id(worker.id))
                finally:
                    case.doCleanups()

    def test_retirement_keeps_the_worktree_after_a_member_stop_raises(self) -> None:
        def stop(identity: str, *, deadline: float = math.inf) -> stop_resume.Stopped | stop_resume.NotRunning:
            if identity == DIRECTOR:
                raise OSError("stop read failed")
            return self.stop_session(identity, deadline=deadline)

        with (mock.patch.object(stop_resume, "stop", side_effect=stop) as stops,
              mock.patch.object(shutdown, "retirement_remove", return_value=[]) as remove):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(stops.call_count, 2)
        self.assertEqual(output.count("stop read failed"), 1)
        self.assertIn(f"Cleanup journal retained. Run agents retire {self.unit_staff_id} again.", output)
        remove.assert_not_called()
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertTrue(self.worktree.is_dir())

    def test_retire_removes_stopped_worker_rows(self) -> None:
        row = staff.snapshot().find(kind="worker", parent=self.unit_staff_id)[0]
        states: list[worker_panes.WorkerPane] = [worker_panes.OpenWorker(row, "outside-pane", "same-terminal", herdr.AgentStatus.WORKING)]
        self.marked = None
        self.claude = [item for item in self.claude if item["sessionId"] != DIRECTOR]
        def observe(_parent: staff.StaffId, _record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
            return list(states)
        def stop(member: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
            del client
            self.assertEqual(member, row)
            self.assertGreater(deadline, time.monotonic())
            states[0] = worker_panes.StoppedWorker(row, "outside-pane", "same-terminal")
            return True
        with (mock.patch.object(worker_panes, "worker_run", return_value=self.run_folder),
              mock.patch.object(worker_panes, "observe", side_effect=observe),
              mock.patch.object(restart, "stop_row", side_effect=stop) as stops):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(stops.call_count, 1)
        self.assertIsNone(staff.by_id(row.id))
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertEqual(states, [worker_panes.StoppedWorker(row, "outside-pane", "same-terminal")])

    def test_retirement_uses_the_staff_worktree(self) -> None:
        plan = self.worktree / "docs/plans/alpha.md"
        plan.parent.mkdir(parents=True, exist_ok=True)
        _ = plan.write_text("# Plan\n")
        _ = git(self.worktree, "add", str(plan))
        _ = git(self.worktree, "commit", "-m", "Retain the unit plan")
        _ = git(self.worktree, "push", "origin", "alpha-branch")
        _ = git(self.checkout, "merge", "--no-ff", "-m", "Merge the unit plan", "alpha-branch")
        director = self.root / "director-folder"
        _ = git(self.worktree, "checkout", "--detach")
        _ = git(self.checkout, "worktree", "add", str(director), "alpha-branch")
        _ = unit_config.write(director, unit_config.UnitConfig(unit_config.PlanFile(Path("docs/plans/alpha.md")),
                                                             unit_config.AppPort(1), ("scripts",)))
        _ = staff.set_worktree(self.unit_staff_id, staff.PresentWorktree(remote.local_machine(), director), expected=staff.PresentWorktree(remote.local_machine(), self.worktree))
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(director.exists())
        self.assertTrue(self.worktree.exists())
        self.assertIsNone(staff.by_id(self.unit_staff_id))


    staff: StaffTestCase = StaffTestCase()
    root: Path = Path()
    checkout: Path = Path()
    worktree: Path = Path()
    doc: Path = Path()
    run_folder: Path = Path()
    calls: list[list[str]] = []
    claude: list[SessionRecord] = []
    marked: unit_lookup.LabeledSession | None = None
    config: Path = Path()
    unit_staff_id: StaffId = StaffId("")

    def limits(self, *, poll: str = "0.2", wait: str = "10", command: str = "900") -> Path:
        path = self.root / "production.conf"
        _ = path.write_text(f"# range: 5e-324..\nretire_poll_seconds={poll}\n# range: 5e-324..\nretire_term_wait_seconds={wait}\n"
                            + f"# range: 5e-324..\nretire_command_timeout_seconds={command}\n"
                            + "# whole: 40..\nunits_table_columns=170\n"
                            + "# whole: 40..\nunits_table_floor_columns=120\n"
                            + "# whole: 1..4\nunits_table_cell_lines=4\n"
                            + "# whole: 2..\nunits_table_break_columns=30\n")
        return path


    def test_retire_removes_only_the_units_idle_trees_and_workspaces(self) -> None:
        with copies.standing(str(self.unit_staff_id), self.checkout, copies.CommittedSource("HEAD")) as tree:
            cache = (tree / "target").resolve().parent
            with copies.standing("other-unit", self.checkout, copies.CommittedSource("HEAD")) as other:
                other_cache = (other / "target").resolve().parent
            self.assertNotEqual(tree, other)
        with registered_workspace(
            str(self.unit_staff_id), self.checkout, "HEAD", name="worker", branch="worker", task="gate:retire-worker",
        ) as workspace:
            pass
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), "free")
        self.assertFalse(workspace.exists())
        self.assertTrue(other.exists())
        self.assertEqual(build_folders.build_folder_state(other), "free")
        self.assertTrue(cache.exists())
        self.assertEqual(build_folders.build_folder_state(cache), "free")
        self.assertTrue(other_cache.is_dir())

    def test_retire_keeps_a_same_named_units_copy_in_another_production(self) -> None:
        from scripts.production.staff_test_support import fixture_member

        parent = fixture_member("showrunner", name="other-production")
        other = fixture_member("unit", name="alpha", parent=parent.id)
        with copies.standing(str(self.unit_staff_id), self.checkout, copies.CommittedSource("HEAD")) as mine:
            mine_cache = (mine / "target").resolve().parent
            with copies.standing(str(other.id), self.checkout, copies.CommittedSource("HEAD")) as theirs:
                their_cache = (theirs / "target").resolve().parent
                their_commit = git(theirs, "rev-parse", "HEAD")
            self.assertNotEqual(mine, theirs)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertTrue(mine.exists())
        self.assertEqual(build_folders.build_folder_state(mine), "free")
        self.assertTrue(theirs.exists())
        self.assertEqual(build_folders.build_folder_state(theirs), "free")
        self.assertTrue(mine_cache.exists())
        self.assertEqual(build_folders.build_folder_state(mine_cache), "free")
        self.assertTrue(their_cache.is_dir())
        self.assertEqual(git(their_cache, "rev-parse", "HEAD"), their_commit)
        self.assertEqual(their_commit, git(self.checkout, "rev-parse", "HEAD"))

    def test_retire_without_a_build_cache_has_no_standing_tree_to_remove(self) -> None:
        _ = git(self.worktree, "rm", "Cargo.toml")
        _ = git(self.worktree, "commit", "-qm", "remove the root build manifest")
        _ = git(self.worktree, "push", "-q", "origin", "alpha-branch")
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge manifest removal", "alpha-branch")
        with copies.standing(str(self.unit_staff_id), self.worktree, copies.CommittedSource("HEAD")) as tree:
            self.assertTrue(tree.is_relative_to(Path(tempfile.gettempdir())))
            self.assert_slot_held(tree)
            self.assertEqual(git(tree, "rev-parse", "HEAD"), git(self.worktree, "rev-parse", "HEAD"))
        self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), "free")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), "free")

    def assert_slot_held(self, path: Path) -> None:
        """Read the lock after the fixture acquires its lease."""
        with mock.patch.object(folder_publication, "probe_timing",
                               return_value=build_folder_lock.ProbeTiming(0, 0.001)):
            self.assertEqual(build_folders.build_folder_state(path), "held")

    def test_retirement_keeps_the_busy_copy_and_removes_the_unit(self) -> None:
        with copies.standing(str(self.unit_staff_id), self.checkout, copies.CommittedSource("HEAD")) as tree:
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIsNone(staff.by_id(self.unit_staff_id))
            self.assertFalse(self.worktree.exists())
            self.assert_slot_held(tree)
            self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), "free")

    def park_without_worktree(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        _ = staff.set_worktree(row.id, staff.RemovedWorktree(remote.local_machine(), self.worktree,
            staff.ParkedBranch("alpha-branch")), expected=row.worktree)

    def save_active_retirement_without_checkout(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        journal = shutdown.retirement_journal(row)
        journal.parent.mkdir(parents=True)
        write_text_atomic(journal, json.dumps({
            "session": row.current_session, "worktree": str(self.worktree), "checkout": str(self.checkout),
            "branch": "alpha-branch", "pane_id": "", "pane_session": "",
        }))

    def save_retirement_before_staff_write(self, row: staff.StaffRow, *, pane_only: bool = False) -> str:
        record = staff.snapshot()
        parent = record.parent_of(row)
        assert parent is not None
        unit = shutdown.retirement_find_unit(parent.name, row.id, record=record)
        token = "0123456789abcdef" * 2
        shutdown.save_retirement_completion(unit, {
            "session": row.current_session, "worktree": str(unit.worktree),
            "checkout": str(unit.worktree.parent if pane_only else unit.production.checkout),
            "branch": "" if pane_only else unit.branch,
            "pane_id": "", "pane_session": "", "pane_terminal": "",
            "cleanup_token": token, "merge_branch": unit.production.merge_branch,
            "parent": parent.to_json(), "workers": [worker.to_json() for worker in record.find(kind="worker", parent=row.id)],
            **({"pane_only": True} if pane_only else {}),
        })
        return token

    def legacy_retirement_facts(self, row: staff.StaffRow, *, pane: bool = False) -> dict[str, str]:
        return {
            "session": row.current_session, "worktree": str(self.worktree),
            "pane_session": "alpha" if pane else "", "pane_id": "w1:p1" if pane else "",
            "pane_terminal": "terminal-w1:p1" if pane else "",
            "checkout": str(self.checkout / ".git"), "branch": "alpha-branch",
            "config": "", "date": "2026-11-28", "merge_branch": "main",
        }

    RETIRED_JOURNAL_CASES: ClassVar[dict[str, dict[str, object]]] = {
        "only the shell PID is saved": {"shell_pid": 4101},
        "only the shell start is saved": {"shell_start": "100"},
        "only the cleanup token is saved": {"cleanup_token": "0123456789abcdef" * 2},
        "only the completed row is saved": {"completed_row": {}},
        "only the qualified name is saved": {"qualified_name": "alpha/alpha"},
        "only the parent is saved": {"parent": {}},
        "only the workers are saved": {"workers": []},
        "only the pane-only flag is saved": {"pane_only": True},
        "only the checkout completion flag is saved": {"checkout_cleanup_complete": True},
        "only the cleanup completion flag is saved": {"cleanup_complete": True},
        "only the reason to keep work is saved": {"kept_work": "work remains"},
        "only the shared fields are saved": {},
        "a complete old journal has an unknown field": {"unexpected": "saved"},
        "a complete journal from the old writer": {},
    }

    def check_retired_record_journal(self, row: staff.StaffRow, journal: Path, scenario: str) -> None:
        assert isinstance(row.worktree, staff.PresentWorktree)
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        row = staff.set_worktree(row.id, staff.RemovedWorktree(row.worktree.machine, self.worktree,
            staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        self.pane_world.add(row, "w1:p1", live=False, terminal="replacement")
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        saved_pane = self.pane_world.locations["w1:p1"].copy()
        saved_launch = pane_record.read("alpha").get("w1:p1")
        complete = scenario == "a complete journal from the old writer"
        facts: dict[str, object] = {**self.legacy_retirement_facts(row, pane=True)}
        if not complete and scenario != "a complete old journal has an unknown field":
            del facts["config"], facts["date"]
        facts.update(self.RETIRED_JOURNAL_CASES[scenario])
        journal.parent.mkdir(parents=True)
        original = json.dumps(facts) + "\n"
        write_text_atomic(journal, original)

        code, output = self.retire()

        if complete:
            self.assertEqual(code, 0, output)
            self.assertIn("retired record removed", output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertFalse(journal.exists())
        else:
            self.assertEqual(staff.by_id(row.id), row, output)
            self.assertEqual(journal.read_bytes(), original.encode())
            self.assertEqual(code, 1, output)
            self.assertIn("invalid retirement journal", output)
        self.assertEqual(self.pane_world.locations["w1:p1"], saved_pane)
        self.assertEqual(pane_record.read("alpha").get("w1:p1"), saved_launch)

    def test_resume_of_a_retired_unit_names_retire_before_dispatch(self) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        folder = self.config / "projects" / worktree_links.project_folder(self.worktree)
        transcript = folder / f"{DIRECTOR}.jsonl"
        old_folder = self.root / "old-checkout"
        _ = transcript.write_text(json.dumps({"entrypoint": "cli", "cwd": str(old_folder)}) + "\n")
        os.utime(transcript, (1, 1))
        _ = (folder / "worker.jsonl").write_text(json.dumps({"entrypoint": "sdk-py", "cwd": str(self.worktree)}) + "\n")
        transcript_before = transcript.read_bytes(), transcript.stat().st_mtime_ns
        before = self.staff.staff_file.read_bytes()
        for name in (row.name, str(row.id), row.current_session):
            with (self.subTest(name=name), mock.patch.object(stop_resume, "resume") as start,
                  mock.patch.object(shutdown, "unit_machine_is_local", return_value=False),
                  mock.patch.object(shutdown, "run_remote") as forward):
                output = io.StringIO()
                with redirect_stderr(output):
                    code = shutdown.main(["resume", name])
                self.assertEqual(code, 2)
                self.assertIn(f"{row.name}: worktree is removed. Use agents retire {row.id} to remove the record.",
                              output.getvalue())
                start.assert_not_called()
                forward.assert_not_called()
        self.assertEqual(self.staff.staff_file.read_bytes(), before)
        self.assertEqual((transcript.read_bytes(), transcript.stat().st_mtime_ns), transcript_before)
        self.assertEqual(self.calls, [])
        hint = f"Use agents retire {row.id} to remove the record."
        self.assertEqual(stop_resume.resume(row.id), stop_resume.ResumeFailed(row.id, f"{row.name} is retired. {hint}"))
        producer = fixture_member("producer", name=row.name)
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        command = output.getvalue().split("Use ", 1)[1].split(" to remove", 1)[0]
        result = io.StringIO()
        with redirect_stdout(result), redirect_stderr(result):
            self.assertEqual(shutdown.main(command.split()[1:]), 0, result.getvalue())
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(staff.by_id(producer.id), producer)

    def test_retirement_refuses_a_rebase_in_the_main_checkout(self) -> None:
        branch = "refs/heads/alpha-branch"
        tip = git(self.checkout, "rev-parse", branch)
        _ = git(self.checkout, "checkout", "--detach", tip)
        state = Path(git(self.checkout, "rev-parse", "--absolute-git-dir")) / "rebase-merge"
        state.mkdir()
        write_text_atomic(state / "head-name", branch + "\n")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"branch alpha-branch is rebasing in {self.checkout}", output)
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(git(self.root / "origin.git", "rev-parse", branch), tip)
        self.assertEqual(self.calls, [])

    def test_retirement_retry_refuses_a_rebase_after_the_unit_checkout_is_absent(self) -> None:
        self.park_without_worktree()
        branch = "refs/heads/alpha-branch"
        tip = git(self.checkout, "rev-parse", branch)
        other = self.root / "rebasing-worktree"
        _ = git(self.checkout, "worktree", "add", "--detach", str(other), tip)
        state = Path(git(other, "rev-parse", "--absolute-git-dir")) / "rebase-apply"
        state.mkdir()
        write_text_atomic(state / "head-name", branch + "\n")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"branch alpha-branch is rebasing in {other}", output)
        self.assertEqual(git(self.root / "origin.git", "rev-parse", branch), tip)
        self.assertEqual(self.calls, [])

    def test_retirement_ignores_a_stale_linked_checkout_on_another_branch(self) -> None:
        stale = self.root / "stale"
        _ = git(self.checkout, "worktree", "add", "-b", "other-branch", str(stale), "main")
        (stale / ".git").unlink()
        listed = git(self.checkout, "worktree", "list", "--porcelain")
        self.assertIn(f"worktree {stale}\n", listed)
        self.assertIn("branch refs/heads/other-branch", listed)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertTrue(stale.is_dir())

    def test_retirement_retry_preserves_the_remote_branch_if_local_deletion_fails(self) -> None:
        self.save_active_retirement_without_checkout()
        branch = "refs/heads/alpha-branch"
        tip = git(self.checkout, "rev-parse", branch)
        _ = git(self.checkout, "worktree", "add", str(self.root / "occupied"), "alpha-branch")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("cannot delete branch 'alpha-branch' used by worktree", output)
        self.assertIn("Cleanup journal retained.", output)
        self.assertEqual(git(self.checkout, "rev-parse", branch), tip)
        self.assertEqual(git(self.root / "origin.git", "rev-parse", branch), tip)

    def test_retirement_fetch_preserves_refs_and_fetch_head_with_bundle_config(self) -> None:
        origin = self.root / "origin.git"
        ref = "refs/heads/alpha-branch"
        writer = self.root / "writer"
        _ = git(self.root, "clone", "-qb", "alpha-branch", str(origin), str(writer))
        write_text_atomic(writer / "origin-only.txt", "Unmerged origin work.\n")
        _ = git(writer, "add", "origin-only.txt")
        _ = git(writer, "commit", "-qm", "Add work on origin")
        advanced = git(writer, "rev-parse", "HEAD")
        _ = git(writer, "push", "origin", ref)
        bundle = self.root / "origin.bundle"
        _ = git(origin, "bundle", "create", str(bundle), ref)
        _ = git(self.checkout, "config", "fetch.bundleURI", bundle.as_uri())
        fetch_head = Path(git(self.checkout, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD"))
        original = b"preserve original fetch record\n"
        _ = fetch_head.write_bytes(original)
        refs = git(self.checkout, "show-ref")

        status, output = self.retire()

        self.assertEqual(status, 1, output)
        self.assertIn(f"unmerged commits on alpha-branch: {advanced}", output)
        self.assertEqual(git(self.checkout, "cat-file", "-t", advanced), "commit")
        self.assertEqual(git(self.checkout, "show-ref"), refs)
        self.assertEqual(fetch_head.read_bytes(), original)
        self.assertTrue(self.worktree.is_dir())

    def test_retirement_preserves_origin_that_advances_after_the_merge_check(self) -> None:
        for absent in (False, True):
            with self.subTest(absent=absent):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if absent:
                        case.save_active_retirement_without_checkout()
                    ref = "refs/heads/alpha-branch"
                    origin = case.root / "origin.git"
                    tip = git(origin, "rev-parse", ref)
                    advanced = git(origin, "commit-tree", "main^{tree}", "-p", tip, "-m", "Unmerged origin work")
                    run = shutdown.retirement_git
                    def advance_after_local_delete(unit: shutdown.RetiringUnit, *args: str,
                                                   settings: conf.ConfigRead) -> subprocess.CompletedProcess[str]:
                        result = run(unit, *args, settings=settings)
                        if args[:3] == ("update-ref", "-d", ref):
                            case.assertEqual(args[3:], (tip,))
                            case.assertEqual(result.returncode, 0, result.stderr)
                            _ = git(origin, "update-ref", ref, advanced, tip)
                        return result

                    with mock.patch.object(shutdown, "retirement_git", side_effect=advance_after_local_delete):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    case.assertIn("retirement is pending", output)
                    case.assertFalse(case.worktree.exists())
                    case.assertEqual(git(origin, "rev-parse", ref), advanced)
                finally:
                    case.doCleanups()

    def test_remote_retirement_settles_origin_after_checkout_removal(self) -> None:
        _ = self.enterContext(mock.patch.object(shutdown, "other_machine", return_value="mac"))
        for removal in ("kept", "removed", "advanced", "protected", "protected with work"):
            with self.subTest(removal=removal):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    ref = "refs/heads/alpha-branch"
                    origin = case.root / "origin.git"
                    tip = git(origin, "rev-parse", ref)
                    advanced = git(origin, "commit-tree", "main^{tree}", "-p", tip, "-m", "Unmerged origin work")
                    if removal == "protected with work":
                        _ = git(origin, "update-ref", ref, advanced, tip)
                    protected = removal in ("protected", "protected with work")
                    if protected:
                        peer = case.root / "peer"
                        _ = git(case.root, "clone", "-qb", "alpha-branch", str(origin), str(peer))
                        peer_doc = peer / "peer-production.md"
                        _ = peer_doc.write_text("- **Merge branch:** alpha-branch\n", encoding="utf-8")
                        _ = fixture_member("showrunner", name="peer", doc=staff.LiveDoc("natedev", peer_doc))
                        case.remote_protection_document = peer_doc

                    run = shutdown.retirement_git

                    def finish_checkout(unit: shutdown.RetiringUnit, *args: str,
                                        settings: conf.ConfigRead) -> subprocess.CompletedProcess[str]:
                        removing = args[:2] == ("worktree", "remove")
                        if removing:
                            case.assertEqual(args[-1], str(case.worktree))
                            expected_tip = advanced if removal == "protected with work" else tip
                            case.assertEqual(git(origin, "rev-parse", ref), expected_tip)
                            if removal == "kept":
                                return subprocess.CompletedProcess(args, 1, "", "fixture kept the checkout")
                        result = run(unit, *args, settings=settings)
                        if removing and removal == "advanced":
                            case.assertEqual(result.returncode, 0, result.stderr)
                            _ = git(origin, "update-ref", ref, advanced, tip)
                        return result

                    with mock.patch.object(shutdown, "retirement_git", side_effect=finish_checkout):
                        code, output = case.retire()
                    journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    case.assertIsNone(staff.by_id(row.id))
                    case.assertEqual(journal.exists(), removal in ("kept", "advanced"), output)
                    case.assertEqual(case.worktree.exists(), removal == "kept")
                    if removal == "advanced":
                        case.assertEqual(code, 1, output)
                        case.assertIn("The origin branch changed after the merge check", output)
                        case.assertEqual(git(origin, "rev-parse", ref), advanced)
                    else:
                        case.assertEqual(code, 0, output)
                        if removal == "kept":
                            case.assertIn("fixture kept the checkout", output)
                        expected_tip = advanced if removal == "protected with work" else tip
                        expected = "" if removal == "removed" else f"{expected_tip}\t{ref}"
                        case.assertEqual(git(case.checkout, "ls-remote", "origin", ref), expected, output)
                        if protected:
                            case.assertIn("peer uses this production merge branch", output)
                finally:
                    case.doCleanups()

    def test_retired_record_removal_preserves_a_tree_kept_while_busy(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        location = staff.RemovedWorktree(remote.local_machine(), self.worktree, staff.ParkedBranch("alpha-branch"))
        _ = staff.set_worktree(row.id, location, expected=row.worktree)
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        with copies.standing(row.id, self.checkout, copies.CommittedSource("HEAD")) as tree:
            with mock.patch.object(copies, "remove_trees", wraps=copies.remove_trees) as remove_trees:
                code, output = self.retire()
                self.assertEqual(code, 1, output)
                self.assertIn(f"checkout {self.worktree} still exists", output)
                self.assertEqual(self.unit_worktree(), location)
                remove_trees.assert_not_called()
            _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("retired record removed", output)
            self.assert_slot_held(tree)
            self.assertTrue(tree.exists())

    def test_retired_record_removal_cleans_the_copy_before_a_deferred_profile_write(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        location = staff.RemovedWorktree(remote.local_machine(), self.worktree, staff.ParkedBranch("alpha-branch"))
        _ = staff.set_worktree(row.id, location, expected=row.worktree)
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        with (mock.patch.object(shutdown, "cleanup_retired_test_state",
                                side_effect=staff.StaffRefused("fixture deferred profile write")),
              mock.patch.object(shutdown, "resume_retired_copy_cleanup",
                                return_value=shutdown.RetirementResult.COMPLETE) as cleanup):
            code, output = self.retire()
        cleanup.assert_called_once()
        self.assertEqual(code, 2, output)
        self.assertIn("fixture deferred profile write", output)

    def test_retired_record_removal_waits_for_busy_trees(self) -> None:
        cases = (
            ("local idle tree", False, False),
            ("local busy tree", False, True),
            ("peer busy tree", True, True),
            ("idle tree is removed while another copy is busy", False, True),
            ("local staff row changed", False, False),
            ("peer staff row changed", True, False),
            ("authority already removed the row", False, False),
            ("peer worker lock is busy", True, False),
            ("parent moves before the authority write", False, False),
            ("worker lock is busy only on the authority", True, False),
            ("worker lock is busy only on the worktree host", True, False),
        )
        for scenario, on_peer, still_busy in cases:
            with self.subTest(scenario=scenario):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    machine = "mac" if on_peer else remote.local_machine()
                    retired = staff.set_worktree(row.id, staff.RemovedWorktree(machine, case.worktree,
                        staff.ParkedBranch("alpha-branch")), expected=row.worktree)
                    _ = case.stop_session(DIRECTOR)
                    _ = case.stop_session(SEAT)
                    copy_environment = {
                        "SCRATCH_COPIES_ROOT": str(case.root / "peer-copies"),
                        "SCRATCH_HOLDS": str(case.root / "peer-holds.json"),
                    } if on_peer else {}
                    caller_environment = {key: os.environ[key] for key in copy_environment}
                    renamed = "renamed-alpha"
                    branch_refusals = shutdown.retired_branch_refusals

                    def change_local_authority(unit: shutdown.RetiringUnit, tips: merged_branch.BranchTips,
                                               targets: merged_branch.BranchTips, *,
                                               settings: conf.ConfigRead) -> list[str]:
                        reasons = branch_refusals(unit, tips, targets, settings=settings)
                        if scenario == "local staff row changed":
                            _ = staff.rename(retired.id, renamed)
                        else:
                            tip = tips.origin
                            assert isinstance(tip, merged_branch.PresentTip)
                            origin = staff.RetiredUnitOrigin(remote.local_machine(), case.checkout, tip.commit)
                            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                                removed = staff.remove_retired_unit(retired, origin)
                            case.assertIsInstance(removed, staff.RetiredUnitRemoved)
                            case.assertIsNone(staff.by_id(retired.id))
                            if retired.id in staff.authority_snapshot().retirement_cleanup:
                                code, output = case.retire()
                                case.assertEqual(code, 0, output)
                                case.assertIn("copy cleanup complete", output)
                            with registered_workspace(str(retired.id), case.checkout, "HEAD", name="worker", branch="worker"):
                                pass
                        return reasons

                    def peer_request(args: list[str], stdin: str = "",
                                     limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                                     propagate_timeout: bool = False) -> tuple[int, str]:
                        with mock.patch.dict(os.environ, copy_environment):
                            result = case.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)
                        if scenario == "peer staff row changed" and args == ["_unit-local"] and result[0] == 0:
                            request = cast(dict[str, object], json.loads(stdin))
                            if request["action"] == "retired-check":
                                _ = staff.rename(retired.id, renamed)
                        return result

                    if on_peer:
                        base = git(case.checkout, "rev-parse", "main")
                        worktrees.write_record(worktrees.new_record(
                            case.worktree, "alpha-branch", case.checkout, base, "alpha", "main"))
                        _ = case.enterContext(mock.patch.object(shutdown, "run_remote", side_effect=peer_request))
                        _ = case.enterContext(mock.patch.object(roster, "peer_snapshot", return_value=roster.Roster([], [])))
                    row_lock = cast(Callable[[str], tuple[Path, str]], getattr(staff, "_row_lock"))
                    peer_slots = case.root / "peer-staff" / "rows"
                    if scenario.startswith("worker lock is busy only"):
                        def slot_on_machine(identity: str) -> tuple[Path, str]:
                            path, variable = row_lock(identity)
                            return (peer_slots / path.name if remote.local_machine() == "mac" else path), variable

                        _ = case.enterContext(mock.patch.object(staff, "_row_lock", slot_on_machine))

                    idle_tree = copies.workspace_path(row.id, case.checkout, "idle")
                    with (mock.patch.dict(os.environ, copy_environment),
                          registered_workspace(str(row.id), case.checkout, "HEAD", name="worker", branch="worker") as tree):
                        with scratch.judgment_lock(tree) as idle:
                            case.assertFalse(idle)
                        with mock.patch.dict(os.environ, caller_environment):
                            code, output = case.retire()
                            case.assertEqual(code, 1, output)
                            case.assertIn(f"checkout {case.worktree} still exists", output)
                            case.assertEqual(staff.by_id(row.id), retired)
                            _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                            if still_busy:
                                if scenario == "idle tree is removed while another copy is busy":
                                    with registered_workspace(row.id, case.checkout, "HEAD", name="idle", branch="idle") as idle:
                                        idle_tree = idle
                                code, output = case.retire()
                                case.assertEqual(code, 0, output)
                                case.assertIn(f"{tree}: busy", output)
                                case.assertIn("cleanup pending", output)
                                case.assertIn(f"Run agents retire {row.id} again.", output)
                                case.assertIsNone(staff.by_id(row.id))
                                receipt = staff.snapshot().retirement_cleanup.get(row.id)
                                case.assertIsInstance(receipt, staff.RetiredUnitCopyCleanup)
                                case.assertTrue(tree.exists())
                                if scenario == "idle tree is removed while another copy is busy":
                                    case.assertIn(f"removed {idle_tree}", output)
                                    case.assertFalse(idle_tree.exists())

                    if scenario in ("local staff row changed", "authority already removed the row"):
                        _ = case.enterContext(mock.patch.object(shutdown, "retired_branch_refusals", change_local_authority))
                    if scenario == "peer worker lock is busy" or scenario.startswith("worker lock is busy only"):
                        worker, = staff.snapshot().find(kind="worker", parent=row.id)
                        worktree_only = scenario.endswith("only on the worktree host")
                        lock = peer_slots / f"{worker.id}.lock" if worktree_only else row_lock(worker.id)[0]
                        lock.parent.mkdir(parents=True, exist_ok=True)
                        with lock.open("a") as stream:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            code, output = case.retire()
                        case.assertNotIn(f"removed {tree}", output)
                        case.assertEqual(code, 0, output)
                        if worktree_only:
                            case.assertIn("cleanup pending", output)
                            case.assertIn(worker.id, output)
                            case.assertIsNone(staff.by_id(row.id))
                            case.assertIsInstance(staff.snapshot().retirement_cleanup.get(row.id), staff.RetiredUnitCopyCleanup)
                        else:
                            case.assertIn("Retirement is incomplete", output)
                            case.assertEqual(staff.by_id(row.id), retired)
                        case.assertIn(f"Run agents retire {row.id} again.", output)
                        case.assertEqual(git(tree, "rev-parse", "HEAD"), git(case.checkout, "rev-parse", "HEAD"))

                    if scenario == "parent moves before the authority write":
                        destination = fixture_member("showrunner", name="destination")
                        new_parent = staff.ReportsTo(destination.id)
                        remove_retired_unit = staff.remove_retired_unit

                        def move_before_write(expected: staff.StaffRow, origin: staff.RetiredUnitOrigin) -> staff.RetiredUnitRemoval:
                            with staff.operation():
                                _ = staff.move(expected.id, new_parent)
                            return remove_retired_unit(expected, origin)

                        _ = case.enterContext(mock.patch.object(staff, "remove_retired_unit", move_before_write))
                        code, output = case.retire()
                        case.assertNotIn(f"removed {tree}", output)
                        case.assertEqual(code, 1, output)
                        case.assertIn(f"Run agents retire {row.id} again.", output)
                        case.assertEqual(staff.by_id(row.id), replace(retired, parent=new_parent))
                        case.assertEqual(git(tree, "rev-parse", "HEAD"), git(case.checkout, "rev-parse", "HEAD"))
                        continue

                    code, output = case.retire()
                    if scenario in ("local staff row changed", "peer staff row changed"):
                        case.assertNotIn(f"removed {tree}", output)
                        case.assertEqual(code, 1, output)
                        case.assertIn("The unit changed before retirement. Retirement removed nothing.", output)
                        case.assertEqual(staff.by_id(row.id), replace(
                            retired, name=renamed, former_names=(*retired.former_names, retired.name)))
                        case.assertEqual(git(tree, "rev-parse", "HEAD"), git(case.checkout, "rev-parse", "HEAD"))
                        continue
                    if scenario == "authority already removed the row":
                        case.assertNotIn(f"removed {tree}", output)
                        case.assertEqual(code, 0, output)
                        case.assertIn("staff record is absent", output)
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertEqual(git(tree, "rev-parse", "HEAD"), git(case.checkout, "rev-parse", "HEAD"))
                        continue
                    case.assertEqual(code, 0, output)
                    if still_busy or scenario.endswith("only on the worktree host"):
                        case.assertIn("copy cleanup complete", output)
                    else:
                        case.assertIn("retired record removed", output)
                    case.assertFalse(tree.exists())
                    case.assertIsNone(staff.by_id(row.id))
                    case.assertNotIn(row.id, staff.snapshot().retirement_cleanup)
                finally:
                    case.doCleanups()

    def test_retired_record_removal_checks_each_branch_tip_and_preserves_refs(self) -> None:
        cases = (
            ("merged", ""),
            ("absent", ""),
            ("suffix only", "cannot read origin branch alpha-branch"),
            ("origin merge", ""),
            ("squashed", ""),
            ("local unmerged", "unmerged commits on alpha-branch (local)"),
            ("origin unmerged", "unmerged commits on alpha-branch (origin)"),
            ("local unreadable", "cannot read local branch alpha-branch"),
            ("origin unreadable", "cannot read origin branch alpha-branch"),
            ("local unmerged and origin unreadable", "unmerged commits on alpha-branch (local)"),
            ("origin unmerged and local unreadable", "unmerged commits on alpha-branch (origin)"),
            ("unrecorded", "the retired record has no branch"),
            ("peer checkout remains", "still exists on mac"),
            ("peer checkout remains with a journal", "still exists on mac"),
            ("peer journal unlink fails", ""),
            ("peer unreachable", "cannot reach mac"),
            ("peer unmerged", "unmerged commits on alpha-branch (mac)"),
            ("peer checkout record is missing", "no recorded repository for checkout"),
            ("local checkout returns during liveness check", "still exists on"),
            ("peer checkout returns during liveness check", "still exists on mac"),
            ("peer checkout request changes the origin tip", "origin branch alpha-branch changed before record removal"),
            ("origin changes during liveness check", "origin branch alpha-branch changed before record removal"),
            ("local origin timeout keeps the rows", "Origin branch alpha-branch check did not finish in time"),
            ("remote origin timeout keeps the rows", "Origin branch alpha-branch check did not finish in time"),
            ("peer checkout timeout keeps the rows", "Checkout absence check did not finish in time"),
            ("peer copy cleanup timeout leaves a receipt", ""),
            ("caller times out after record removal", ""),
            ("caller loses SSH after record removal", ""),
            ("caller receives invalid JSON after record removal", ""),
            ("caller receives an invalid result after record removal", ""),
            ("retry reaches the authority after record removal", ""),
            ("record removal uses a ten second staff timeout", ""),
        )
        for scenario, refusal in cases:
            with self.subTest(scenario=scenario):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.park_without_worktree()
                    origin = case.root / "origin.git"
                    ref = "refs/heads/alpha-branch"
                    base = git(origin, "rev-parse", "main")
                    tip = git(origin, "rev-parse", ref)
                    checkout_returns = "checkout returns" in scenario
                    missing_peer_record = scenario == "peer checkout record is missing"
                    origin_changes_during_checkout = scenario == "peer checkout request changes the origin tip"
                    unconfirmed_removal = scenario.startswith("caller ")
                    already_removed = scenario == "retry reaches the authority after record removal"
                    short_staff_timeout = scenario == "record removal uses a ten second staff timeout"
                    slow_final_check = scenario.endswith("timeout keeps the rows")
                    cleanup_timeout = scenario == "peer copy cleanup timeout leaves a receipt"
                    peer_checkout = scenario.startswith("peer") or scenario == "remote origin timeout keeps the rows"
                    checkout_remains = scenario.startswith("peer checkout remains")
                    journal = case.root / "remote-shutdown/retire-worktrees" / f"{case.unit_staff_id}.json"
                    legacy_journal = scenario in ("peer checkout remains with a journal", "peer journal unlink fails")
                    if legacy_journal:
                        member = staff.by_id(case.unit_staff_id)
                        assert member is not None
                        journal.parent.mkdir(parents=True)
                        write_text_atomic(journal, json.dumps(case.legacy_retirement_facts(member)))
                    if peer_checkout:
                        location = case.unit_worktree()
                        assert isinstance(location, staff.RemovedWorktree)
                        _ = staff.set_worktree(case.unit_staff_id, replace(location, machine="mac"), expected=location)
                        if checkout_remains:
                            case.worktree.mkdir()
                        elif scenario == "peer unmerged":
                            _ = git(case.checkout, "push", "-q", "origin", "main")
                            peer = case.root / "mac-checkout"
                            _ = git(case.root, "clone", "-q", "--branch", "alpha-branch", str(origin), str(peer))
                            _ = (peer / "work.txt").write_text("Work only on the Mac\n")
                            _ = git(peer, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                    "commit", "-qam", "Mac work")
                            _ = git(case.checkout, "update-ref", "-d", ref, tip)
                            _ = git(origin, "update-ref", "-d", ref, tip)
                            worktrees.write_record(worktrees.new_record(
                                case.worktree, "alpha-branch", peer, base, "alpha", "main"))
                        elif checkout_returns or origin_changes_during_checkout or slow_final_check or cleanup_timeout:
                            worktrees.write_record(worktrees.new_record(
                                case.worktree, "alpha-branch", case.checkout, base, "alpha", "main"))
                        elif missing_peer_record:
                            _ = git(case.checkout, "update-ref", "-d", ref, tip)
                            _ = git(origin, "update-ref", "-d", ref, tip)
                    if scenario == "merged":
                        _ = git(case.checkout, "checkout", "alpha-branch")
                    if scenario in ("absent", "suffix only"):
                        _ = git(case.checkout, "update-ref", "-d", ref, tip)
                        _ = git(origin, "update-ref", "-d", ref, tip)
                    if scenario == "suffix only":
                        _ = git(origin, "update-ref", f"refs/heads/archive/{ref}", tip)
                    if scenario == "origin merge":
                        _ = git(case.checkout, "push", "-q", "origin", "main")
                        _ = git(case.checkout, "reset", "--hard", base)
                    if scenario == "squashed":
                        _ = git(case.checkout, "reset", "--hard", base)
                        _ = git(case.checkout, "merge", "--squash", "alpha-branch")
                        _ = git(case.checkout, "commit", "-qm", "Squash alpha")
                    if "local unmerged" in scenario:
                        _ = git(case.checkout, "checkout", "alpha-branch")
                        _ = (case.checkout / "work.txt").write_text("Unmerged local work\n")
                        _ = git(case.checkout, "commit", "-qam", "Local work")
                        _ = git(case.checkout, "checkout", "main")
                    if "origin unmerged" in scenario:
                        writer = case.root / "writer"
                        _ = git(case.root, "clone", "-q", "--branch", "alpha-branch", str(origin), str(writer))
                        _ = (writer / "work.txt").write_text("Unmerged origin work\n")
                        _ = git(writer, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                "commit", "-qam", "Origin work")
                        _ = git(writer, "push", "-q", "origin", "alpha-branch")
                        _ = git(case.checkout, "remote", "set-url", "--push", "origin", str(case.root / "absent.git"))
                    if "local unreadable" in scenario:
                        write_text_atomic(case.checkout / ".git" / ref, "invalid reference\n")
                    if scenario == "unrecorded":
                        location = case.unit_worktree()
                        assert isinstance(location, staff.RemovedWorktree)
                        _ = staff.set_worktree(case.unit_staff_id, replace(location, branch=staff.BranchUnrecorded()),
                                               expected=location)

                    _ = git(case.checkout, "config", "fetch.prune", "true")
                    _ = git(case.checkout, "update-ref", "refs/remotes/origin/stale", base)
                    local_refs = git(case.checkout, "for-each-ref")
                    origin_refs = git(origin, "for-each-ref")
                    record = staff.snapshot()
                    members = record.find(kind="worker", parent=case.unit_staff_id)
                    staff.defer_retire((case.unit_staff_id,))
                    _ = case.stop_session(DIRECTOR)
                    _ = case.stop_session(SEAT)
                    case.calls.clear()
                    require_stopped = staff.require_stopped

                    def change_origin() -> None:
                        nonlocal origin_refs
                        changed = git(origin, "commit-tree", "main^{tree}", "-p", tip, "-m", "New tip")
                        _ = git(origin, "update-ref", ref, changed, tip)
                        origin_refs = git(origin, "for-each-ref")

                    def change_facts_after_stop_check(identity: staff.StaffId) -> None:
                        require_stopped(identity)
                        if identity == members[-1].id:
                            if checkout_returns:
                                case.worktree.mkdir()
                            else:
                                change_origin()

                    def peer_request(args: list[str], stdin: str = "",
                                     limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                                     propagate_timeout: bool = False) -> tuple[int, str]:
                        del propagate_timeout
                        if cleanup_timeout and args[0] == "_retired-copy-cleanup":
                            return 255, ""
                        result = case.remote_call(args, stdin=stdin, limit=limit)
                        if origin_changes_during_checkout and args[0] == "_retired-checkout-absent":
                            change_origin()
                        return result

                    def run(argv: list[str], cwd: Path | None = None, *,
                            settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                            ) -> subprocess.CompletedProcess[str]:
                        if "origin unreadable" in scenario and argv[3:] == [
                            "ls-remote", "--exit-code", "--heads", "--", "origin", ref,
                        ]:
                            return subprocess.CompletedProcess(argv, 128, "", "origin is unavailable")
                        return case.fake_run(argv, cwd=cwd, settings=settings)

                    unlink = Path.unlink

                    def fail_journal_unlink(path: Path, missing_ok: bool = False) -> None:
                        if path == journal:
                            case.assertIsNone(staff.by_id(case.unit_staff_id))
                            raise PermissionError("fixture journal removal failed")
                        unlink(path, missing_ok=missing_ok)

                    with ExitStack() as checks:
                        _ = checks.enter_context(mock.patch.object(shutdown, "retirement_run", side_effect=run))
                        if scenario == "peer journal unlink fails":
                            _ = checks.enter_context(mock.patch.object(Path, "unlink", fail_journal_unlink))
                        if peer_checkout:
                            if scenario == "peer unreachable":
                                _ = checks.enter_context(mock.patch.object(shutdown, "run_remote", return_value=(255, "")))
                            else:
                                _ = checks.enter_context(mock.patch.object(shutdown, "run_remote", side_effect=peer_request))
                        guess_clone = checks.enter_context(mock.patch.object(worktree_records, "main_checkout_for_word",
                            return_value=case.checkout))
                        if scenario.endswith("during liveness check"):
                            _ = checks.enter_context(mock.patch.object(staff, "require_stopped",
                                side_effect=change_facts_after_stop_check))
                        if peer_checkout and (
                            checkout_returns or origin_changes_during_checkout or slow_final_check
                            or cleanup_timeout or scenario == "peer journal unlink fails"
                        ):
                            _ = checks.enter_context(mock.patch.object(roster, "peer_snapshot",
                                return_value=roster.Roster([], [])))
                        if unconfirmed_removal or already_removed or short_staff_timeout:
                            code, output = case.retire_through_authority(tip, scenario)
                        elif slow_final_check:
                            code, output = case.retire_with_slow_final_check(tip, scenario)
                        else:
                            code, output = case.retire()
                    authority_refusal = (scenario.endswith("during liveness check") or origin_changes_during_checkout
                                         or slow_final_check)
                    expected_code = 2 if authority_refusal else int(bool(refusal))
                    case.assertEqual(code, expected_code, output)
                    if missing_peer_record:
                        guess_clone.assert_not_called()
                    if unconfirmed_removal:
                        case.assertIn("copy cleanup complete", output)
                    confirmed = "staff record is absent" if unconfirmed_removal or already_removed else "retired record removed"
                    case.assertIn(refusal or confirmed, output)
                    if slow_final_check:
                        case.assertIn(f"{refusal}. Run agents retire {case.unit_staff_id} again.", output)
                        case.assertNotIn("removal", output)
                        case.assertNotIn("removed", output)
                    if refusal.startswith("unmerged"):
                        case.assertNotIn("cannot read", output)
                    case.assertEqual(staff.by_id(case.unit_staff_id), record.by_id(case.unit_staff_id) if refusal else None)
                    case.assertTrue(members)
                    for member in members:
                        case.assertEqual(staff.by_id(member.id), member if refusal else None)
                    case.assertEqual(staff.snapshot().pending_retire, (case.unit_staff_id,) if refusal else ())
                    case.assertEqual(git(case.checkout, "for-each-ref"), local_refs)
                    case.assertEqual(git(origin, "for-each-ref"), origin_refs)
                    case.assertEqual(case.worktree.exists(), checkout_remains or checkout_returns)
                    if legacy_journal:
                        case.assertTrue(journal.exists())
                    if scenario == "peer journal unlink fails":
                        case.assertIn("fixture journal removal failed", output)
                        case.assertIn(f"Run agents retire {case.unit_staff_id} again.", output)
                        with mock.patch.object(shutdown, "run_remote", side_effect=case.remote_call):
                            code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertIn("retirement journal removed", output)
                        case.assertIn("staff record is absent", output)
                        case.assertFalse(journal.exists())
                    if cleanup_timeout:
                        case.assertIn("cleanup pending", output)
                        case.assertIn("mac: copy cleanup result is not confirmed", output)
                        case.assertIn(f"Run agents retire {case.unit_staff_id} again.", output)
                        case.assertIsInstance(staff.snapshot().retirement_cleanup.get(case.unit_staff_id),
                                              staff.RetiredUnitCopyCleanup)
                        with mock.patch.object(shutdown, "run_remote", side_effect=case.remote_call):
                            code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertIn("copy cleanup complete", output)
                        case.assertNotIn(case.unit_staff_id, staff.snapshot().retirement_cleanup)
                    case.assertEqual(case.calls, [])
                finally:
                    case.doCleanups()

        with self.subTest(scenario="unused staff id reports absence"):
            unused = fixture_runtime_id("TEST-unused-retired-unit")
            before = staff.snapshot().rows
            with (mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = shutdown.main(["retire", unused])
            self.assertEqual((code, output.getvalue(), errors.getvalue()),
                             (0, f"{unused}: staff record is absent\n", ""))
            self.assertEqual(staff.snapshot().rows, before)

    def retire_with_slow_final_check(self, tip: str, scenario: str) -> tuple[int, str]:
        _ = self.staff.staff_config(lock_seconds=2)
        remove = staff.remove_retired_unit
        run = subprocess.run
        read_origin = shutdown.retired_origin_tip_at
        read_peer = shutdown.run_remote
        writers: list[subprocess.Popen[str]] = []
        writer_id = fixture_runtime_id("other-staff-writer")
        local_origin = scenario.startswith("local")
        remote_origin = scenario.startswith("remote")
        match scenario:
            case "peer checkout timeout keeps the rows":
                peer_command = "_retired-checkout-absent"
            case _:
                peer_command = "_retired-origin-tip"
        peer_limits: dict[str, float] = {}

        def slow_reply(argv: list[str], *, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            started = time.monotonic()
            self.assertEqual(writers, [])
            with self.staff.lock_notice(self.staff.staff_file.with_name("operation.lock")) as listener:
                writer = self.staff.start_script(Path(staff.__file__), "ensure", "showrunner",
                                                 "--name=other-writer", f"--runtime-id={writer_id}")
                writers.append(writer)
                self.staff.assert_operation_blocks(writer, listener)
            _ = run([sys.executable, "-c", "import time; time.sleep(3)"],
                    timeout=timeout - (time.monotonic() - started), check=True)
            if local_origin:
                output = f"{tip}\trefs/heads/alpha-branch\n"
            else:
                output = "rc=0\n" if scenario.startswith("peer") else f"{json.dumps(tip)}\nrc=0\n"
            return subprocess.CompletedProcess(argv, 0, output, "")

        def slow_origin(checkout: Path, branch: str) -> str | staff.OriginBranchAbsent:
            with (mock.patch.object(subprocess, "run", side_effect=slow_reply),
                  mock.patch.object(shutdown, "retirement_run", new=RUN_COMMAND)):
                return read_origin(checkout, branch)

        def slow_peer(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                      propagate_timeout: bool = False) -> tuple[int, str]:
            if args[0] in ("_retired-checkout-absent", "_retired-origin-tip") and limit["kind"] == "time limit":
                peer_limits[args[0]] = limit["seconds"]
            if args[0] != peer_command:
                if args[0] == "_retired-checkout-absent":
                    time.sleep(0.1)
                return read_peer(args, stdin, limit)
            with mock.patch.object(subprocess, "run", side_effect=slow_reply):
                if propagate_timeout:
                    return remote.run_remote(args, stdin, limit, propagate_timeout=True)
                return remote.run_remote(args, stdin, limit)

        def remove_on_authority(row: staff.StaffRow, origin: staff.RetiredUnitOrigin) -> staff.RetiredUnitRemoval:
            if remote_origin:
                origin = replace(origin, machine="mac")
            return remove(row, origin)

        check = (mock.patch.object(shutdown, "retired_origin_tip_at", side_effect=slow_origin) if local_origin
                 else mock.patch.object(shutdown, "run_remote", side_effect=slow_peer))
        with check, mock.patch.object(staff, "remove_retired_unit", side_effect=remove_on_authority):
            code, output = self.retire()
        self.assertEqual(len(writers), 1, output)
        writer = writers[0]
        written, errors = writer.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(writer.returncode, 0, written + errors)
        self.assertIsNotNone(staff.by_current_session(writer_id))
        if remote_origin:
            self.assertLessEqual(peer_limits["_retired-origin-tip"], peer_limits["_retired-checkout-absent"] - 0.1)
        return code, output

    def retire_through_authority(self, tip: str, scenario: str) -> tuple[int, str]:
        remove = staff.remove_retired_unit
        short_timeout = scenario == "record removal uses a ten second staff timeout"

        def authority_reply(argv: list[str], request: str) -> subprocess.CompletedProcess[str]:
            with (mock.patch.object(staff, "is_owner", return_value=True),
                  mock.patch.object(staff, "remove_retired_unit", new=remove),
                  mock.patch.object(sys, "stdin", io.StringIO(request)),
                  mock.patch.object(staff, "require_stopped"),
                  mock.patch.object(shutdown, "retired_origin_tip_at", return_value=tip),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                code = staff.main(shlex.split(argv[-1])[2:])
            return subprocess.CompletedProcess(argv, code, output.getvalue(), errors.getvalue())

        def request(argv: list[str], *, input: str, timeout: float, **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:4], ["ssh", "-o", "BatchMode=yes", "natedev"])
            self.assertEqual(timeout, 10.0 if short_timeout else 20.0)
            reply = authority_reply(argv, input)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            match scenario:
                case "caller times out after record removal":
                    raise subprocess.TimeoutExpired(argv, timeout)
                case "caller loses SSH after record removal":
                    return subprocess.CompletedProcess(argv, 255, "", "Connection closed")
                case "caller receives invalid JSON after record removal":
                    return subprocess.CompletedProcess(argv, 0, "Incomplete reply", "")
                case "caller receives an invalid result after record removal":
                    return subprocess.CompletedProcess(argv, 0, "{}", "")
                case "retry reaches the authority after record removal":
                    with mock.patch.object(staff, "is_owner", return_value=True):
                        receipt = staff.authority_snapshot().retirement_cleanup.get(self.unit_staff_id)
                        if receipt is not None and not isinstance(receipt, str):
                            staff.finish_unit_retirement(self.unit_staff_id, receipt.token)
                    return authority_reply(argv, input)
                case _:
                    return reply

        def remove_through_authority(row: staff.StaffRow, origin: staff.RetiredUnitOrigin) -> staff.RetiredUnitRemoval:
            with (mock.patch.object(staff, "is_owner", return_value=False),
                  mock.patch.object(subprocess, "run", side_effect=request)):
                return remove(row, origin)

        if short_timeout:
            _ = self.staff.staff_config(lock_seconds=30, remote_seconds=10)
        tree = Path()
        copy_tip = ""
        if scenario.startswith("caller "):
            seed = ImmutableGitSeed.create(self.root / "copy-source", "main", "Fixture",
                                           "fixture@example.invalid", {"work.txt": "registered copy\n"})
            with registered_workspace(self.unit_staff_id, seed.checkout, "HEAD", name="lost-reply", branch="editor") as workspace:
                tree = workspace
                copy_tip = git(tree, "rev-parse", "HEAD")
        with mock.patch.object(staff, "remove_retired_unit", side_effect=remove_through_authority):
            code, output = self.retire()
        if not scenario.startswith("caller "):
            return code, output
        self.assertEqual(code, 1, output)
        self.assertIn(f"retired record removal result is not confirmed. Run agents retire {self.unit_staff_id} again.", output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertTrue(tree.is_dir(), output)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), copy_tip)
        self.assertIsInstance(staff.snapshot().retirement_cleanup.get(self.unit_staff_id), staff.RetiredUnitCopyCleanup)
        with mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call):
            code, output = self.retire()
        self.assertIn(f"removed {tree}", output)
        self.assertFalse(tree.exists())
        return code, output

    def test_retirement_refuses_a_failed_worktree_scan_before_inspecting_git_files(self) -> None:
        def fail_scan(argv: list[str], cwd: Path | None = None, *,
                      settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                      ) -> subprocess.CompletedProcess[str]:
            if argv[3:] == ["worktree", "list", "--porcelain", "-z"]:
                self.assertIsInstance(settings, conf.ConfigRead)
                return subprocess.CompletedProcess(argv, 128, f"worktree {self.root}\0\0", "scan failed")
            return self.fake_run(argv, cwd=cwd, settings=settings)

        with mock.patch.object(shutdown, "retirement_run", side_effect=fail_scan):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "Retirement failed: cannot list Git worktrees: scan failed. Retirement removed nothing. " +
            f"Run agents retire {self.unit_staff_id} again.",
        ])
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.calls, [])


    def test_one_retirement_shares_settings_through_validation_and_cleanup(self) -> None:
        with mock.patch.object(conf, "read", wraps=conf.read) as reads:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual([call.args[0] for call in reads.call_args_list if call.args[0] == "production"],
                         ["production"])
        self.assertFalse(self.worktree.exists())

    def test_external_command_reads_current_settings_for_the_named_request(self) -> None:
        with mock.patch.object(conf, "read", wraps=conf.read) as reads:
            result = RUN_COMMAND([sys.executable, "-c", "print('fixture command')"],
                                 settings=UseConfiguredValue.CURRENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "fixture command\n")
        reads.assert_called_once_with("production")

    def test_external_termination_reads_current_settings_for_the_named_request(self) -> None:
        with (mock.patch.object(conf, "read", wraps=conf.read) as reads,
              mock.patch.object(os, "kill") as send,
              mock.patch.object(shutdown, "retirement_alive", return_value=False)):
            left = shutdown.retirement_terminate([1234], {1234: "fixture"}, settings=UseConfiguredValue.CURRENT)
        self.assertEqual(left, [])
        send.assert_called_once_with(1234, signal.SIGTERM)
        reads.assert_called_once_with("production")

    def test_sigterm_wait_reads_the_retirement_settings_once(self) -> None:
        with (mock.patch.object(conf, "read", wraps=conf.read) as reads,
              mock.patch.object(os, "kill") as send,
              mock.patch.object(shutdown, "retirement_alive", return_value=False)):
            self.assertEqual(shutdown.retirement_terminate([1234], {1234: "fixture"}), [])
        send.assert_called_once_with(1234, signal.SIGTERM)
        reads.assert_called_once_with("production")

    def test_retirement_commands_use_only_the_remaining_operation_budget(self) -> None:
        path = self.limits(command="900")
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(time, "monotonic", return_value=100.0),
              worker_lifecycle.operation_deadline(deadline=100.25),
              mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
            _ = RUN_COMMAND(["fixture-command"])
            self.assertEqual(run.call_args.kwargs["timeout"], 0.25)
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(time, "monotonic", return_value=100.0),
              worker_lifecycle.operation_deadline(deadline=99.0),
              mock.patch.object(subprocess, "run") as run):
            with self.assertRaises(worker_lifecycle.OperationDeadlineExpired):
                _ = RUN_COMMAND(["fixture-command"])
            run.assert_not_called()

    def test_retirement_sigterm_wait_stops_at_the_shared_operation_deadline(self) -> None:
        path = self.limits(poll="1", wait="10")
        now = 100.0
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(time, "monotonic", side_effect=lambda: now),
              mock.patch.object(time, "sleep", side_effect=sleep),
              mock.patch.object(os, "kill") as send,
              mock.patch.object(shutdown, "retirement_alive", return_value=True),
              worker_lifecycle.operation_deadline(deadline=100.25)):
            with self.assertRaises(worker_lifecycle.OperationDeadlineExpired):
                _ = shutdown.retirement_terminate([1234], {1234: "fixture"})
        send.assert_called_once_with(1234, signal.SIGTERM)
        self.assertEqual(sleeps, [0.25])

    def test_changed_command_timeout_is_read_at_each_use_without_reloading_the_module(self) -> None:
        path = self.limits(command="17")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}), \
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            _ = RUN_COMMAND(["fixture-command"])
            self.assertEqual(run.call_args.kwargs["timeout"], 17)
            _ = self.limits(command="23")
            _ = RUN_COMMAND(["fixture-command"])
            self.assertEqual(run.call_args.kwargs["timeout"], 23)

    def test_changed_poll_and_term_wait_control_real_sigterm_loop_and_cap_the_last_sleep(self) -> None:
        path = self.limits()
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}):
            for poll, wait in ((0.3, 0.8), (0.7, 1.2)):
                with self.subTest(poll=poll, wait=wait):
                    _ = self.limits(poll=str(poll), wait=str(wait))
                    with (mock.patch.object(os, "kill") as send_signal,
                          mock.patch.object(shutdown, "retirement_alive", return_value=True),
                          mock.patch.object(time, "monotonic", side_effect=[0, 0, wait - 0.1, wait]),
                          mock.patch.object(time, "sleep") as sleep):
                        left = shutdown.retirement_terminate([1234], {1234: "fixture"})
                    send_signal.assert_called_once_with(1234, signal.SIGTERM)
                    self.assertEqual(len(sleep.call_args_list), 2)
                    self.assertEqual(sleep.call_args_list[0].args, (poll,))
                    self.assertAlmostEqual(cast(float, sleep.call_args_list[1].args[0]), 0.1)
                    self.assertEqual(left, ["fixture: still runs after SIGTERM"])

    def test_an_explicit_shorter_wait_caps_the_configured_term_wait(self) -> None:
        path = self.limits(poll="1", wait="10")
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}),
              mock.patch.object(os, "kill"),
              mock.patch.object(shutdown, "retirement_alive", return_value=True),
              mock.patch.object(time, "monotonic", side_effect=[0, 0, 0.1]),
              mock.patch.object(time, "sleep") as sleep):
            _ = shutdown.retirement_terminate([1234], {1234: "fixture"}, wait=0.1)
        sleep.assert_called_once_with(0.1)


    def test_a_missing_retirement_config_file_refuses_with_its_path_and_key(self) -> None:
        path = self.root / "absent" / "production.conf"
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(path).parent)}), self.assertRaises(conf.Unusable) as error:
            _ = RUN_COMMAND(["fixture-command"])
        self.assertIn(str(path), str(error.exception))
        self.assertIn("retire_command_timeout_seconds", str(error.exception))

    @override
    def build_repository(self) -> None:
        origin = self.root / "origin.git"
        _ = git(self.root, "init", "-q", "--bare", "-b", "main", str(origin))
        self.checkout = self.root / "checkout"
        _ = git(self.root, "clone", "-q", str(origin), str(self.checkout))
        for setting in (("user.email", "test@example.invalid"), ("user.name", "test"), ("commit.gpgsign", "false")):
            _ = git(self.checkout, "config", *setting)
        _ = (self.checkout / "Cargo.toml").write_text("[workspace]\n")
        self.worktree = self.root / "alpha-wt"
        self.doc = self.checkout / "alpha-production.md"
        _ = self.doc.write_text(
            "# Production\n",
            encoding="utf-8")
        _ = git(self.checkout, "add", "-A")
        _ = git(self.checkout, "commit", "-q", "-m", "production")
        _ = git(self.checkout, "worktree", "add", "-q", "-b", "alpha-branch", str(self.worktree))
        (self.worktree / "docs/plans").mkdir(parents=True, exist_ok=True)
        _ = (self.worktree / "work.txt").write_text("done\n", encoding="utf-8")
        _ = git(self.worktree, "add", "work.txt")
        _ = git(self.worktree, "commit", "-q", "-m", "checkpoint(alpha): the work")
        _ = git(self.checkout, "push", "-q", "origin", "main", "alpha-branch")
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge alpha", "alpha-branch")
        exclude = self.checkout / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        _ = exclude.write_text("/.unit.toml\n", encoding="utf-8")
        _ = (self.worktree / ".unit.toml").write_text(
            'plan = "docs/plans/alpha.md"\nport = 1\nresponsibilities = ["scripts"]\n', encoding="utf-8")

    @override
    def setUp(self) -> None:
        _ = self.enterContext(fake_cargo_output_roots(children=True))
        self.staff = ShutdownStaffFixture()
        self.staff.setUp()
        self.addCleanup(self.staff.doCleanups)
        self.restore_repository()
        from scripts.production.staff_test_support import private_publication_peer

        _ = self.enterContext(private_publication_peer(self.root))
        config = shutdown_fixture_configuration(self.root)
        _ = self.limits()
        environment = retirement_copies_environment(self.root)
        self.enterContext(mock.patch.dict(os.environ, {**config, **environment, "CONF_DIR": str(self.root)}))
        runs = self.root / "runs"
        self.run_folder = runs / "run-1"
        self.run_folder.mkdir(parents=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(self.run_folder)})))
        holds = self.root / "holds"
        holds.mkdir()
        _ = (holds / DIRECTOR).write_text("{}", encoding="utf-8")

        self.calls = []
        self.claude = [session(DIRECTOR, "alpha", 4101), session(SEAT, "alpha-seat", 4102)]
        _ = self.staff.record_production("alpha", self.doc)
        parent = fixture_member("showrunner", name="alpha")
        self.unit_staff_id = fixture_member("unit", name="alpha", parent=parent.id, runtime_id=DIRECTOR,
                         worktree=staff.PresentWorktree(remote.local_machine(), self.worktree)).id
        member = fixture_member("worker", name="seat", parent=self.unit_staff_id, runtime_id=SEAT)
        atomic_file.write_text_atomic(self.run_folder / "progress_history_state.json",
                                     json.dumps({"owner_staff_id": str(self.unit_staff_id)}))
        self.pane_world.add(member, "w1:p2")
        self.pane_world.bind_process_root(self)
        production = read_production("alpha")

        def production_of(_production_name: str, *, record: staff.StaffSnapshot) -> Production:
            del record
            return production

        def nothing_inside(_worktree: Path) -> list[int]:
            return []

        def no_reservations(_worktree: Path) -> tuple[str, ...]:
            return ()

        def session_processes(session_id: str) -> sessions.SessionProcesses:
            return sessions.SessionProcesses(tuple(item["pid"] for item in self.claude if item["sessionId"] == session_id))

        def session_liveness(session_id: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            owner = next((item for item in self.claude if item["sessionId"] == session_id), None)
            if owner:
                return sessions.LiveSessionProcess(owner["pid"])
            marked = unit_lookup.labeled_session("alpha", "alpha")
            if marked and isinstance(marked.claude, unit_lookup.LiveClaude) and marked.claude.session_id == session_id:
                return sessions.LiveSessionProcess(marked.claude.pid)
            return sessions.SessionNotLive()

        self.enterContext(mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
                                                       "RETIRE_UNIT_RUN_ROOT": str(runs),
                                                       "BUILD_HOLD_DIR": str(holds),
                                                       "DESIGN_ROLES_STATE": str(self.root / "design-roles"),
                                                       "DESIGN_OWNERSHIP_STATE": str(self.root / "design-ownership")}))
        _ = self.enterContext(mock.patch.object(shutdown, "MAC_CLAIMS", self.root / "claims"))
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_production_of", production_of))
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_run", self.fake_run))
        _ = self.enterContext(mock.patch.object(shutdown, "read_peer_retirement_mirrors", side_effect=self.peer_mirror_call))
        _ = self.enterContext(mock.patch.object(stop_resume, "stop", self.stop_session))
        _ = self.enterContext(mock.patch.object(unit_move, "processes_inside", nothing_inside))
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_reservations", no_reservations))
        _ = self.enterContext(mock.patch.object(sessions, "session_processes", session_processes))
        _ = self.enterContext(mock.patch.object(sessions, "session_liveness", session_liveness))
        self.marked = unit_lookup.LabeledSession(
            "alpha", unit_lookup.LiveClaude("alpha", DIRECTOR, "/nonexistent.sock", 4101), HerdrPlace("alpha", "w1:p1"))

        def labeled_session(_production_name: str, _name: str) -> unit_lookup.LabeledSession | None:
            return self.marked

        self.config = self.root / "config"
        self.enterContext(mock.patch.dict(os.environ, {"HERDR_PANE_RECORD_DIR": str(self.root / "panes")}))
        _ = self.enterContext(mock.patch.object(pane_record, "RECORD_DIR", self.root / "panes"))
        _ = self.enterContext(mock.patch.object(staff_pane_record, "RECORD_DIR", self.root / "panes"))
        pane_record.write("alpha", pane_record.launch("w1:p1", DIRECTOR, str(self.worktree),
            {"CLAUDE_CONFIG_DIR": str(self.config), ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "alpha"}, ["claude", "-n", "alpha"]))
        def process_info(*_arguments: str, deadline: float = math.inf) -> dict[str, object]:
            del deadline
            # Existing cases launch Claude with exec: it replaces the pane's shell.
            pid = self.marked.claude.pid if self.marked and isinstance(self.marked.claude, unit_lookup.LiveClaude) else 4101
            return {"process_info": {"shell_pid": pid}}

        _ = self.enterContext(mock.patch.object(unit_lookup, "labeled_session", labeled_session))
        _ = self.enterContext(mock.patch.object(herdr.Herdr, "result", side_effect=process_info))
        pane_patches = [
            cast(object, self.enterContext(mock.patch.object(worker_panes, "_client", return_value=self.pane_world))),
            cast(object, self.enterContext(mock.patch.object(herdr, "Herdr", return_value=self.pane_world))),
            cast(object, self.enterContext(mock.patch.object(herdr, "native_process", side_effect=self.pane_world.native_process))),
            cast(object, self.enterContext(mock.patch.object(herdr, "_startup_processes", side_effect=self.pane_world.descendants))),
        ]
        self.addCleanup(pane_patches.clear)
        _ = self.enterContext(mock.patch.object(sessions, "config_dirs", lambda: [self.config]))
        _ = self.enterContext(mock.patch.object(session_records, "config_dirs", lambda: [self.config]))
        self.transcript(self.worktree)

    def transcript(self, cwd: Path) -> None:
        folder = self.config / "projects" / worktree_links.project_folder(cwd)
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / f"{DIRECTOR}.jsonl").write_text(json.dumps({"entrypoint": "cli", "cwd": str(cwd)}) + "\n")

    def fake_run(self, argv: list[str], cwd: Path | None = None, *,
                 settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> subprocess.CompletedProcess[str]:
        """Git runs for real; every other command is recorded and answered."""
        del settings
        if argv[0] == "git" or Path(argv[0]).name == "notifier.sh":
            return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
        call = [Path(argv[1]).name, *argv[2:]] if argv[0] == sys.executable else argv
        self.calls.append(call)
        if call[:2] == ["build_hold.py", "release"]:
            self.assertEqual(Path(argv[1]), Path(shutdown.__file__).resolve().parents[1] / "build_hold/build_hold.py")
            (Path(os.environ["BUILD_HOLD_DIR"]) / call[call.index("--holder") + 1]).unlink(missing_ok=True)
        stdout = ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def stop_session(self, identity: str, *, deadline: float = math.inf) -> stop_resume.Stopped | stop_resume.NotRunning:
        del deadline
        self.calls.append(["stop_resume.stop", identity])
        owner = next((item for item in self.claude if item["sessionId"] == identity), None)
        self.claude = [item for item in self.claude if item["sessionId"] != identity]
        for pane, (pid, family, arguments) in tuple(self.pane_world.foreground.items()):
            del family, arguments
            if self.pane_world.processes[pid].identity.id == identity:
                del self.pane_world.foreground[pane]
        if self.marked and isinstance(self.marked.claude, unit_lookup.LiveClaude) and self.marked.claude.session_id == identity:
            self.marked = None
        return stop_resume.Stopped(identity, owner["pid"]) if owner else stop_resume.NotRunning(identity)

    def retire(self, *arguments: str, reference: str = "") -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = shutdown.main(["retire", reference or str(self.unit_staff_id), *arguments])
        return code, output.getvalue()

    def peer_mirror_call(self, identity: staff.StaffId) -> tuple[int, str]:
        self.assertEqual(identity, self.unit_staff_id)
        output = io.StringIO()
        with (mock.patch.object(copies, "remote_registry", return_value=self.root / "peer-mirrors"),
              redirect_stdout(output)):
            code = shutdown.main(["_retire-check-mirrors", identity])
        return code, output.getvalue()

    def remote_call(self, args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                    propagate_timeout: bool = False) -> tuple[int, str]:
        del limit, propagate_timeout
        output = io.StringIO()
        receiver = "mac"
        if args[:1] == ["_retire-production"]:
            receiver = "natedev"
        elif args == ["_unit-local"]:
            payload = cast(dict[str, object], json.loads(stdin))
            rows = [staff.StaffRow.from_json(value) for value in cast(list[object], payload["rows"])]
            row = next(member for member in rows if member.id == payload["identity"])
            if not isinstance(row.worktree, staff.WorktreeUnfilled) and row.worktree.machine != "mac":
                receiver = "nates-macbook-pro.example.net"

        def read_protection(_host: remote.MachineAlias, *arguments: str) -> subprocess.CompletedProcess[str]:
            locations = [self.checkout]
            if self.remote_protection_document is not None:
                locations.append(self.remote_protection_document.parent)
            if (arguments[:2] == ("git", "-C") and arguments[3:] == ("symbolic-ref", "--quiet", "HEAD")
                    and Path(arguments[2]) in locations):
                return subprocess.run(arguments, check=False, capture_output=True, text=True,
                                      env=fixture_git_environment())
            action, path = arguments
            self.assertEqual(action, "cat")
            document = Path(path)
            self.assertIn(document, (self.doc, self.remote_protection_document))
            return subprocess.CompletedProcess(arguments, 0, document.read_text(encoding="utf-8"), "")

        with (mock.patch.object(sys, "stdin", io.StringIO(stdin)),
              mock.patch.object(shutdown, "local_machine", return_value=receiver),
              mock.patch.object(remote, "local_machine", return_value=receiver),
              mock.patch.object(production_doc, "_remote_protection_command", side_effect=read_protection),
              mock.patch.object(shutdown, "other_machine", return_value="natedev"),
              mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "remote-shutdown")}),
              redirect_stdout(output)):
            code = shutdown.main(args)
        return code, output.getvalue()

    def move_to_other_machine(self, machine: str = "mac") -> staff.StaffRow:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        row = staff.set_worktree(row.id, staff.PresentWorktree(machine, self.worktree), expected=row.worktree)
        _ = self.enterContext(mock.patch.object(shutdown, "run_remote", side_effect=self.remote_call))
        _ = self.enterContext(mock.patch.object(roster, "peer_snapshot", return_value=roster.Roster([], [])))
        return row

    def stops(self) -> list[list[str]]:
        return self.calls.copy()

    def unit_worktree(self) -> staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        return row.worktree


    def test_retirement_retries_cleanup_from_the_journal_after_record_removal(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        tip = git(self.worktree, "rev-parse", "HEAD")
        with mock.patch.object(shutdown, "retirement_remove", side_effect=OSError("TEST interrupted retirement")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("interrupted retirement", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), tip)
        self.assertIn("Cleanup journal retained.", output)
        self.assertIn(f"agents retire {row.id}", output)
        self.assertTrue(shutdown.retirement_journal(row).exists())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertFalse(self.worktree.exists())
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

    def test_retirement_claim_blocks_checkout_assignment_during_cleanup_and_retry(self) -> None:
        row = self.move_to_other_machine()
        parent = row.parent
        assert isinstance(parent, staff.ReportsTo)
        replacement = fixture_member("unit", name="replacement", parent=parent.id)
        alias = self.worktree.parent / ".." / self.worktree.parent.name / self.worktree.name
        claimed = staff.PresentWorktree("mac", alias)
        identity = fixture_runtime_id("retirement-replacement-admission")
        refusal = (f"{alias}: agents retire {row.id} holds this checkout. "
                   "The hold ends automatically when that retire finishes.")
        release = shutdown.retirement_release_reservations

        def try_to_assign(unit: shutdown.RetiringUnit, *, settings: conf.ConfigRead) -> None:
            self.assertEqual(remote.local_machine(), "mac")
            self.assertIsNone(staff.authority_snapshot().by_id(row.id))
            with mock.patch.object(remote, "local_machine", return_value="natedev"):
                with self.assertRaises(staff.StaffRefused) as admission:
                    _ = staff.ensure("unit", name="new", parent=parent, worktree=claimed, runtime_id=identity)
                self.assertEqual(str(admission.exception), refusal)
                with self.assertRaises(staff.StaffRefused) as update:
                    _ = staff.set_worktree(replacement.id, claimed, expected=replacement.worktree)
                self.assertEqual(str(update.exception), refusal)
                _ = staff.ensure("unit", name="other-host", parent=parent,
                                 worktree=staff.PresentWorktree("natedev", alias),
                                 runtime_id=fixture_runtime_id("retirement-other-host"))
            release(unit, settings=settings)

        with mock.patch.object(shutdown, "retirement_release_reservations", side_effect=try_to_assign) as attempt:
            with mock.patch.object(shutdown, "retirement_remove", return_value=["fixture cleanup refusal"]):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("fixture cleanup refusal", output)
            self.assertTrue(self.worktree.exists())
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(attempt.call_count, 2)
        self.assertFalse(self.worktree.exists())
        admitted = staff.ensure("unit", name="new", parent=parent, worktree=claimed, runtime_id=identity)
        self.assertEqual(admitted.worktree, claimed)

    def test_local_retirement_reuses_the_journal_after_an_authority_write_fails(self) -> None:
        copy_failures = ("copy receipt publication fails before replace", "copy receipt durability is unconfirmed")
        for scenario in ("present worktree", "removed worktree with a saved token", *copy_failures, *self.RETIRED_JOURNAL_CASES):
            with self.subTest(scenario=scenario):
                separate_case = scenario != "present worktree"
                case = RetireUnitTests() if separate_case else self
                if separate_case:
                    case.setUp()
                try:
                    if scenario in copy_failures:
                        case.check_copy_receipt_write_failure(replaced=scenario == copy_failures[1])
                        continue
                    removed = scenario == "removed worktree with a saved token"
                    if removed:
                        case.park_without_worktree()
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    journal = shutdown.retirement_journal(row)
                    if scenario in self.RETIRED_JOURNAL_CASES:
                        case.check_retired_record_journal(row, journal, scenario)
                        continue
                    token = ""
                    if removed:
                        assert isinstance(row.worktree, staff.RemovedWorktree)
                        token = case.save_retirement_before_staff_write(row)
                    with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=staff.StaffUnreadable("fixture write failed")):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    case.assertIn("fixture write failed", output)
                    case.assertEqual(staff.by_id(row.id), row)
                    case.assertEqual(case.stops(), [])
                    saved = journal.read_bytes()
                    if token:
                        facts = cast(dict[str, object], json.loads(saved))
                        case.assertEqual(facts["cleanup_token"], token)

                    def lose_response(unit: staff.StaffRow, parent: staff.StaffRow, workers: Sequence[staff.StaffRow], token: str) -> None:
                        case.assertEqual(journal.read_bytes(), saved)
                        remove(unit, parent, workers, token)
                        raise staff.StaffUnreadable("fixture response lost")

                    remove = staff.remove_unit_for_retirement
                    with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=lose_response):
                        code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertEqual(output.splitlines(), [
                        "Staff removal response failed: fixture response lost. Cleanup journal retained. " +
                        f"Run agents retire {row.id} again.",
                    ])
                    case.assertIsNone(staff.by_id(row.id))
                    case.assertEqual(journal.read_bytes(), saved)
                    case.assertEqual(case.stops(), [])
                    code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertFalse(journal.exists())
                    case.assertFalse(case.worktree.exists())
                    case.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                finally:
                    if separate_case:
                        case.doCleanups()

    def check_copy_receipt_write_failure(self, *, replaced: bool) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        with registered_workspace(row.id, self.checkout, "HEAD", name="editor", branch="editor") as tree:
            pass
        original_replace = os.replace
        original_sync = atomic_file.sync_folder
        failed = False

        def replace_record(source: str | Path, destination: str | Path) -> None:
            if Path(destination) == self.staff.staff_file:
                raise OSError("fixture replace failed")
            original_replace(source, destination)

        def sync_receipt(directory: Path) -> None:
            nonlocal failed
            if directory == self.staff.staff_file.parent and not failed and staff.by_id(row.id) is None:
                failed = True
                raise OSError("fixture staff folder sync failed")
            original_sync(directory)

        failure = (mock.patch.object(atomic_file, "sync_folder", sync_receipt) if replaced
                   else mock.patch.object(os, "replace", replace_record))
        with failure:
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("fixture staff folder sync failed" if replaced else "fixture replace failed", output)
        self.assertNotIn(f"removed {tree}", output)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), git(self.checkout, "rev-parse", "HEAD"))
        record = staff.authority_snapshot()
        self.assertEqual(record.by_id(row.id), None if replaced else row)
        if replaced:
            self.assertIsInstance(record.retirement_cleanup.get(row.id), staff.RetiredUnitCopyCleanup)
        else:
            self.assertNotIn(row.id, record.retirement_cleanup)
        self.assertFalse(shutdown.retirement_journal(row).exists())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(f"removed {tree}", output)
        self.assertFalse(tree.exists())
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

    def test_retirement_keeps_a_worker_added_after_the_cleanup_snapshot(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        added: list[staff.StaffRow] = []

        pane = shutdown.retirement_pane

        def admit_worker(member: staff.StaffRow, record: staff.StaffSnapshot) -> shutdown.RetiringPane | herdr.NoPane:
            added.append(fixture_worker("late-worker", row.id))
            return pane(member, record)

        with mock.patch.object(shutdown, "retirement_pane", side_effect=admit_worker):
            code, output = self.retire()
        self.assertNotEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            f"The unit's workers changed before retirement. Retirement removed nothing. Run agents retire {row.id} again."
        ])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(staff.by_id(added[0].id), added[0])
        self.assertEqual(self.stops(), [])

    def test_remote_retirement_keeps_a_unit_resumed_on_the_worktree_host(self) -> None:
        row = self.move_to_other_machine()
        worker, = staff.snapshot().find(kind="worker", parent=row.id)
        read_liveness = session_records.session_liveness
        resumed = False
        lock_refusals: dict[staff.StaffId, str] = {}

        def resume_after_stop(_identity: str) -> None:
            nonlocal resumed
            self.assertEqual(remote.local_machine(), "mac")
            for member in (row, worker):
                try:
                    with staff.slot_operation(member.id, member.name, join=False):
                        pass
                except staff.StaffRefused as error:
                    lock_refusals[member.id] = str(error)
            resumed = True

        def liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
            if resumed and identity == row.current_session and remote.local_machine() == "mac":
                self.assertNotIn("STAFF_OPERATION_FD", os.environ)
                with self.assertRaisesRegex(staff.StaffRefused, "another operation holds this row"):
                    with staff.slot_operation(row.id, row.name, join=False):
                        self.fail("the resume lock must be held during the liveness check")
                return sessions.LiveSessionProcess(4101)
            observed = read_liveness(identity)
            assert isinstance(observed, (sessions.LiveSessionProcess, sessions.SessionNotLive))
            return observed

        with (mock.patch.object(copies, "remove_trees", side_effect=resume_after_stop),
              mock.patch.object(session_records, "session_liveness", side_effect=liveness)):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Session cleanup is incomplete:", output)
        self.assertIn("native session is live", output)
        self.assertIn(f"Cleanup journal retained. Run agents retire {row.id} again.", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(lock_refusals.keys(), {row.id, worker.id})
        self.assertTrue(all("another operation holds this row" in refusal for refusal in lock_refusals.values()))

    def test_remote_retirement_refuses_stale_staff_or_production_before_cleanup(self) -> None:
        for changed in ("parent binding", "parent document", "merge branch", "workers"):
            with self.subTest(changed=changed):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    expected: list[staff.StaffRow] = []
                    branch = "refs/heads/alpha-branch"
                    tip = git(case.worktree, "rev-parse", branch)

                    def change_after_request(args: list[str], stdin: str = "",
                                             limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
                        if args == ["_unit-local"] and not expected:
                            parent = staff.snapshot().parent_of(row)
                            assert parent is not None
                            if changed == "parent binding":
                                other = fixture_member("showrunner", name="other-production")
                                expected.append(staff.move(row.id, staff.ReportsTo(other.id)))
                            else:
                                expected.append(row)
                                if changed == "parent document":
                                    _ = staff.set_doc(parent.id, staff.LiveDoc(remote.local_machine(), case.root / "replacement.md"))
                                elif changed == "merge branch":
                                    _ = git(case.checkout, "switch", "-c", "next")
                                else:
                                    _ = fixture_worker("late-worker", row.id)
                        return case.remote_call(args, stdin, limit)

                    with (mock.patch.object(shutdown, "run_remote", side_effect=change_after_request),
                          mock.patch.object(copies, "remove_trees") as remove):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    subject = {"parent binding": "unit", "workers": "unit's workers"}.get(changed, "production")
                    case.assertEqual(output.splitlines(), [
                        f"The {subject} changed before retirement. Retirement removed nothing. Run agents retire {row.id} again."
                    ])
                    case.assertEqual(staff.by_id(row.id), expected[0])
                    case.assertEqual(case.stops(), [])
                    remove.assert_not_called()
                    case.assertTrue(case.worktree.is_dir())
                    case.assertEqual(git(case.checkout, "rev-parse", branch), tip)
                    case.assertEqual(git(case.root / "origin.git", "rev-parse", branch), tip)
                    case.assertFalse((case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())
                finally:
                    case.doCleanups()

    def test_remote_retirement_removes_the_row_before_cleanup_can_race_a_transfer(self) -> None:
        for transfer_before_removal in (True, False):
            with self.subTest(transfer_before_removal=transfer_before_removal):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    receiving = fixture_member("showrunner", name="receiving")
                    tip = git(case.worktree, "rev-parse", "HEAD")
                    pane = shutdown.retirement_pane

                    def transfer_before_cleanup(member: staff.StaffRow, record: staff.StaffSnapshot) -> shutdown.RetiringPane | herdr.NoPane:
                        if transfer_before_removal:
                            _ = staff.move(row.id, staff.ReportsTo(receiving.id))
                        return pane(member, record)

                    def check_absence(_identity: str) -> None:
                        with case.assertRaises(staff.StaffNotFound):
                            _ = staff.move(row.id, staff.ReportsTo(receiving.id))
                        with case.assertRaises(staff.StaffNotFound):
                            _ = staff.change_director(row.id, staff.ShowrunnerRole(
                                row.name, receiving.id, staff.LiveDoc("mac", case.root / "new.md")))

                    with (mock.patch.object(shutdown, "retirement_pane", side_effect=transfer_before_cleanup),
                          mock.patch.object(copies, "remove_trees", side_effect=check_absence) as cleanup):
                        code, output = case.retire()
                    if transfer_before_removal:
                        case.assertEqual(code, 1, output)
                        case.assertEqual(output.splitlines(), [
                            f"The unit or its production changed before retirement. Retirement removed nothing. Run agents retire {row.id} again."
                        ])
                        case.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(receiving.id)))
                        case.assertEqual(case.stops(), [])
                        cleanup.assert_not_called()
                        case.assertEqual(git(case.worktree, "rev-parse", "HEAD"), tip)
                        case.assertEqual(git(case.root / "origin.git", "rev-parse", "alpha-branch"), tip)
                    else:
                        case.assertEqual(code, 0, output)
                        cleanup.assert_called_once_with(str(row.id))
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertFalse(case.worktree.exists())
                finally:
                    case.doCleanups()

    def test_retirement_removes_an_old_record_with_a_removed_worktree(self) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        self.assertIsInstance(row.worktree, staff.RemovedWorktree)
        local_tip = git(self.checkout, "rev-parse", "alpha-branch")
        origin_tip = git(self.root / "origin.git", "rev-parse", "alpha-branch")
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), local_tip)
        self.assertEqual(git(self.root / "origin.git", "rev-parse", "alpha-branch"), origin_tip)

    def test_retirement_keeps_local_and_origin_tips_that_change_after_the_check(self) -> None:
        for where in ("local", "origin", "origin after checkout removal"):
            with self.subTest(where=where):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    branch = "refs/heads/alpha-branch"
                    old = git(case.checkout, "rev-parse", branch)
                    new = git(case.checkout, "commit-tree", "-p", old, "-m", "New work", f"{old}^{{tree}}")
                    origin = case.root / "origin.git"
                    release = worktrees.release_worktree_pair

                    def advance(_identity: str) -> None:
                        if where == "local":
                            _ = git(case.checkout, "update-ref", branch, new, old)
                        elif where == "origin":
                            _ = git(case.checkout, "push", "-q", "origin", f"{new}:{branch}")

                    def release_after_removal(path: Path) -> None:
                        if where == "origin after checkout removal":
                            _ = git(case.checkout, "push", "-q", "origin", f"{new}:{branch}")
                        release(path)

                    with (mock.patch.object(copies, "remove_trees", side_effect=advance),
                          mock.patch.object(worktrees, "release_worktree_pair", side_effect=release_after_removal)):
                        code, output = case.retire()
                    side = "local" if where == "local" else "origin"
                    removed = where == "origin after checkout removal"
                    checkout = "absent" if removed else "present"
                    message = (f"The {side} branch changed after the merge check. The checkout is {checkout}. " +
                               f"This attempt removed no branch refs. Run agents retire {row.id} again.")
                    self.assertEqual(code, 1, output)
                    self.assertEqual(output.splitlines(), [message])
                    self.assertIsNone(staff.by_id(row.id))
                    self.assertEqual(git(case.checkout, "rev-parse", branch), new if where == "local" else old)
                    self.assertEqual(git(origin, "rev-parse", branch), old if where == "local" else new)
                    self.assertEqual(case.worktree.is_dir(), not removed)
                    self.assertTrue(shutdown.retirement_journal(row).exists())
                finally:
                    case.doCleanups()

    def test_retirement_reports_a_missing_staff_receipt_before_checkout_removal(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        read_staff = staff.authority_snapshot
        confirm_receipt = True

        def finish_copy_cleanup(_identity: str) -> None:
            nonlocal confirm_receipt
            confirm_receipt = False

        def authority() -> staff.StaffSnapshot:
            record = read_staff()
            return record if confirm_receipt else replace(record, retirement_cleanup={})

        with (mock.patch.object(staff, "authority_snapshot", side_effect=authority),
              mock.patch.object(copies, "remove_trees", side_effect=finish_copy_cleanup)):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The staff record does not confirm retirement. The checkout is present. " +
            f"This attempt removed no branch refs. Run agents retire {row.id} again."
        ])
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(self.worktree.is_dir())
        self.assertTrue(shutdown.retirement_journal(row).exists())
        self.assertTrue(git(self.checkout, "branch", "--list", "alpha-branch"))
        self.assertTrue(git(self.root / "origin.git", "branch", "--list", "alpha-branch"))

    def test_retirement_classifies_origin_push_failures_and_reports_completed_removals(self) -> None:
        for failure in ("origin mismatch", "push destination changes before the final tip check",
                        "push destination changes during the final tip read", "named origin receive pack",
                        "stale lease", "unrelated push error", "stale lease with local ref absent"):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    ref = "refs/heads/alpha-branch"
                    old = git(case.checkout, "rev-parse", ref)
                    new = git(case.checkout, "commit-tree", "-p", old, "-m", "New tip", f"{old}^{{tree}}")
                    local_absent = failure == "stale lease with local ref absent"
                    if failure == "origin mismatch" or failure.startswith("push destination changes"):
                        origin = case.root / "origin.git"
                        push_origin = case.root / "push.git"
                        _ = git(case.root, "clone", "-q", "--bare", str(origin), str(push_origin))

                        def change_push_destination() -> None:
                            _ = git(case.checkout, "remote", "set-url", "--push", "origin", str(push_origin))

                        check_tips = shutdown.require_retirement_branch_tips
                        origin_tip = shutdown.retirement_origin_tip

                        def check_branch(unit: shutdown.RetiringUnit, tips: merged_branch.BranchTips, *,
                                         settings: conf.ConfigRead, origin_protected: bool = False) -> None:
                            if failure.endswith("before the final tip check") and not case.worktree.exists():
                                change_push_destination()
                            check_tips(unit, tips, settings=settings, origin_protected=origin_protected)

                        def read_tip(unit: shutdown.RetiringUnit, branch_ref: str, *,
                                     settings: conf.ConfigRead) -> merged_branch.PresentTip | merged_branch.AbsentTip:
                            tip = origin_tip(unit, branch_ref, settings=settings)
                            if failure.endswith("during the final tip read") and branch_ref == ref and not case.worktree.exists():
                                change_push_destination()
                            return tip

                        if failure == "origin mismatch":
                            change_push_destination()
                        case.pane_world.add(row, "w1:p1", live=False)
                        with (mock.patch.object(shutdown, "require_retirement_branch_tips", side_effect=check_branch),
                              mock.patch.object(shutdown, "retirement_origin_tip", side_effect=read_tip)):
                            code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertIn("Origin mismatch between", output)
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertEqual(git(case.checkout, "rev-parse", ref), old)
                        case.assertEqual(git(origin, "rev-parse", ref), old)
                        case.assertEqual(git(push_origin, "rev-parse", ref), old)
                        if failure != "origin mismatch":
                            case.assertFalse(case.worktree.exists())
                            case.assertNotIn("w1:p1", case.pane_world.locations)
                            case.assertFalse(shutdown.retirement_journal(row).exists())
                        continue
                    if failure == "named origin receive pack":
                        origin = case.root / "origin.git"
                        invocation = case.root / "receive-pack.log"
                        receive_pack = case.root / "receive-pack"
                        write_text_atomic(receive_pack, "#!/bin/sh\n" +
                            f"printf '%s\\n' \"$1\" > {shlex.quote(str(invocation))}\n" +
                            'exec git-receive-pack "$@"\n')
                        receive_pack.chmod(0o755)
                        _ = git(case.checkout, "config", "remote.origin.receivepack", str(receive_pack))
                        code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertTrue(invocation.exists(), output)
                        case.assertEqual(invocation.read_text(encoding="utf-8").splitlines(), [str(origin)])
                        case.assertEqual(git(origin, "branch", "--list", "alpha-branch"), "")
                        continue
                    if local_absent:
                        case.save_active_retirement_without_checkout()
                        _ = git(case.checkout, "update-ref", "-d", ref, old)
                    push = origin_deletion._git  # pyright: ignore[reportPrivateUsage]

                    def after_lease(repository: Path, timeout: float, *args: str,
                                    stable_locale: bool = False) -> subprocess.CompletedProcess[str]:
                        if args[:1] == ("push",) or args[4:5] == ("push",):
                            if failure == "unrelated push error":
                                return subprocess.CompletedProcess(args, 1, "", "permission denied to push")
                            _ = git(case.checkout, "push", "-q", "origin", f"{new}:{ref}")
                        return push(repository, timeout, *args, stable_locale=stable_locale)

                    with mock.patch.object(origin_deletion, "_git", side_effect=after_lease):
                        code, output = case.retire()
                    if failure == "unrelated push error":
                        self.assertEqual(code, 0, output)
                        self.assertEqual(output.splitlines(), [
                            f"Checkout cleanup is incomplete: Kept origin ref {ref}: stderr: permission denied to push. " +
                            f"Cleanup journal retained. Run agents retire {row.id} again.",
                        ])
                    else:
                        self.assertEqual(code, 1, output)
                        facts = ("The checkout was already absent. The local ref was already absent" if local_absent
                                 else "This attempt removed the checkout. This attempt removed the local ref")
                        self.assertEqual(output.splitlines(), [
                            f"The origin branch changed after the merge check. {facts}. " +
                            f"Git rejected the origin lease. Run agents retire {row.id} again.",
                        ])
                    self.assertFalse(case.worktree.exists())
                    self.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                    self.assertEqual(git(case.root / "origin.git", "rev-parse", ref),
                                     old if failure == "unrelated push error" else new)
                    self.assertTrue(shutdown.retirement_journal(row).exists())
                finally:
                    case.doCleanups()

    def test_retirement_reports_a_local_ref_missing_before_the_merge_check(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        sample = shutdown.retirement_branch_tips

        def no_local(unit: shutdown.RetiringUnit, branch: str, *, settings: conf.ConfigRead) -> merged_branch.BranchTips:
            checked = sample(unit, branch, settings=settings)
            return replace(checked, local=merged_branch.AbsentTip()) if branch == unit.branch else checked

        with mock.patch.object(shutdown, "retirement_branch_tips", side_effect=no_local):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The local branch was missing before the merge check. The checkout is present. " +
            f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(self.worktree.is_dir())

    def test_retirement_keeps_dirty_work_hidden_from_the_default_status(self) -> None:
        dirty = self.worktree / "untracked.txt"
        write_text_atomic(dirty, "keep this work\n")
        _ = git(self.checkout, "config", "status.showUntrackedFiles", "no")
        self.assertEqual(git(self.worktree, "status", "--short"), "")
        tip = git(self.checkout, "rev-parse", "alpha-branch")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            f"Retirement kept {self.worktree} and its branch refs: uncommitted work in {self.worktree}: untracked.txt.",
        ])
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertEqual(dirty.read_text(), "keep this work\n")
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), tip)
        self.assertEqual(git(self.root / "origin.git", "rev-parse", "alpha-branch"), tip)

    def test_legacy_retirement_keeps_a_replacement_checkout_at_the_old_path(self) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = git(self.checkout, "worktree", "add", "-qb", "replacement", str(self.worktree), "main")
        _ = git(self.worktree, "push", "-q", "origin", "replacement")
        commit = git(self.worktree, "rev-parse", "HEAD")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"checkout {self.worktree} still exists", output)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), commit)
        self.assertIn(commit, git(self.checkout, "ls-remote", "--heads", "origin", "replacement"))
        self.assertEqual(self.stops(), [])

    def test_remote_legacy_retirement_checks_the_saved_repository_and_cleans_up_the_pane(self) -> None:
        self.park_without_worktree()
        origin = self.root / "origin.git"
        tip = git(self.checkout, "rev-parse", "alpha-branch")
        row = self.move_to_other_machine()
        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", self.worktree,
            staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        self.pane_world.add(row, "w1:p1", live=False)
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        journal.parent.mkdir(parents=True)
        write_text_atomic(journal, json.dumps(self.legacy_retirement_facts(row, pane=True)))
        with (mock.patch.object(build_folders, "repo_word", side_effect=OSError("repository word unreadable")) as word,
              mock.patch.object(shutdown, "retirement_check") as check,
              mock.patch.object(shutdown, "retirement_remove") as remove):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(journal.exists())
        self.assertNotIn("w1:p1", self.pane_world.locations)
        self.assertEqual(git(self.checkout, "rev-parse", "alpha-branch"), tip)
        self.assertEqual(git(origin, "rev-parse", "alpha-branch"), tip)
        word.assert_not_called()
        check.assert_not_called()
        remove.assert_not_called()

    def test_retirement_retries_a_failed_pane_session_read_or_parked_config_removal(self) -> None:
        for failure in ("pane session read", "parked configuration removal"):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    case.check_remote_cleanup_retry(failure)
                finally:
                    case.doCleanups()

    def check_remote_cleanup_retry(self, failure: str) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        self.pane_world.add(row, "w1:p1", live=False)
        def fail_session_read() -> herdr.Herdr:
            self.assertIsNone(staff.authority_snapshot().by_id(row.id))
            raise PermissionError("fixture pane session read failed")

        if failure == "pane session read":
            patch = mock.patch.object(worker_panes, "_client", side_effect=fail_session_read)
            reason = "Cleanup is incomplete: fixture pane session read failed."
        elif failure == "parked configuration removal":
            patch = mock.patch.object(unit_config, "discard_parked",
                                      side_effect=PermissionError("fixture parked configuration removal failed"))
            reason = "Cleanup is incomplete: fixture parked configuration removal failed."
        else:
            patch = mock.patch.object(self.pane_world, "close_retained_pane", return_value=False)
            reason = "Pane cleanup is unconfirmed: alpha:w1:p1."
        with patch:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(self.worktree.exists(), failure == "pane session read")
        self.assertEqual(output.splitlines(), [
            f"{reason} Cleanup journal retained. Run agents retire {row.id} again.",
        ])
        self.assertTrue(journal.exists())
        self.assertNotIn('"cleanup_complete": true', journal.read_text())
        self.assertTrue(shutdown.retirement_journal(row).exists())
        self.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)

    def test_retirement_reports_worker_pane_read_reasons_once(self) -> None:
        row = staff.snapshot().find(kind="worker", parent=self.unit_staff_id)[0]
        for fails_in_stop in (False, True):
            with self.subTest(fails_in_stop=fails_in_stop):
                def observe(_parent: staff.StaffId, _record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
                    if fails_in_stop:
                        raise PermissionError("fixture pane evidence unavailable")
                    return [worker_panes._uncertain(row, "fixture pane evidence unavailable")]  # pyright: ignore[reportPrivateUsage]

                read = observe if not fails_in_stop else mock.Mock(side_effect=[[], PermissionError("fixture pane evidence unavailable")])
                with mock.patch.object(worker_panes, "observe", side_effect=read):
                    code, output = self.retire()
                self.assertEqual(code, 0, output)
                owner = self.unit_staff_id if fails_in_stop else row.name
                self.assertEqual(output.splitlines(), [
                    f"Session cleanup is incomplete: {owner}: fixture pane evidence unavailable. " +
                    f"Cleanup journal retained. Run agents retire {self.unit_staff_id} again.",
                ])
                self.assertTrue(self.worktree.is_dir())

    def test_retirement_reports_a_saved_staff_parse_failure_without_deleting_the_checkout(self) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        original = journal.read_text()
        saved = cast(dict[str, object], json.loads(original))
        saved["parent"] = 1
        write_text_atomic(journal, json.dumps(saved))
        with mock.patch.object(shutdown, "retirement_remove") as remove:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(len(output.splitlines()), 1, output)
        self.assertIn("Cleanup is incomplete:", output)
        self.assertIn("Cleanup journal retained.", output)
        self.assertNotIn('"cleanup_complete": true', journal.read_text())
        self.assertTrue(self.worktree.is_dir())
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(shutdown.retirement_journal(row).exists())
        remove.assert_not_called()
        write_text_atomic(journal, original)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(self.worktree.exists())
        self.assertFalse(journal.exists())

    def test_retirement_reports_remote_completion_errors_and_preserves_race_refusals(self) -> None:
        row = self.move_to_other_machine()
        reference = staff.authority_snapshot().qualified_name(row)
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)

        def fail_completion(args: list[str], stdin: str = "",
                            limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            del limit
            request = cast(dict[str, object], json.loads(stdin))
            self.assertEqual(args, ["_unit-local"])
            self.assertEqual(request["action"], "retire-complete")
            return 1, json.dumps({
                "code": 1, "identity": row.id, "session": row.current_session,
                "machine": "mac", "worktree": str(self.worktree), "output": "fixture remote completion failed",
            })

        with mock.patch.object(shutdown, "run_remote", side_effect=fail_completion):
            code, output = self.retire(reference=reference)
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            "Remote cleanup is incomplete: fixture remote completion failed. Cleanup journal retained. "
            + f"Run agents retire {row.id} again.",
        ])
        self.assertTrue(journal.exists())
        self.assertTrue(shutdown.retirement_journal(row).exists())
        _ = git(self.worktree, "switch", "-qc", "replacement")
        code, output = self.retire(reference=reference)
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The local branch changed after the merge check. The checkout is present. "
            + f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])
        self.assertEqual(git(self.worktree, "branch", "--show-current"), "replacement")
        self.assertTrue(journal.exists())
        self.assertTrue(shutdown.retirement_journal(row).exists())

    def test_staff_id_retirement_retry_exits_one_when_ssh_fails(self) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)

        def fail_completion(args: list[str], stdin: str = "",
                            limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            del limit
            self.assertEqual(args, ["_retired-retry-journal", row.id])
            self.assertEqual(stdin, "")
            return 255, "fixture remote completion failed"

        with mock.patch.object(shutdown, "run_remote", side_effect=fail_completion):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "Remote cleanup is incomplete: fixture remote completion failed. Cleanup journal retained. "
            + f"Run agents retire {row.id} again.",
        ])
        self.assertTrue(journal.exists())
        self.assertTrue(shutdown.retirement_journal(row).exists())

    def test_retirement_reports_a_remote_checkout_race(self) -> None:
        row = self.move_to_other_machine()
        journal = self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        _ = git(self.worktree, "switch", "-qc", "replacement")

        def retry_reply(args: list[str], stdin: str = "",
                        limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            self.assertEqual(args, ["_retired-retry-journal", row.id])
            try:
                return self.remote_call(args, stdin, limit)
            except shutdown.RetirementRace:
                # The SSH reply omits an uncaught exception on stderr.
                return 1, ""

        with mock.patch.object(shutdown, "run_remote", side_effect=retry_reply):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(output.splitlines(), [
            "The local branch changed after the merge check. The checkout is present. "
            + f"This attempt removed no branch refs. Run agents retire {row.id} again.",
        ])
        self.assertEqual(git(self.worktree, "branch", "--show-current"), "replacement")
        self.assertTrue(journal.exists())
        self.assertTrue(shutdown.retirement_journal(row).exists())

    def test_retirement_retries_forwarding_journal_removal_after_remote_cleanup(self) -> None:
        row = self.move_to_other_machine()
        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
        unlink = Path.unlink

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path == journal:
                raise PermissionError("fixture journal unlink failed")
            unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", fail_unlink):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(
            "Journal cleanup is incomplete: fixture journal unlink failed. Cleanup journal retained. "
            + f"Run agents retire {row.id} again.", output.splitlines(),
        )
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
        self.assertFalse(worktree_journal.exists())
        self.assertFalse(self.worktree.exists())
        self.assertTrue(journal.exists())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(journal.exists())

    def test_retirement_reports_missing_cleanup_facts_at_both_journal_reads(self) -> None:
        for when in ("before the first read", "before the second read"):
            with self.subTest(when=when):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = case.move_to_other_machine()
                    journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
                        code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    locks = shutdown.retirement_member_locks

                    @contextmanager
                    def erase_after_lock(owner: staff.StaffRow, record: staff.StaffSnapshot) -> Generator[None]:
                        with locks(owner, record):
                            journal.unlink()
                            yield

                    if when == "before the first read":
                        journal.unlink()
                    with mock.patch.object(shutdown, "retirement_member_locks", erase_after_lock):
                        code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertEqual(output.splitlines(), [
                        f"Cleanup is incomplete: the staff claim for {row.id} remains, but the cleanup facts are missing.",
                    ])
                    case.assertTrue(case.worktree.exists())
                    case.assertFalse(journal.exists())
                    case.assertTrue(shutdown.retirement_journal(row).exists())
                    case.assertIn(row.id, staff.authority_snapshot().retirement_cleanup)
                finally:
                    case.doCleanups()

    def test_retirement_retry_keeps_the_new_terminal_after_the_old_shell_exits(self) -> None:
        with self.subTest("remote pane close"):
            case = RetireUnitTests()
            case.setUp()
            try:
                case.check_remote_cleanup_retry("pane close")
            finally:
                case.doCleanups()

        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        identity = "w1:p1"
        self.pane_world.add(row, identity, live=False)
        pid = pane_record.pane_shell_pid(HerdrPlace("alpha", identity))
        with (mock.patch.object(process_start, "process_start", return_value=process_start.Started("old")),
              mock.patch.object(self.pane_world, "close_retained_pane", return_value=False)):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Pane cleanup is unconfirmed:", output)
        self.assertFalse(self.worktree.exists())
        self.pane_world.locations[identity]["terminal_id"] = "replacement-terminal"
        read_start = process_start.process_start
        observed = process_start.Started("old")

        def read(pid_to_read: int) -> process_start.ProcessStart:
            return observed if pid_to_read == pid else read_start(pid_to_read)

        with (mock.patch.object(process_start, "process_start", side_effect=read),
              mock.patch.object(self.pane_world, "close_retained_pane", wraps=self.pane_world.close_retained_pane) as close):
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("Pane cleanup is unconfirmed:", output)
            self.assertIsNone(staff.by_id(row.id))
            observed = process_start.Started("reused-pid")
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertNotIn(identity, [call.args[0] for call in close.call_args_list])
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(self.pane_world.locations[identity]["terminal_id"], "replacement-terminal")

    def test_retirement_retry_refuses_a_different_checked_out_branch(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None

        def fail_remove(argv: list[str], cwd: Path | None = None, *,
                        settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                        ) -> subprocess.CompletedProcess[str]:
            if argv[3:5] == ["worktree", "remove"]:
                return subprocess.CompletedProcess(argv, 1, "", "fixture removal failed")
            return self.fake_run(argv, cwd=cwd, settings=settings)

        with mock.patch.object(shutdown, "retirement_run", side_effect=fail_remove):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("fixture removal failed", output)
        self.assertTrue(shutdown.retirement_journal(row).exists())
        _ = git(self.worktree, "switch", "-qc", "replacement")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("The local branch changed after the merge check", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(git(self.worktree, "branch", "--show-current"), "replacement")
        self.assertEqual(git(self.checkout, "branch", "--list", "alpha-branch").strip(), "alpha-branch")

    def test_retirement_ignores_an_unrelated_malformed_producer_receipt(self) -> None:
        receipt = pane_record.record_directory() / ".producer-retire-unrelated"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(receipt, "{broken")
        code, output = self.retire(reference="alpha/alpha")
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertEqual(receipt.read_text(encoding="utf-8"), "{broken")

    def test_retirement_can_retry_a_journal_unlink_after_staff_removal(self) -> None:
        for reference in ("", "alpha/alpha"):
            with self.subTest(reference=reference):
                case = RetireUnitTests()
                case.setUp()
                try:
                    row = staff.by_id(case.unit_staff_id)
                    assert row is not None
                    journal = shutdown.retirement_journal(row)
                    unlink = Path.unlink

                    def fail_unlink(path: Path, missing_ok: bool = False) -> None:
                        if path == journal:
                            raise PermissionError("fixture journal unlink failed")
                        unlink(path, missing_ok=missing_ok)

                    with mock.patch.object(Path, "unlink", fail_unlink):
                        code, output = case.retire(reference=reference)
                    self.assertEqual(code, 0, output)
                    self.assertNotIn("alpha retired", output)
                    self.assertTrue(journal.exists())
                    code, output = case.retire(reference=reference)
                    self.assertEqual(code, 0, output)
                    self.assertIsNone(staff.by_id(row.id))
                    self.assertFalse(journal.exists())
                finally:
                    case.doCleanups()

    def test_retirement_checks_detached_head_and_removes_the_merged_checkout(self) -> None:
        _ = git(self.worktree, "switch", "--detach")
        write_text_atomic(self.worktree / "work.txt", "detached work\n")
        _ = git(self.worktree, "commit", "-qam", "Keep detached work")
        commit = git(self.worktree, "rev-parse", "HEAD")
        code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"unmerged commits on HEAD: {commit}", output)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), commit)
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge the detached work", commit)
        write_text_atomic(self.worktree / "work.txt", "late detached work\n")
        _ = git(self.worktree, "commit", "-qam", "Keep late detached work")
        late = git(self.worktree, "rev-parse", "HEAD")
        _ = git(self.worktree, "reset", "--hard", commit)
        read_dirty = shutdown.retirement_dirty_paths
        removal_started = False

        def finish_copy_cleanup(_identity: str) -> None:
            nonlocal removal_started
            removal_started = True

        def switch_after_status(path: Path, *, settings: conf.ConfigRead) -> tuple[list[str], bool]:
            result = read_dirty(path, settings=settings)
            if removal_started:
                _ = git(path, "reset", "--hard", late)
            return result

        with (mock.patch.object(copies, "remove_trees", side_effect=finish_copy_cleanup),
              mock.patch.object(shutdown, "retirement_dirty_paths", side_effect=switch_after_status)):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("The local branch changed after the merge check", output)
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), late)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        _ = git(self.checkout, "merge", "-q", "--no-ff", "-m", "Merge the late detached work", late)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertFalse(self.worktree.exists())

    def test_a_finished_berth_reservation_is_released_on_replay(self) -> None:
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        for stdout, stderr in (("already has a final disposition", ""),
                               ("", "already has a final disposition")):
            with self.subTest(stdout=stdout, stderr=stderr):
                output = io.StringIO()
                with (mock.patch.object(shutdown, "retirement_reservations", return_value=("reservation-1",)),
                      mock.patch.object(shutdown, "retirement_run", return_value=subprocess.CompletedProcess(
                          ["cargo-berth"], 5, stdout, stderr)), redirect_stdout(output)):
                    shutdown.retirement_release_reservations(unit, settings=conf.read("production"))
                self.assertEqual(output.getvalue(), "")
        output = io.StringIO()
        with (mock.patch.object(shutdown, "retirement_reservations", return_value=("reservation-1",)),
              mock.patch.object(shutdown, "retirement_run", return_value=subprocess.CompletedProcess(
                  ["cargo-berth"], 5, "", "reservation could not be released")), redirect_stdout(output)):
            shutdown.retirement_release_reservations(unit, settings=conf.read("production"))
        self.assertIn("reservation could not be released", output.getvalue())


    def orphan_child(self, session_id: str) -> ManagedProcess[bytes]:
        code = "import os, sys\nos.write(1, b'R')\nsys.stdin.read()"
        child = self.enterContext(launch_process([sys.executable, "-c", code],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=self.worktree,
                                 env={**os.environ, "CLAUDE_CODE_SESSION_ID": session_id}))
        def cleanup() -> None:
            if child.stdin is not None:
                child.stdin.close()
            _ = child.wait(timeout=TEST_HANG_GUARD_SECS)
        self.addCleanup(cleanup)
        assert child.stdout is not None
        with child.stdout as ready:
            self.assertEqual(ready.read(1), b"R", "the orphan fixture did not start")
        return child

    def test_dead_sessions_orphan_group_is_signalled_after_identity_checks(self) -> None:
        child = self.orphan_child(DIRECTOR)
        self.claude = []
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        settings = conf.read("production")
        for platform, ps_status in (("linux", 0), ("darwin", 0), ("darwin", 1)):
            with self.subTest(platform=platform, ps_status=ps_status), ExitStack() as reads:
                if platform == "darwin":
                    _ = reads.enter_context(mock.patch.object(sys, "platform", platform))
                    _ = reads.enter_context(mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/environ")))
                    _ = reads.enter_context(mock.patch.object(Path, "read_text", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/stat")))
                    _ = reads.enter_context(mock.patch.object(pane_record, "process_parent", return_value=123))
                    _ = reads.enter_context(mock.patch.object(herdr, "darwin_process_environment", return_value={"CLAUDE_CODE_SESSION_ID": DIRECTOR}))
                    _ = reads.enter_context(mock.patch.object(shutdown, "retirement_proc_start", return_value="TEST-start"))
                    _ = reads.enter_context(mock.patch.object(shutdown, "retirement_run", return_value=subprocess.CompletedProcess(
                        ["ps"], ps_status, f"{child.pid}\n", "TEST-incomplete process list" if ps_status else "")))
                    _ = reads.enter_context(mock.patch.object(unit_move, "processes_inside", return_value=[child.pid]))
                    _ = reads.enter_context(mock.patch.object(process_start, "process_start", return_value=process_start.Started("TEST-start")))
                with (mock.patch.object(process_group, "send_process_group") as send,
                      mock.patch.object(shutdown, "retirement_alive", return_value=False)):
                    left = shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=settings)
                if ps_status:
                    send.assert_not_called()
                    self.assertEqual(len(left), 1, left)
                    self.assertIn(f"unowned process {child.pid}", left[0])
                    self.assertIn("ps -axo pid=: TEST-incomplete process list", left[0])
                else:
                    self.assertEqual(left, [])
                    send.assert_called_once_with(child.pid, signal.SIGTERM)
                self.assertIsNone(child.poll(), "the test patches the signal; the child still runs")

    def test_unowned_or_live_sessions_process_is_named_and_never_signalled(self) -> None:
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        settings = conf.read("production")
        for platform in ("linux", "darwin"):
            for session_id, live_owner in ((SEAT, False), (DIRECTOR, True)):
                with self.subTest(platform=platform, session_id=session_id, live_owner=live_owner), ExitStack() as reads:
                    child = self.orphan_child(session_id)
                    self.claude = [session(DIRECTOR, "alpha", 4101)] if live_owner else []
                    if platform == "darwin":
                        _ = reads.enter_context(mock.patch.object(sys, "platform", platform))
                        _ = reads.enter_context(mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/environ")))
                        _ = reads.enter_context(mock.patch.object(Path, "read_text", side_effect=FileNotFoundError(2, "No such file or directory", "/proc/TEST/stat")))
                        _ = reads.enter_context(mock.patch.object(pane_record, "process_parent", return_value=123))
                        _ = reads.enter_context(mock.patch.object(herdr, "darwin_process_environment", return_value={"CLAUDE_CODE_SESSION_ID": session_id}))
                        _ = reads.enter_context(mock.patch.object(shutdown, "retirement_proc_start", return_value="TEST-start"))
                        _ = reads.enter_context(mock.patch.object(shutdown, "retirement_run", return_value=subprocess.CompletedProcess(
                            ["ps"], 0, "TEST-shell\n", "")))
                    with mock.patch.object(process_group, "send_process_group") as send:
                        left = shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=settings)
                    send.assert_not_called()
                    self.assertEqual(len(left), 1, left)
                    for detail in (f"unowned process {child.pid}, parent ", "command ", "start ", str(self.worktree)):
                        self.assertIn(detail, left[0])
                    if platform == "darwin":
                        self.assertNotIn("Errno 2", left[0])
                        self.assertIn("parent 123, command TEST-shell, start TEST-start", left[0])
                        self.assertEqual(shutdown.retirement_process_session(child.pid), session_id)
                        self.assertEqual(shutdown.retirement_command_name(child.pid), "TEST-shell")

        rows = [("mac", True, "w1:p1", True, False), ("mac", False, "w1:p1", True, False),
                ("mac", True, "w1:p3", True, False), (remote.local_machine(), False, "w1:p1", True, False)]
        rows.extend((machine, at_shell, "w1:p1", inside_worktree, removal_fails)
                    for machine in (remote.local_machine(), "mac")
                    for at_shell, inside_worktree, removal_fails in ((True, False, False),
                                                                    (False, False, False), (True, True, True)))
        for machine, at_shell, pane, inside_worktree, removal_fails in rows:
            with self.subTest(machine=machine, at_shell=at_shell, pane=pane,
                              inside_worktree=inside_worktree, removal_fails=removal_fails):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if machine == remote.local_machine():
                        row = staff.by_id(case.unit_staff_id)
                        assert row is not None
                    else:
                        row = case.move_to_other_machine()
                    case.pane_world.add(row, "w1:p1", live=False)
                    if pane != "w1:p1":
                        case.pane_world.add(row, pane, live=False, label="TEST-visitor")
                    shell = pane_record.pane_shell_pid(HerdrPlace("agents", pane))
                    succeeds = not removal_fails and (not inside_worktree or at_shell and pane == "w1:p1")
                    closes = succeeds and at_shell and pane == "w1:p1"
                    if not at_shell:
                        case.pane_world.activate("TEST-visitor", "w1:p1", "claude")
                    def inside(worktree: Path) -> list[int]:
                        case.assertEqual(worktree, case.worktree)
                        return [shell] if inside_worktree and pane in case.pane_world.locations else []
                    close = case.pane_world.close_retained_pane
                    def close_last(identity: str, *, terminal: str = "") -> bool:
                        case.assertEqual(remote.local_machine(), machine)
                        case.assertFalse(case.worktree.exists())
                        case.assertIsNone(staff.authority_snapshot().by_id(case.unit_staff_id))
                        return close(identity, terminal=terminal)
                    remove = shutdown.retirement_remove
                    def remove_worktree(unit: shutdown.RetiringUnit, checked: shutdown.RetirementCheck, *,
                                         settings: conf.ConfigRead) -> list[str]:
                        return ["TEST-removal failed"] if removal_fails else remove(unit, checked, settings=settings)
                    with (mock.patch.object(unit_move, "processes_inside", side_effect=inside),
                          mock.patch.object(shutdown, "retirement_process_session", return_value=""),
                          mock.patch.object(shutdown, "retirement_proc_start", return_value="TEST-start"),
                          mock.patch.object(shutdown, "retirement_remove", side_effect=remove_worktree),
                          mock.patch.object(case.pane_world, "close_retained_pane", side_effect=close_last),
                          mock.patch.object(process_group, "send_process_group") as send):
                        code, output = case.retire()
                    send.assert_not_called()
                    case.assertEqual(case.pane_world.signals, [])
                    case.assertEqual(code, 0 if succeeds or removal_fails else 1, output)
                    case.assertEqual(case.pane_world.closed, [("w1:p1", "terminal-w1:p1")] if closes else [])
                    if succeeds:
                        if closes:
                            case.assertNotIn("anomaly:", output)
                        else:
                            case.assertEqual(output.count("Cleanup journal retained."), 1, output)
                            case.assertIn("Foreground work remains: pane alpha:w1:p1 stays open.", output)
                            case.assertIn("w1:p1", case.pane_world.locations)
                        case.assertFalse(case.worktree.exists())
                        case.assertIsNone(staff.by_id(row.id))
                    else:
                        if removal_fails:
                            case.assertIn("TEST-removal failed", output)
                        else:
                            case.assertIn(f"unowned process {shell}", output)
                            case.assertEqual(staff.by_id(row.id), row)
                            case.assertFalse(shutdown.retirement_journal(row).exists())
                            case.assertFalse((case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())
                        case.assertTrue(case.worktree.is_dir())
                        if removal_fails:
                            case.assertIsNone(staff.by_id(row.id))
                finally:
                    case.doCleanups()

        replacements = (
            ("local active cleanup", remote.local_machine()),
            ("remote active cleanup", "mac"),
            ("remote active cleanup without saved shell identity", "mac"),
            ("local old record without saved shell identity", remote.local_machine()),
            ("remote old record without saved shell identity", "mac"),
        )
        for scenario, machine in replacements:
            with self.subTest(scenario=scenario):
                case = RetireUnitTests()
                case.setUp()
                try:
                    old_record = "old record" in scenario
                    journal_retry = scenario == "remote active cleanup without saved shell identity"
                    if machine == remote.local_machine():
                        row = staff.by_id(case.unit_staff_id)
                        assert row is not None
                        journal = shutdown.retirement_journal(row)
                    else:
                        row = case.move_to_other_machine()
                        journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    case.pane_world.add(row, "w1:p1", live=False)
                    assert isinstance(row.parent, staff.ReportsTo)
                    other = fixture_member("unit", name="TEST-other", parent=row.parent.id,
                                           runtime_id=fixture_runtime_id("TEST-other"))
                    observed = pane_record.launch("w1:p1", other.current_session, str(case.root),
                                                 {"CLAUDE_CONFIG_DIR": str(case.config)}, ["claude", "-n", other.name])
                    replacement = pane_launch.retained_launch(observed, staff.snapshot())
                    remove = shutdown.retirement_remove

                    def replace_pane() -> None:
                        case.pane_world.locations["w1:p1"]["terminal_id"] = "TEST-new-terminal"
                        case.pane_world.locations["w1:p1"]["label"] = other.name
                        pane_record.write("alpha", observed)

                    def replace_after_cleanup(unit: shutdown.RetiringUnit, checked: shutdown.RetirementCheck, *,
                                         settings: conf.ConfigRead) -> list[str]:
                        result = remove(unit, checked, settings=settings)
                        case.assertEqual(result, [])
                        replace_pane()
                        return result

                    origin = case.root / "origin.git"
                    local_refs, origin_refs = git(case.checkout, "for-each-ref"), git(origin, "for-each-ref")
                    if old_record:
                        _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                        row = staff.set_worktree(row.id, staff.RemovedWorktree(machine, case.worktree,
                            staff.ParkedBranch("alpha-branch")), expected=row.worktree)
                        _ = case.stop_session(DIRECTOR)
                        _ = case.stop_session(SEAT)
                        journal.parent.mkdir(parents=True)
                        write_text_atomic(journal, json.dumps(case.legacy_retirement_facts(row, pane=True)))
                        replace_pane()
                    saved_pane = case.pane_world.locations["w1:p1"].copy()
                    with (mock.patch.object(shutdown, "retirement_remove", side_effect=replace_after_cleanup),
                          mock.patch.object(roster, "peer_snapshot", return_value=roster.Roster([], [])),
                          mock.patch.object(process_group, "send_process_group") as send):
                        if journal_retry:
                            first_code, first_output = case.retire()
                            case.assertEqual(first_code, 0, first_output)
                            case.assertIsNone(staff.by_id(row.id))
                            case.assertTrue(journal.exists())
                            legacy = cast(dict[str, object], json.loads(journal.read_text(encoding="utf-8")))
                            _ = legacy.pop("shell_pid", None)
                            _ = legacy.pop("shell_start", None)
                            write_text_atomic(journal, json.dumps(legacy) + "\n")
                        code, output = case.retire()
                    send.assert_not_called()
                    case.assertEqual(code, 0, output)
                    case.assertEqual(case.pane_world.closed, [])
                    case.assertEqual(pane_record.read("alpha").get("w1:p1"), replacement)
                    case.assertEqual(case.pane_world.locations["w1:p1"]["terminal_id"], "TEST-new-terminal")
                    case.assertIn("terminal identity changed", output)
                    if old_record:
                        case.assertEqual(case.pane_world.locations["w1:p1"], saved_pane)
                        case.assertIn("retired record removed", output)
                        case.assertFalse(journal.exists())
                        case.assertEqual(git(case.checkout, "for-each-ref"), local_refs)
                        case.assertEqual(git(origin, "for-each-ref"), origin_refs)
                    else:
                        case.assertEqual(output.count("Cleanup journal retained."), 1, output)
                        case.assertIn("Pane cleanup is unconfirmed: alpha:w1:p1:", output)
                    if journal_retry:
                        case.assertIn("The journal has no shell identity.", output)
                        case.assertIn(f"Run agents retire {row.id} again.", output)
                    case.assertFalse(case.worktree.exists())
                    case.assertIsNone(staff.by_id(row.id))
                finally:
                    case.doCleanups()

    def test_orphan_start_time_change_before_signal_refuses_without_sending(self) -> None:
        child = self.orphan_child(DIRECTOR)
        self.claude = []
        unit = shutdown.retirement_find_unit("alpha", "alpha")
        birth = shutdown.retirement_proc_start(child.pid)
        with (mock.patch.object(shutdown, "retirement_proc_start", side_effect=[birth, birth, birth, "reused"]),
              mock.patch.object(process_group, "send_process_group") as send):
            left = shutdown.retirement_stop_orphan(unit, child.pid, DIRECTOR, settings=conf.read("production"))
        send.assert_not_called()
        self.assertTrue(any("identity changed before signal" in line for line in left), left)


    def test_refuses_uncommitted_work_and_an_unmerged_checkpoint_and_changes_nothing(self) -> None:
        for machine in (remote.local_machine(), "mac"):
            with self.subTest(machine=machine):
                case = self if machine == remote.local_machine() else RetireUnitTests()
                if case is not self:
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    _ = case.move_to_other_machine()
                _ = (case.worktree / "late.txt").write_text("late\n", encoding="utf-8")
                _ = git(case.worktree, "add", "late.txt")
                _ = git(case.worktree, "commit", "-q", "-m", "checkpoint(alpha): the late work")
                _ = (case.worktree / "draft.txt").write_text("draft\n", encoding="utf-8")
                before = case.doc.read_text(encoding="utf-8")

                code, output = case.retire()

                case.assertEqual(code, 1)
                case.assertIn(f"refused: uncommitted work in {case.worktree}: draft.txt", output)
                case.assertEqual(case.calls, [])
                case.assertTrue(case.worktree.is_dir())
                case.assertEqual(case.doc.read_text(encoding="utf-8"), before)

                case.assertIn("unmerged commits on alpha-branch", output)
                case.assertIsInstance(case.unit_worktree(), staff.PresentWorktree)

        for unmerged, tail_match, fetch_tags in ((False, False, False), (True, False, False),
                                                (True, True, False), (False, False, True)):
            with self.subTest(origin_merge_branch=True, unmerged=unmerged, tail_match=tail_match, fetch_tags=fetch_tags):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if not tail_match:
                        _ = git(case.checkout, "push", "-q", "origin", "main")
                    _ = git(case.checkout, "branch", "-m", "main", "local-checkout")
                    _ = git(case.checkout, "update-ref", "-d", "refs/remotes/origin/main")
                    if unmerged:
                        write_text_atomic(case.worktree / "late.txt", "late\n")
                        _ = git(case.worktree, "add", "late.txt")
                        _ = git(case.worktree, "commit", "-q", "-m", "checkpoint(alpha): the late work")
                    commit = git(case.worktree, "rev-parse", "HEAD")
                    if tail_match:
                        _ = git(case.checkout, "push", "-q", "origin", f"{commit}:refs/heads/a/main")
                    if fetch_tags:
                        _ = git(case.checkout, "config", "remote.origin.tagOpt", "--tags")
                        _ = git(case.checkout, "push", "-q", "origin", f"{commit}:refs/tags/TEST-origin-tag")
                        case.assertEqual(git(case.checkout, "for-each-ref", "refs/tags/TEST-origin-tag"), "")
                    unit = shutdown.retirement_find_unit("alpha", "alpha")
                    refusals = shutdown.retirement_refusals(unit, settings=conf.read("production"))
                    case.assertEqual(refusals, [f"unmerged commits on alpha-branch: {commit}"] if unmerged else [])
                    case.assertEqual(git(case.checkout, "branch", "--list", "main"), "")
                    case.assertEqual(git(case.checkout, "for-each-ref", "refs/remotes/origin/main"), "")
                    if fetch_tags:
                        case.assertEqual(git(case.checkout, "for-each-ref", "refs/tags/TEST-origin-tag"), "")
                    case.assertEqual(case.calls, [])
                    case.assertTrue(case.worktree.is_dir())
                finally:
                    case.doCleanups()

        for branch_state, expect_refusal in (
            ("cherry-picked", False),
            ("content through another merge, later file change", False),
            ("content missing", True),
            ("cherry-picked then reverted", True),
            ("conflict", True),
            ("missing merge ref after rev-list", True),
            ("stale local, published revert", True),
            ("custom driver", True),
            ("merge-only content", True),
        ):
            with self.subTest(branch_state=branch_state):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if branch_state == "merge-only content":
                        _ = git(case.worktree, "reset", "--hard", "main")
                        write_text_atomic(case.worktree / "merge-only.txt", "work saved by the merge\n")
                        _ = git(case.worktree, "add", "merge-only.txt")
                        tree = git(case.worktree, "write-tree")
                        commit = git(case.worktree, "commit-tree", tree, "-p", "main^1", "-p", "main^2", "-m", "Keep merge work")
                        _ = git(case.worktree, "reset", "--hard", commit)
                        code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertEqual(output.splitlines(), [
                            f"Retirement kept {case.worktree} and its branch refs: unmerged commits on alpha-branch: {commit}.",
                        ])
                        case.assertEqual(git(case.worktree, "rev-parse", "HEAD"), commit)
                        case.assertEqual(git(case.checkout, "rev-parse", "alpha-branch"), commit)
                        case.assertIsNone(staff.by_id(case.unit_staff_id))
                        continue
                    if branch_state == "custom driver":
                        _ = git(case.checkout, "config", "merge.keepours.driver", "true")
                        write_text_atomic(case.worktree / ".gitattributes", "work.txt merge=keepours\n")
                        _ = git(case.worktree, "add", ".gitattributes")
                        _ = git(case.worktree, "commit", "-qm", "Select the custom driver")
                        _ = git(case.checkout, "merge", "--no-ff", "-qm", "Merge the attributes", "alpha-branch")
                    write_text_atomic(case.worktree / "work.txt", "unit change\n")
                    _ = git(case.worktree, "commit", "-qam", "Change the unit file")
                    commit = git(case.worktree, "rev-parse", "HEAD")
                    if branch_state in ("cherry-picked", "cherry-picked then reverted", "stale local, published revert"):
                        _ = git(case.checkout, "cherry-pick", "-x", commit)
                        if branch_state == "cherry-picked then reverted":
                            _ = git(case.checkout, "revert", "--no-edit", "HEAD")
                        if branch_state == "stale local, published revert":
                            _ = git(case.checkout, "switch", "--detach")
                            _ = git(case.checkout, "revert", "--no-edit", "HEAD")
                            _ = git(case.checkout, "push", "-q", "origin", "HEAD:refs/heads/main")
                            _ = git(case.checkout, "switch", "main")
                    elif branch_state == "content through another merge, later file change":
                        _ = git(case.checkout, "switch", "-c", "integration")
                        _ = git(case.checkout, "merge", "--no-ff", "-m", "Merge the unit change", "alpha-branch")
                        _ = git(case.checkout, "switch", "main")
                        _ = git(case.checkout, "merge", "--no-ff", "-m", "Merge integration", "integration")
                        _ = git(case.worktree, "commit", "--amend", "-qm", "Describe the unit change")
                        write_text_atomic(case.checkout / "Cargo.toml", "[workspace]\nresolver = \"2\"\n")
                        _ = git(case.checkout, "commit", "-qam", "Set the workspace resolver")
                    elif branch_state in ("conflict", "custom driver"):
                        write_text_atomic(case.checkout / "work.txt", "main change\n")
                        _ = git(case.checkout, "commit", "-qam", "Change the same file on main")
                    unit = shutdown.retirement_find_unit("alpha", "alpha")
                    settings = conf.read("production")
                    if branch_state == "missing merge ref after rev-list":
                        _ = git(case.root / "origin.git", "update-ref", "-d", "refs/heads/main")
                        _ = git(case.checkout, "switch", "--detach")
                        real_git = shutil.which("git")
                        assert real_git is not None
                        shim = case.root / "git"
                        write_text_atomic(shim, f"""#!/bin/sh
git={shlex.quote(real_git)}
"$git" "$@" || exit $?
if [ "$3" = rev-list ]; then
    "$git" "$1" "$2" update-ref -d refs/heads/main
fi
""")
                        shim.chmod(0o755)
                        with (mock.patch.dict(os.environ, {"PATH": f"{case.root}{os.pathsep}{os.environ['PATH']}"}),
                              case.assertRaisesRegex(shutdown.RetirementRace, "The production changed before retirement")):
                            _ = shutdown.retirement_refusals(unit, settings=settings)
                        continue
                    if branch_state != "stale local, published revert":
                        _ = git(case.checkout, "push", "-q", "origin", "main")
                    refusals = shutdown.retirement_refusals(unit, settings=settings)
                    case.assertEqual(refusals, [f"unmerged commits on alpha-branch: {commit}"] if expect_refusal else [])
                finally:
                    case.doCleanups()

        with self.subTest(branch_with_line_separator=True):
            case = RetireUnitTests()
            case.setUp()
            try:
                branch = "work\u2028in-progress"
                _ = git(case.worktree, "branch", "-m", branch)
                write_text_atomic(case.worktree / "work.txt", "unmerged work\n")
                _ = git(case.worktree, "commit", "-qam", "Unmerged checkpoint")
                tip = git(case.worktree, "rev-parse", "HEAD")
                status, output = case.retire()
                self.assertEqual(status, 1, output)
                self.assertIn(f"unmerged commits on {branch}: {tip}", output)
                self.assertEqual(git(case.checkout, "rev-parse", f"refs/heads/{branch}"), tip)
                self.assertTrue(case.worktree.is_dir())
            finally:
                case.doCleanups()

        for moving_branch in ("alpha-branch", "main"):
            with self.subTest(moving_branch=moving_branch):
                case = RetireUnitTests()
                case.setUp()
                try:
                    ref = f"refs/heads/{moving_branch}"
                    unit_ref = "refs/heads/alpha-branch"
                    unit_tip = git(case.checkout, "rev-parse", unit_ref)
                    tip = git(case.checkout, "rev-parse", ref)
                    if moving_branch == "main":
                        moved = git(case.checkout, "rev-parse", "refs/remotes/origin/main")
                        unmerged = unit_tip
                    else:
                        write_text_atomic(case.worktree / "work.txt", "late work\n")
                        _ = git(case.worktree, "commit", "-qam", "Late checkpoint")
                        moved = git(case.worktree, "rev-parse", "HEAD")
                        _ = git(case.worktree, "reset", "--hard", tip)
                        unmerged = moved
                    unit_queries = 0

                    def move_during_read(argv: list[str], cwd: Path | None = None, *,
                                         settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                    ) -> subprocess.CompletedProcess[str]:
                        nonlocal unit_queries
                        if argv[3:4] == ["ls-remote"] and unit_ref in argv[4:]:
                            unit_queries += 1
                            if unit_queries == 2:
                                _ = git(case.checkout, "update-ref", ref, moved, tip)
                        return case.fake_run(argv, cwd=cwd, settings=settings)

                    with mock.patch.object(shutdown, "retirement_run", side_effect=move_during_read):
                        status, output = case.retire()
                    self.assertEqual(status, 0, output)
                    self.assertIn("Checkout cleanup is incomplete:", output)
                    self.assertIn(f"unmerged commits on alpha-branch: {unmerged}", output)
                    self.assertIn("Cleanup journal retained.", output)
                    self.assertEqual(git(case.checkout, "rev-parse", ref), moved)
                    self.assertIn(unit_tip, git(case.checkout, "ls-remote", "origin", unit_ref))
                    self.assertTrue(case.worktree.is_dir())
                    status, output = case.retire()
                    self.assertEqual(status, 0, output)
                    self.assertIn("Checkout cleanup is incomplete:", output)
                    self.assertIn(f"unmerged commits on alpha-branch: {unmerged}", output)
                    self.assertIn("Cleanup journal retained.", output)
                finally:
                    case.doCleanups()

        for disappearing in ("alpha-branch", "main"):
            with self.subTest(disappearing=disappearing):
                case = RetireUnitTests()
                case.setUp()
                try:
                    origin = case.root / "origin.git"
                    branch = f"refs/heads/{disappearing}"
                    tip = git(case.checkout, "rev-parse", "refs/heads/main")
                    _ = git(case.checkout, "push", "-q", "origin",
                            "main", f"{tip}:{branch}" if disappearing != "main" else "alpha-branch",
                            f"{tip}:refs/heads/retained")
                    removed = False

                    def remove_after_advertisement(argv: list[str], cwd: Path | None = None, *,
                                                   settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                    ) -> subprocess.CompletedProcess[str]:
                        nonlocal removed
                        result = case.fake_run(argv, cwd=cwd, settings=settings)
                        if argv[3:4] == ["ls-remote"] and branch in argv[4:] and not removed:
                            _ = git(origin, "update-ref", "-d", branch, tip)
                            removed = True
                        return result

                    with mock.patch.object(shutdown, "retirement_run", side_effect=remove_after_advertisement):
                        status, output = case.retire()
                    self.assertEqual(status, 1, output)
                    self.assertIn(f"couldn't find remote ref {branch}", output)
                    self.assertEqual(git(origin, "rev-parse", "refs/heads/retained"), tip)
                    self.assertTrue(case.worktree.is_dir())
                finally:
                    case.doCleanups()

        with self.subTest(other_worktree_rebases_branch=True):
            case = RetireUnitTests()
            case.setUp()
            try:
                branch = "refs/heads/alpha-branch"
                tip = git(case.checkout, "rev-parse", branch)
                other = case.root / "rebasing-worktree"
                _ = git(case.checkout, "worktree", "add", "--detach", str(other), tip)
                state = Path(git(other, "rev-parse", "--absolute-git-dir")) / "rebase-merge"
                state.mkdir()
                write_text_atomic(state / "head-name", branch + "\n")
                write_text_atomic(state / "orig-head", tip + "\n")
                write_text_atomic(state / "onto", git(case.checkout, "rev-parse", "main") + "\n")
                status, output = case.retire()
                self.assertEqual(status, 1, output)
                self.assertIn(str(other), output)
                self.assertEqual(git(case.checkout, "rev-parse", branch), tip)
                self.assertTrue(state.is_dir())
            finally:
                case.doCleanups()

        with self.subTest(suffix_only_advertisement=True):
            case = RetireUnitTests()
            case.setUp()
            try:
                origin = case.root / "origin.git"
                branch = "refs/heads/alpha-branch"
                suffix = f"refs/heads/archive/{branch}"
                tip = git(origin, "rev-parse", branch)
                _ = git(origin, "update-ref", suffix, tip)
                _ = git(origin, "update-ref", "-d", branch, tip)
                status, output = case.retire()
                self.assertEqual(status, 0, output)
                self.assertIn("alpha retired", output)
                self.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", branch), f"{tip}\t{suffix}")
                self.assertEqual(git(origin, "rev-parse", suffix), tip)
                self.assertFalse(case.worktree.is_dir())
            finally:
                case.doCleanups()

        with self.subTest(fixture_ignores_inherited_git_directory=True):
            directory = git(self.worktree, "rev-parse", "--absolute-git-dir")
            with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / "origin.git")}):
                self.assertEqual(git(self.worktree, "rev-parse", "--absolute-git-dir"), directory)

    def test_the_recorders_project_started_line_is_not_uncommitted_work(self) -> None:
        plan = self.worktree / "work.txt"
        recorded = plan.read_text(encoding="utf-8") + "- **Project started:** 2026-10-18T22:00:00-04:00\n"
        _ = plan.write_text(recorded, encoding="utf-8")

        unit = shutdown.retirement_find_unit("alpha", "alpha")
        self.assertEqual(shutdown.retirement_refusals(unit, settings=conf.read("production")), [])
        # A line a person wrote beside it is still uncommitted work.
        _ = plan.write_text(recorded + "a note\n", encoding="utf-8")
        code, output = self.retire()
        self.assertEqual(code, 1)
        self.assertIn(f"refused: uncommitted work in {self.worktree}: work.txt", output)


    def test_retires_a_unit_with_a_seat_a_worker_and_a_reviewer(self) -> None:
        for machine in (remote.local_machine(), "mac", "NaTeS-MacBook-Pro.LOCAL"):
            with self.subTest(machine=machine):
                case = self if machine == remote.local_machine() else RetireUnitTests()
                if case is not self:
                    case.setUp()
                    self.addCleanup(case.doCleanups)
                    _ = case.move_to_other_machine(machine)
                code, output = case.retire()

                case.assertEqual(code, 0, output)
                case.assertEqual(case.stops(), [
                    ["stop_resume.stop", DIRECTOR],
                    ["stop_resume.stop", SEAT],
                    ["build_hold.py", "release", "--holder", DIRECTOR],
                ])
                case.assertIn("alpha retired", output)
                case.assertIsNone(staff.by_id(case.unit_staff_id))
                case.assertFalse(case.worktree.exists())
                case.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                case.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"), "")
                case.assertEqual(git(case.checkout, "status", "--porcelain", "--untracked-files=no"), "")

    def test_remote_retirement_retries_failed_steps_before_or_after_row_removal(self) -> None:
        delayed = ("delayed copy helper after owner reuse", "delayed copy helper after a new receipt")
        deferred = ("mirror host is unreachable during receipt cleanup",
                    "mirror owner is stored without UUID dashes",
                    "Linux mirror host reads the staff authority over SSH")
        for failure in ("stop", "remove", "branch", "origin", "ssh", "answer", "hold", "copy", "journal", "journal removal",
                        "authority write", "legacy authority write", "authority response",
                        "removed worktree with a saved token", "pane-only cleanup with a saved token",
                        *delayed, *deferred, *self.RETIRED_JOURNAL_CASES):
            with self.subTest(failure=failure):
                case = RetireUnitTests()
                case.setUp()
                try:
                    if failure in delayed:
                        case.check_delayed_copy_cleanup(new_receipt=failure == delayed[1])
                        continue
                    if failure in deferred:
                        case.check_deferred_retired_mirror(dashless=failure == deferred[1], linux_receiver=failure == deferred[2])
                        continue
                    row = case.move_to_other_machine()
                    journal = case.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json"
                    if failure in self.RETIRED_JOURNAL_CASES:
                        case.check_retired_record_journal(row, journal, failure)
                        continue
                    branch = "alpha-branch"
                    pane_only = failure == "pane-only cleanup with a saved token"
                    saved_token = ""
                    if failure == "legacy authority write":
                        _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                        journal.parent.mkdir(parents=True)
                        write_text_atomic(journal, json.dumps({"session": row.current_session, "worktree": str(case.worktree),
                            "checkout": str(case.checkout), "branch": branch, "pane_id": "", "pane_session": ""}))
                    if pane_only or failure == "removed worktree with a saved token":
                        _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", case.worktree,
                            staff.ParkedBranch(branch)), expected=row.worktree)
                        if pane_only:
                            case.worktree.mkdir()
                            _ = case.stop_session(DIRECTOR)
                            _ = case.stop_session(SEAT)
                            case.calls.clear()
                        with mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(journal.parent.parent)}):
                            saved_token = case.save_retirement_before_staff_write(row, pane_only=pane_only)
                    remove_member = staff.remove_unit_for_retirement

                    def fail_authority(unit: staff.StaffRow, parent: staff.StaffRow, workers: Sequence[staff.StaffRow], token: str) -> None:
                        case.assertEqual(remote.local_machine(), "mac")
                        if saved_token:
                            case.assertEqual(token, saved_token)
                        if failure == "authority response":
                            remove_member(unit, parent, workers, token)
                        raise staff.StaffUnreadable(f"fixture {failure} failed")

                    remove = shutdown.retirement_remove
                    def blocked_remove(unit: shutdown.RetiringUnit, checked: shutdown.RetirementCheck, *,
                                         settings: conf.ConfigRead) -> list[str]:
                        case.assertEqual(remote.local_machine(), "mac")
                        if failure == "remove":
                            return ["fixture removal failed"]
                        if failure == "origin":
                            _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                            _ = git(case.checkout, "branch", "-D", "alpha-branch")
                            return ["fixture branch deletion failed"]
                        result = remove(unit, checked, settings=settings)
                        return ["fixture completion failed"] if failure == "branch" else result
                    def stop(identity: str, *, deadline: float = math.inf) -> StopResult:
                        case.assertEqual(remote.local_machine(), "mac")
                        if failure == "stop":
                            return stop_resume.StopFailed(identity, "fixture stop failed")
                        return case.stop_session(identity, deadline=deadline)
                    with (mock.patch.object(shutdown, "retirement_remove", side_effect=blocked_remove),
                          mock.patch.object(stop_resume, "stop", side_effect=stop),
                          mock.patch.object(shutdown, "run_remote", side_effect=case.remote_call) as ssh,
                          mock.patch.object(copies, "remove_trees", wraps=copies.remove_trees) as trees,
                          mock.patch.object(shutdown, "retirement_holds", wraps=shutdown.retirement_holds) as holds):
                        if failure == "copy":
                            trees.side_effect = admission_records.CopyError("TEST copy removal failed")
                        if failure in ("ssh", "answer"):
                            ssh.side_effect = None
                            ssh.return_value = (255, "") if failure == "ssh" else (0, "unreadable answer")
                        if failure == "hold":
                            holds.side_effect = None
                            holds.return_value = (DIRECTOR,)
                        if failure == "journal":
                            _ = git(case.checkout, "worktree", "remove", "--force", str(case.worktree))
                            code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            case.assertIn("Retirement is incomplete:", output)
                            case.assertIn("branch is unknown", output)
                            case.assertEqual(staff.by_id(row.id), row)
                            case.assertEqual(case.stops(), [])
                            case.assertNotEqual(git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"), "")
                            continue
                        if failure == "journal removal":
                            unlink = Path.unlink
                            def refuse_journal(path: Path, missing_ok: bool = False) -> None:
                                if path == journal:
                                    case.assertIsNone(staff.by_id(row.id))
                                    raise PermissionError("fixture journal removal failed")
                                unlink(path, missing_ok=missing_ok)
                            with mock.patch.object(Path, "unlink", refuse_journal):
                                code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            case.assertEqual(output.count("Cleanup journal retained."), 1, output)
                            case.assertIn("Journal cleanup is incomplete: fixture journal removal failed", output)
                            case.assertNotIn("alpha retired", output)
                            case.assertTrue(journal.exists())
                            code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            case.assertFalse(journal.exists())
                            continue
                        if saved_token or failure in ("authority write", "legacy authority write", "authority response"):
                            with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=fail_authority):
                                code, output = case.retire()
                            case.assertEqual(code, 0 if failure == "authority response" else 1, output)
                            case.assertIn(f"fixture {failure} failed", output)
                            case.assertEqual(staff.by_id(row.id), None if failure == "authority response" else row)
                            case.assertEqual(case.stops(), [])
                            trees.assert_not_called()
                            case.assertTrue(journal.exists())
                            case.assertNotEqual(git(case.checkout, "branch", "--list", branch), "")
                            with (mock.patch.object(shutdown, "retirement_pane",
                                                   side_effect=AssertionError("journal lost")),
                                  mock.patch.object(staff, "remove_unit_for_retirement", wraps=remove_member) as retry):
                                code, output = case.retire()
                            case.assertEqual(code, 0, output)
                            if saved_token:
                                retry.assert_called_once()
                                case.assertEqual(retry.call_args.args[3], saved_token)
                            case.assertIsNone(staff.by_id(row.id))
                            case.assertFalse(journal.exists())
                            if pane_only:
                                case.assertTrue(case.worktree.is_dir())
                                case.assertNotEqual(git(case.checkout, "branch", "--list", branch), "")
                                case.assertNotEqual(git(case.root / "origin.git", "branch", "--list", branch), "")
                            else:
                                case.assertFalse(case.worktree.exists())
                                case.assertEqual(git(case.checkout, "branch", "--list", branch), "")
                                case.assertEqual(git(case.root / "origin.git", "branch", "--list", branch), "")
                            continue
                        code, output = case.retire()
                    if failure in ("stop", "copy", "hold", "remove", "branch", "origin"):
                        case.assertEqual(code, 0, output)
                        case.assertIn(f"Cleanup journal retained. Run agents retire {row.id} again.", output)
                    else:
                        case.assertEqual(code, 1, output)
                    if failure == "copy":
                        case.assertIn("Copy cleanup is incomplete: TEST copy removal failed", output)
                    if failure in ("ssh", "answer"):
                        case.assertFalse(shutdown.retirement_journal(row).exists())
                        case.assertFalse(journal.exists())
                    case.assertNotIn("alpha retired", output)
                    case.assertEqual(staff.by_id(row.id), row if failure in ("ssh", "answer") else None)
                    case.assertIsInstance(unit_config.read_parked(row.id, cleanup=False), unit_config.ConfigMissing)
                    case.assertEqual(case.worktree.exists(), failure not in ("origin", "branch"))
                    if failure == "origin":
                        case.assertIn("fixture branch deletion failed", output)
                        _ = git(case.checkout, "switch", "--detach", "main")
                        write_text_atomic(case.checkout / "work.txt", "unmerged remote work\n")
                        _ = git(case.checkout, "commit", "-qam", "Unmerged remote work")
                        commit = git(case.checkout, "rev-parse", "HEAD")
                        _ = git(case.checkout, "switch", "main")
                        _ = git(case.checkout, "push", "-q", "origin", f"{commit}:refs/heads/alpha-branch")
                        code, output = case.retire()
                        case.assertEqual(code, 0, output)
                        case.assertIn("Checkout cleanup is incomplete: unmerged commits on alpha-branch", output)
                        case.assertIsNone(staff.by_id(row.id))
                        case.assertTrue(journal.exists())
                        case.assertIn(commit, git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"))
                        _ = git(case.checkout, "merge", "-q", "--ff-only", commit)
                    code, output = case.retire()
                    case.assertEqual(code, 0, output)
                    case.assertFalse(case.worktree.exists())
                    case.assertIsNone(staff.by_id(row.id))
                    case.assertFalse(journal.exists())
                    if failure == "origin":
                        case.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", "refs/heads/alpha-branch"), "")
                finally:
                    case.doCleanups()

    def check_delayed_copy_cleanup(self, *, new_receipt: bool) -> None:
        self.park_without_worktree()
        row = self.move_to_other_machine()
        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", self.worktree, staff.ParkedBranch("alpha-branch")),
                                 expected=row.worktree)
        parent = staff.snapshot().parent_of(row)
        assert parent is not None
        base = git(self.checkout, "rev-parse", "main")
        worktrees.write_record(worktrees.new_record(self.worktree, "alpha-branch", self.checkout, base, "alpha", "main"))
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        with registered_workspace(row.id, self.checkout, "HEAD", name="peer-editor", branch="editor") as tree:
            pass
        delayed: list[list[str]] = []

        def lose_cleanup_request(args: list[str], stdin: str = "",
                                 limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT, *,
                                 propagate_timeout: bool = False) -> tuple[int, str]:
            if args[0] == "_retired-copy-cleanup":
                delayed.append(args)
                return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_cleanup_request):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("cleanup pending", output)
        self.assertIn(f"Run agents retire {row.id} again.", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertTrue(tree.is_dir())
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())
        old_request, = delayed
        old_record = staff.authority_snapshot()
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn(f"removed {tree}", output)
        replacement = fixture_member("unit", name="replacement", parent=parent.id, runtime_id=row.id,
                                     worktree=row.worktree)
        with registered_workspace(row.id, self.checkout, "HEAD", name="replacement", branch="editor") as new_tree:
            pass
        if new_receipt:
            with mock.patch.object(shutdown, "run_remote", side_effect=lose_cleanup_request):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("cleanup pending", output)
            self.assertIsNone(staff.by_id(row.id))
        before = staff.snapshot()
        code, output = self.remote_call(old_request)
        self.assertEqual(code, 0, output)
        self.assertNotIn(f"removed {new_tree}", output)
        self.assertEqual(git(new_tree, "rev-parse", "HEAD"), git(self.checkout, "rev-parse", "HEAD"))
        self.assertEqual(staff.snapshot(), before)
        if new_receipt:
            with redirect_stdout(io.StringIO()) as output:
                code = shutdown.retirement_completion_for_reference(row.id, old_record)
            self.assertEqual(code, 0, output.getvalue())
            self.assertIn("superseded", output.getvalue())
            self.assertNotIn("copy cleanup complete", output.getvalue())
            self.assertEqual(staff.authority_snapshot(), before)
        if new_receipt:
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn(f"removed {new_tree}", output)
            self.assertFalse(new_tree.exists())
        else:
            self.assertEqual(staff.by_id(row.id), replacement)

    def check_deferred_retired_mirror(self, *, dashless: bool, linux_receiver: bool) -> None:
        self.park_without_worktree()
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        owner = row.id.replace("-", "") if dashless else row.id
        mirror = copies.RemoteMirror(owner, copies.SelectedRepository("hana"), "linux-mirror" if linux_receiver else "mac",
                                     str(self.root / "mirrors/retired-unit"), "alpha-session")
        run = subprocess.run
        requests: list[list[str]] = []

        def unavailable(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "ssh" and "mirror-remove" in command[-1]:
                requests.append(command)
                return subprocess.CompletedProcess(command, 255, "", "ssh: connect to host mac: timed out")
            return cast(Callable[..., subprocess.CompletedProcess[str]], run)(command, **kwargs)

        with remote_test_support.local_remote_transport(self.root):
            _ = write_shutdown_fixture_setting(self.root / ".claude/config/mac_test.conf", "mirror_root=~/mirrors\n")
            self.assertEqual(publish_mirror(mirror), 0)
            with mock.patch.object(subprocess, "run", unavailable):
                code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("cleanup pending", output)
            self.assertIn("mirror removal is deferred", output)
            self.assertIsNone(staff.by_id(row.id))
            receipt = staff.snapshot().retirement_cleanup.get(row.id)
            assert isinstance(receipt, staff.RetiredUnitCopyCleanup)
            deferred_mirror = copies.read_remote_mirror(copies.remote_record_path(mirror))
            self.assertIs(deferred_mirror.removal, copies.RemoteRemoval.DEFERRED)
            self.assertEqual(deferred_mirror.retirement, staff.RetiredCopyCleanupRequest(row.id, receipt.token, receipt.machine))
            command, = requests
            self.assertIn(receipt.token, command[-1])
            if linux_receiver:
                staff_file = os.environ["STAFF_FILE"]

                def receiver_ssh(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                    if args[:4] == ["ssh", "-o", "BatchMode=yes", "natedev"] and "staff.py show" in args[-1]:
                        with mock.patch.dict(os.environ, {"STAFF_FILE": staff_file}):
                            with redirect_stdout(io.StringIO()) as reply:
                                status = staff.main(["show", "--snapshot", "--gzip", "--json"])
                        return subprocess.CompletedProcess(args, status, reply.getvalue(), "")
                    return cast(Callable[..., subprocess.CompletedProcess[str]], run)(args, **kwargs)

                started = time.monotonic()
                with (mock.patch.dict(os.environ), mock.patch.object(remote, "local_machine", return_value="linux-mirror"),
                      mock.patch.object(subprocess, "run", side_effect=receiver_ssh), redirect_stderr(io.StringIO()) as errors):
                    del os.environ["STAFF_FILE"]
                    receiver_code = copies.main(["mirror-remove", "--path", mirror.path, "--owner", owner, "--repository", "hana",
                        "--session", mirror.session, "--host", mirror.host,
                        "--cleanup-token", receipt.token, "--cleanup-machine", receipt.machine])
                receiver = (f"{time.monotonic() - started:.3f}s; receiver result: {receiver_code}; "
                            f"timeout source: {errors.getvalue() or 'none'}")
                self.assertEqual(receiver_code, 0, receiver)
                self.assertFalse(Path(mirror.path).exists(), receiver)
            code, output, diagnostic = self.retire_with_mirror_diagnostic()
            self.assertEqual(code, 0, diagnostic)
            self.assertIn("copy cleanup complete", output, diagnostic)
            self.assertFalse(Path(mirror.path).exists(), diagnostic)
            self.assertFalse(copies.remote_record_path(mirror).exists(), diagnostic)
            self.assertNotIn(row.id, staff.snapshot().retirement_cleanup)
            _ = fixture_member("unit", name=row.name, parent=row.parent, worktree=row.worktree, runtime_id=row.id)
            self.assertEqual(publish_mirror(mirror), 0)
            reply = run(command, text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertNotEqual(reply.returncode, 0, reply.stdout)
            self.assertIn("copy cleanup authorization is no longer current", reply.stderr)
            self.assertTrue(Path(mirror.path).is_dir())

    def outside_director(self) -> Path:
        self.claude = []
        old = self.config / "projects" / worktree_links.project_folder(self.worktree) / f"{DIRECTOR}.jsonl"
        old.unlink()
        folder = self.root / "original-checkout"
        self.transcript(folder)
        return folder

    def test_retirement_keeps_the_transcript_in_its_original_folder(self) -> None:
        folder = self.outside_director()
        transcript = self.config / "projects" / worktree_links.project_folder(folder) / f"{DIRECTOR}.jsonl"
        old = self.root / "old-checkout"
        _ = transcript.write_text("\n".join(json.dumps({"cwd": str(cwd)})
                                            for cwd in (old, old, folder, folder)) + "\n")
        before = transcript.read_bytes(), transcript.stat().st_mtime_ns
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id))
        self.assertFalse(self.worktree.exists())
        self.assertEqual((transcript.read_bytes(), transcript.stat().st_mtime_ns), before)


    def test_retirement_allows_a_worktree_with_only_the_project_started_line(self) -> None:
        plan = self.worktree / "work.txt"
        _ = plan.write_text(plan.read_text() + "- **Project started:** 2026-10-18T22:00:00-04:00\n")
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertFalse(self.worktree.exists())
        self.assertIsNone(staff.by_id(self.unit_staff_id))

    def test_retirement_refuses_a_held_worktree_lock(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        with mock.patch.object(staff, "slot_operation", side_effect=staff.StaffRefused("alpha: another operation holds this row")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertEqual(output.splitlines(), [
            f"Retirement is incomplete: alpha: another operation holds this row. Run agents retire {row.id} again."
        ])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(self.worktree.is_dir())
        self.assertEqual(self.stops(), [])

        for held in (False, True):
            with self.subTest(held=held):
                case = RetireUnitTests()
                case.setUp()
                try:
                    lease = case.worktree.with_name(case.worktree.name + ".lease.json")
                    lock = case.worktree.with_name(case.worktree.name + ".lock")
                    _ = lease.write_text("{}\n")
                    lock.touch()
                    with lock.open("r+") as descriptor:
                        if held:
                            fcntl.flock(descriptor, fcntl.LOCK_EX)
                        code, output = case.retire()

                    self.assertEqual(code, 0, output)
                    if held:
                        self.assertIn("the worktree lock is held", output)
                    self.assertEqual(case.worktree.is_dir(), held)
                    self.assertEqual(staff.by_id(case.unit_staff_id) is not None, held)
                    self.assertEqual(lease.is_file(), held)
                    self.assertEqual(lock.is_file(), held)
                finally:
                    case.doCleanups()

    def test_retirement_removes_the_gate_copy_owned_by_the_unit_worktree(self) -> None:
        owner = copies.source_owner(self.worktree)
        with copies.standing(owner, self.worktree, copies.CommittedSource("HEAD")) as checkout:
            self.assertTrue(checkout.exists())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertTrue(checkout.exists())
        self.assertEqual(build_folders.build_folder_state(checkout), "free")

    def test_retirement_removes_only_its_remote_mirrors(self) -> None:
        mine = copies.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        other = copies.RemoteMirror("beta-unit", copies.SelectedRepository("hana"), "mac", "mirror/beta", "beta-session")

        def probe_leases(_previous: staff.StaffId, _owner: staff.StaffId) -> None:
            with self.assertRaises(copies.BusyRemoteMirror), copies.remote_lease(mine):
                self.fail("Retirement released the unit's mirror lease before it moved List items.")
            with copies.remote_lease(other):
                pass

        with (fake_remote_removal((mine, other)) as remove,
              mock.patch.object(copies, "request_mirror_removal") as check,
              mock.patch.object(shutdown, "retirement_move_list_items", side_effect=probe_leases) as move_items):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        move_items.assert_called_once()
        check.assert_called_once_with(mine, mode=copies.MirrorRemovalMode.CHECK)
        remove.assert_called_once_with(mine)
        self.assertEqual(copies.owned_remote_mirrors("beta-unit"), [other])

    def test_retirement_refuses_a_busy_remote_mirror_without_changing_the_unit(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        self.check_busy_mirror_refusal(row)

    def test_retirement_checks_the_mirror_hosts_floor_lease_before_writing(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac",
                                     str(self.root / "mirrors/alpha"), "alpha-session")
        before = staff.authority_snapshot()
        with local_mirror_removal_transport(self.root):
            _ = write_shutdown_fixture_setting(Path(os.environ["CONF_DIR"]) / "mac_test.conf", "mirror_root=~/mirrors\n")
            self.assertEqual(publish_mirror(mirror), 0)
            path = Path(mirror.path)
            with build_folders.mac_mirror_hold(path, build_folders.MacMirrorHold.SHARED):
                entries = set(path.parent.iterdir())
                code, output = self.retire()
                self.assertEqual(code, 1, output)
                self.assertIn("busy", output)
                self.assertEqual(set(path.parent.iterdir()), entries)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertTrue(copies.remote_record_path(mirror).exists())

    def test_retirement_refuses_an_unrelated_process_before_writing(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        child = self.orphan_child("TEST-visitor")
        before = staff.authority_snapshot()
        with (mock.patch.object(unit_move, "processes_inside", return_value=[child.pid]),
              mock.patch.object(shutdown, "retirement_move_list_items") as move_items):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn(f"unowned process {child.pid}", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertIsNone(child.poll())
        move_items.assert_not_called()

    def test_remote_retirement_requires_a_writable_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        journal = shutdown.retirement_journal(row)
        before = staff.authority_snapshot()

        def write(path: Path, content: str) -> None:
            if path == journal:
                raise PermissionError("fixture forwarding journal is read-only")
            write_text_atomic(path, content)

        with mock.patch.object(shutdown, "write_text_atomic", side_effect=write):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("fixture forwarding journal is read-only", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(journal.exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / journal.name).exists())
        self.assertTrue(self.worktree.exists())

    def test_retirement_validates_change_review_before_moving_list_items(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        before = staff.authority_snapshot()
        folder = self.root / "change-review"
        folder.mkdir()
        review = folder / f"{change_review.PREFIX}alpha.md"
        malformed = f"{change_review.SECTION}\n\n| Producer | Change |\n| --- | --- |\n| {row.id} |\n"
        _ = review.write_text(malformed)
        entry = mock.Mock(keeper=row.id, item=mock.Mock(id="1", owner=row.id))
        with (mock.patch.object(change_review, "lists_directory", return_value=folder),
              mock.patch.object(the_list, "scan_list_records", return_value=(entry,)),
              mock.patch.object(the_list, "move_owner") as move):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(review.read_text(), malformed)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        move.assert_not_called()

    def test_remote_retirement_refuses_a_busy_mirror_without_writing_a_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        registry = self.root / "caller-mirrors"
        remote_registry = self.root / "worktree-mirrors"
        remote_registry.mkdir()

        def registry_for_host() -> Path:
            return remote_registry if remote.local_machine() == "mac" else registry

        with mock.patch.object(copies, "remote_registry", side_effect=registry_for_host):
            self.check_busy_mirror_refusal(row)
        self.assertEqual(list(remote_registry.glob("*.json")), [])
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())

    def test_remote_retirement_refuses_a_busy_worktree_mirror_without_writing_a_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        registry = self.root / "caller-mirrors"
        remote_registry = self.root / "worktree-mirrors"

        def registry_for_host() -> Path:
            return remote_registry if remote.local_machine() == "mac" else registry

        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        with ExitStack() as held:
            with mock.patch.object(copies, "remote_registry", return_value=remote_registry):
                copies.register_remote(mirror)
                _ = held.enter_context(copies.remote_lease(mirror))
            with mock.patch.object(copies, "remote_registry", side_effect=registry_for_host):
                code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("alpha-session", output)
        self.assertIn("mirror/alpha", output)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())

    def test_remote_retirement_rechecks_mirrors_before_moving_the_duty(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        before = staff.authority_snapshot()
        parent = before.parent_of(row)
        assert parent is not None
        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        registry = self.root / "worktree-mirrors"
        with mock.patch.object(copies, "remote_registry", return_value=registry):
            copies.register_remote(mirror)
            registration = copies.remote_record_path(mirror)

        def registry_for_host() -> Path:
            return registry if remote.local_machine() == "mac" else self.root / "caller-mirrors"

        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name
        with (mock.patch.object(copies, "remote_registry", side_effect=registry_for_host),
              mock.patch.object(copies, "request_mirror_removal",
                               side_effect=[None, copies.RemoteHostUnreachable("fixture mirror host offline")]) as probe,
              mock.patch.object(shutdown, "retirement_move_list_items", wraps=shutdown.retirement_move_list_items) as move):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 0, output)
        self.assertIn("Retirement checks are incomplete: fixture mirror host offline", output)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())
        self.assertTrue(registration.is_file())
        move.assert_not_called()

        with (mock.patch.object(copies, "remote_registry", side_effect=registry_for_host),
              fake_remote_removal(()), mock.patch.object(copies, "request_mirror_removal")):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertEqual(staff.duty_holder(staff.snapshot(), duty), replace(parent, duties=(duty,)))
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_refuses_a_missing_duty_recipient_before_changes(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        before = staff.authority_snapshot()
        parent = before.parent_of(row)
        assert parent is not None
        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        code, output = self.retire()

        self.assertEqual(code, 1, output)
        self.assertIn(f"Run agents retire {row.id} --duty-to {parent.id}", output)
        self.assertIn("Retirement removed nothing", output)
        self.assertNotIn("Retirement is incomplete", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_refuses_an_invalid_duty_recipient_before_changes(self) -> None:
        row = self.move_to_other_machine()
        _ = staff.move_duty(staff.Duty.SCRATCH_FOLDER_CLEANER, row.id)
        before = staff.authority_snapshot()
        worker, = before.find(kind="worker", parent=row.id)
        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        for recipient in ("typo", worker.id, row.id):
            with self.subTest(recipient=recipient):
                code, output = self.retire("--duty-to", recipient)
                self.assertEqual(code, 1, output)
                self.assertIn(f"{recipient}: choose", output)
                self.assertIn("Retirement removed nothing", output)
                self.assertNotIn("Retirement is incomplete", output)
                self.assertEqual(staff.authority_snapshot(), before)
                self.assertEqual(self.stops(), [])
                self.assertFalse(journal.exists())
                self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_checks_unknown_and_test_duties_before_writing_journals(self) -> None:
        row = self.move_to_other_machine()
        snapshot = staff.authority_snapshot()
        parent = snapshot.parent_of(row)
        assert parent is not None
        unknown = replace(row, unknown_duties=("future-duty",))
        atomic_file.write_text_atomic(self.staff.staff_file, replace(snapshot, rows=tuple(
            unknown if member.id == row.id else member for member in snapshot.rows)).encode())
        test_parent = fixture_member("test_showrunner", name="fixture-test-showrunner")
        test_unit = fixture_member("test_unit", name="fixture-test-unit", parent=test_parent.id,
                                   worktree=staff.PresentWorktree("mac", self.root / "test-checkout"))
        before = staff.authority_snapshot()
        for member, expected in ((unknown, "holds duties unknown to this copy"), (test_unit, "is a test unit")):
            with (self.subTest(kind=member.kind),
                  mock.patch.object(shutdown, "save_retirement_completion") as save):
                code, output = self.retire("--duty-to", parent.id, reference=member.id)
            self.assertEqual(code, 1, output)
            self.assertIn(expected, output)
            self.assertIn("Retirement removed nothing", output)
            self.assertEqual(staff.authority_snapshot(), before)
            self.assertEqual(self.stops(), [])
            save.assert_not_called()

        arguments = {"action": "retire", "identity": row.id, "merge_branch": "main", "duty_to": parent.id,
                     "rows": [member.to_json() for member in before.rows]}
        with mock.patch.object(shutdown, "save_retirement_completion") as save:
            code, output = self.remote_call(["_unit-local"], json.dumps(arguments))
        self.assertEqual(code, 1, output)
        reply = cast(dict[str, object], json.loads(output))
        self.assertIs(reply.get("retirement_started"), False)
        self.assertIn("holds duties unknown to this copy", str(reply["output"]))
        save.assert_not_called()

    def test_retirement_completion_keeps_duties_on_inactive_rows(self) -> None:
        row = fixture_member("producer", name="fixture-inactive-duty", worktree=staff.PresentWorktree("mac", self.worktree))
        row = replace(row, duties=(staff.Duty.SCRATCH_FOLDER_CLEANER,))
        for inactive in (replace(row, retirement=staff.RetiredProducer("fixture")),
                         replace(row, doc=staff.WrappedDoc("mac", self.doc))):
            with self.subTest(row=inactive):
                self.assertFalse(staff.hand_over_retirement_duties(staff.StaffSnapshot((inactive,)), inactive, row.id))
                self.assertEqual(shutdown.retirement_completed_row(inactive), inactive)

    def test_remote_retirement_keeps_the_forwarding_journal_when_retire_loses_ssh(self) -> None:
        row = self.move_to_other_machine()
        before = staff.authority_snapshot()
        journal = shutdown.retirement_journal(row)
        actions: list[object] = []

        def lose_retire(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                        *, propagate_timeout: bool = False) -> tuple[int, str]:
            if args == ["_unit-local"]:
                payload = cast(dict[str, object], json.loads(stdin))
                action = payload["action"]
                actions.append(action)
                if action == shutdown.RetirementRun.RETIRE.value:
                    self.assertTrue(journal.is_file())
                    return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_retire):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(actions, ["retire-check", "retire"])
        self.assertIn("Cannot confirm retirement on the worktree host", output)
        self.assertIn("Cleanup journal retained.", output)
        self.assertNotIn("Retirement removed nothing", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertTrue(journal.is_file())
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())

    def test_remote_retirement_refreshes_the_forwarding_journal_after_a_session_change(self) -> None:
        row = self.move_to_other_machine()
        journal = shutdown.retirement_journal(row)

        def lose_retire(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                        *, propagate_timeout: bool = False) -> tuple[int, str]:
            if args == ["_unit-local"]:
                payload = cast(dict[str, object], json.loads(stdin))
                if payload["action"] == shutdown.RetirementRun.RETIRE.value:
                    return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_retire):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("Cannot confirm retirement on the worktree host", output)
        self.assertEqual(shutdown.retirement_json(journal)["completed_row"], row.to_json())

        _ = self.stop_session(row.current_session)
        session = staff.native_id(fixture_runtime_id("retirement-forwarding-retry"))
        updated = staff.update_current_session(row.current_session, session)
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Copy cleanup is incomplete: fixture copy failure", output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertEqual(shutdown.retirement_json(journal)["completed_row"], updated.to_json())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(self.worktree.exists())

    def test_staff_id_retries_use_the_receipts_worktree_host_journal(self) -> None:
        row = self.move_to_other_machine()
        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        def lose_retire(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                        *, propagate_timeout: bool = False) -> tuple[int, str]:
            if args == ["_unit-local"] and json.loads(stdin)["action"] == shutdown.RetirementRun.RETIRE.value:
                return 255, ""
            return self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)

        with mock.patch.object(shutdown, "run_remote", side_effect=lose_retire):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertEqual(shutdown.retirement_json(journal)["completed_row"], row.to_json())

        _ = self.stop_session(row.current_session)
        session = staff.native_id(fixture_runtime_id("retirement-worktree-retry"))
        updated = staff.update_current_session(row.current_session, session)
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.remote_call(["retire", row.id])
            self.assertEqual(code, 0, output)
            self.assertIn("Copy cleanup is incomplete: fixture copy failure", output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertIsInstance(staff.authority_snapshot().retirement_cleanup.get(row.id), staff.RetirementCheckoutClaim)
            self.assertEqual(shutdown.retirement_json(worktree_journal)["completed_row"], updated.to_json())

            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIn("Copy cleanup is incomplete: fixture copy failure", output)
            self.assertEqual(shutdown.retirement_json(journal)["completed_row"], row.to_json())
            self.assertTrue(worktree_journal.exists())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertNotIn(row.id, staff.authority_snapshot().retirement_cleanup)
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())
        self.assertFalse(self.worktree.exists())

    def test_remote_retirement_keeps_both_journals_after_a_duty_transfer(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        parent = staff.authority_snapshot().parent_of(row)
        assert parent is not None
        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        def lose_reply(args: list[str], stdin: str = "", limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT,
                          *, propagate_timeout: bool = False) -> tuple[int, str]:
            code, output = self.remote_call(args, stdin, limit, propagate_timeout=propagate_timeout)
            if args == ["_unit-local"] and json.loads(stdin)["action"] == shutdown.RetirementRun.RETIRE.value:
                reply = cast(dict[str, object], json.loads(output))
                self.assertIs(reply["retirement_started"], True)
                return 255, ""
            return code, output

        with mock.patch.object(staff, "remove_unit_for_retirement", side_effect=OSError("fixture staff removal failure")):
            with mock.patch.object(shutdown, "run_remote", side_effect=lose_reply):
                code, output = self.retire("--duty-to", parent.id)
            self.assertEqual(code, 1, output)
            self.assertIn("Cannot confirm retirement on the worktree host", output)
            self.assertIn("Cleanup journal retained.", output)
            self.assertNotIn("Retirement removed nothing", output)
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual(staff.duty_holder(staff.authority_snapshot(), duty), replace(parent, duties=(duty,)))
            self.assertTrue(journal.exists())
            self.assertTrue(worktree_journal.exists())

            code, output = self.retire()
            self.assertEqual(code, 1, output)
            self.assertIn("Retirement is incomplete: fixture staff removal failure", output)
            self.assertNotIn("Retirement removed nothing", output)
            self.assertTrue(journal.exists())
            self.assertTrue(worktree_journal.exists())

        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_remote_retirement_refuses_to_lose_duties_on_an_older_host(self) -> None:
        row = self.move_to_other_machine()
        duty = staff.Duty.SCRATCH_FOLDER_CLEANER
        _ = staff.move_duty(duty, row.id)
        before = staff.authority_snapshot()
        holder = before.by_id(row.id)
        parent = before.parent_of(row)
        assert holder is not None and parent is not None
        actions: list[object] = []

        def older_host(args: list[str], stdin: str = "",
                       limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> tuple[int, str]:
            if args != ["_unit-local"]:
                return self.remote_call(args, stdin, limit)
            payload = cast(dict[str, object], json.loads(stdin))
            action = payload["action"]
            actions.append(action)
            if action == "retire":
                # The old host removes the row and ignores the requested duty transfer.
                staff.remove_unit_for_retirement(holder, parent, before.children(row.id, "worker"), "a" * 32)
                return 1, ""
            code, output = self.remote_call(args, stdin, limit)
            reply = cast(dict[str, object], json.loads(output))
            self.assertEqual(code, 0, output)
            del reply["retirement_protocol"]
            return code, json.dumps(reply)

        with mock.patch.object(shutdown, "run_remote", side_effect=older_host):
            code, output = self.retire("--duty-to", parent.id)
        self.assertEqual(code, 1, output)
        self.assertEqual(actions, ["retire-check"])
        self.assertIn("Update the retirement command on mac", output)
        self.assertIn(f"agents retire {row.id} --duty-to {parent.id}", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertFalse((self.root / "remote-shutdown/retire-worktrees" / f"{row.id}.json").exists())

    def test_legacy_mirror_check_preserves_the_old_callers_status_codes(self) -> None:
        before = staff.authority_snapshot()
        mirror = copies.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"),
                                     "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        registration = copies.remote_record_path(mirror)
        cases = ((None, 0), (copies.RemoteMirrorKept("fixture mirror is busy"), 1),
                 (copies.RemoteHostUnreachable("fixture host offline"), 2))
        for error, expected in cases:
            with (self.subTest(expected=expected), redirect_stdout(io.StringIO()) as output,
                  mock.patch.object(copies, "request_mirror_removal", side_effect=[error]) as probe):
                code = shutdown.main(["_retire-check-mirrors", str(self.unit_staff_id)])
            self.assertEqual(code, expected, output.getvalue())
            probe.assert_called_once_with(mirror, mode=copies.MirrorRemovalMode.CHECK)
            self.assertEqual(staff.authority_snapshot(), before)
            self.assertEqual(self.stops(), [])
            self.assertTrue(registration.is_file())

    def test_live_processes_after_staff_removal_keep_exit_one_until_cleanup(self) -> None:
        row = self.move_to_other_machine()
        journal = shutdown.retirement_journal(row)
        worktree_journal = self.root / "remote-shutdown/retire-worktrees" / journal.name

        def processes(_path: Path) -> list[int]:
            return [4102] if staff.authority_snapshot().by_id(row.id) is None else []

        with (mock.patch.object(unit_move, "processes_inside", side_effect=processes),
              mock.patch.object(shutdown, "retirement_stop_orphan", return_value=[])):
            code, output = self.retire()
            self.assertEqual(code, 1, output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertTrue(journal.exists())
            self.assertTrue(worktree_journal.exists())
            self.assertTrue(self.worktree.exists())
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("live processes remain", output)
        self.assertIn("Cleanup journal retained.", output)
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(journal.exists())
        self.assertFalse(worktree_journal.exists())

    def test_retirement_refuses_a_mirror_hosts_usage_error(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        before = staff.authority_snapshot()
        reply = mac_transport.MacCommandExited(2, "rc=2", "error: unrecognized arguments: --check", "")
        with mock.patch.object(mac_transport, "run_mac_command", return_value=reply):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("mirror check failed with a usage error", output)
        self.assertIn("Update copies.py on mac", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())

    def test_mac_retirement_names_the_failed_list_operation(self) -> None:
        for write, operation in ((False, "check"), (True, "move")):
            with (self.subTest(operation=operation), mock.patch.object(sys, "platform", "darwin"),
                  mock.patch.object(shutdown, "run_remote", return_value=(255, "")),
                  self.assertRaisesRegex(shutdown.RetirementBeforeRemoval,
                                         f"Cannot {operation} the unit's List items and review rows on natedev")):
                shutdown.retirement_list_ownership(self.unit_staff_id, staff.StaffId("parent"), write=write)

    def test_pane_only_retirement_retry_keeps_a_busy_mirror(self) -> None:
        row = self.move_to_other_machine()
        _ = git(self.checkout, "worktree", "remove", "--force", str(self.worktree))
        row = staff.set_worktree(row.id, staff.RemovedWorktree("mac", self.worktree,
                                 staff.ParkedBranch("alpha-branch")), expected=row.worktree)
        self.worktree.mkdir()
        _ = self.stop_session(DIRECTOR)
        _ = self.stop_session(SEAT)
        self.calls.clear()
        with mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "remote-shutdown")}):
            _ = self.save_retirement_before_staff_write(row, pane_only=True)
            journal = shutdown.retirement_journal(row)
        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        with copies.remote_lease(mirror), mock.patch.object(copies, "remove_trees") as remove:
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(row.id))
        self.assertFalse(journal.exists())
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertTrue(self.worktree.is_dir())
        self.assertTrue(copies.remote_record_path(mirror).is_file())
        remove.assert_not_called()

    def test_local_retirement_without_a_mirror_does_not_need_the_mac(self) -> None:
        other = copies.RemoteMirror("beta-unit", copies.SelectedRepository("hana"), "mac", "mirror/beta", "beta-session")
        copies.register_remote(other)
        with (mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(shutdown, "read_peer_retirement_mirrors", return_value=(255, "")) as peer):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIsNone(staff.by_id(self.unit_staff_id), output)
        self.assertFalse(self.worktree.exists())
        self.assertTrue(copies.remote_record_path(other).is_file())
        peer.assert_not_called()

    def test_local_retirement_removes_a_localhost_mirror_without_the_mac(self) -> None:
        mirror = copies.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "localhost",
                                     str(self.root / "mirrors/alpha"), "alpha-session")
        with (local_mirror_removal_transport(self.root),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(shutdown, "read_peer_retirement_mirrors", return_value=(255, "")) as peer):
            _ = write_shutdown_fixture_setting(self.root / ".claude/config/mac_test.conf", "mirror_root=~/mirrors\n")
            self.assertEqual(publish_mirror(mirror), 0)
            code, _, diagnostic = self.retire_with_mirror_diagnostic()
        self.assertEqual(code, 0, diagnostic)
        self.assertIsNone(staff.by_id(self.unit_staff_id), diagnostic)
        self.assertFalse(Path(mirror.path).exists(), diagnostic)
        self.assertFalse(copies.remote_record_path(mirror).exists(), diagnostic)
        peer.assert_not_called()

    def test_local_mac_retirement_refuses_a_busy_mirror_in_the_natedev_registry(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        row = staff.set_worktree(row.id, staff.PresentWorktree("mac", self.worktree), expected=row.worktree)
        before = staff.authority_snapshot()
        sessions_before = self.claude.copy()
        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        with (ExitStack() as held, mock.patch.object(shutdown, "local_machine", return_value="mac"),
              mock.patch.object(shutdown, "other_machine", return_value="natedev"),
              mock.patch.object(shutdown, "retirement_move_list_items") as move_items):
            with mock.patch.object(copies, "remote_registry", return_value=self.root / "peer-mirrors"):
                copies.register_remote(mirror)
                _ = held.enter_context(copies.remote_lease(mirror))
                registration = copies.remote_record_path(mirror)
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("alpha-session", output)
        self.assertIn("mirror/alpha", output)
        self.assertEqual(staff.authority_snapshot(), before)
        self.assertEqual(self.claude, sessions_before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertTrue(registration.is_file())
        move_items.assert_not_called()

    def check_busy_mirror_refusal(self, row: staff.StaffRow) -> None:
        staff_before = staff.authority_snapshot()
        sessions_before = self.claude.copy()
        mirror = copies.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        copies.register_remote(mirror)
        with (copies.remote_lease(mirror), mock.patch.object(copies, "remove_remote_mirror") as remove,
              mock.patch.object(shutdown, "retirement_move_list_items") as move_items):
            code, output = self.retire()
        self.assertEqual(code, 1, output)
        self.assertIn("alpha-session", output)
        self.assertIn("mirror/alpha", output)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(staff.authority_snapshot().rows, staff_before.rows)
        self.assertEqual(staff.authority_snapshot().retirement_cleanup, staff_before.retirement_cleanup)
        self.assertEqual(self.claude, sessions_before)
        self.assertEqual(self.stops(), [])
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertTrue(self.worktree.exists())
        self.assertTrue(copies.remote_record_path(mirror).exists())
        move_items.assert_not_called()
        remove.assert_not_called()

    def test_retirement_can_retry_copy_cleanup_after_a_remote_removal_fails(self) -> None:
        row = staff.by_id(self.unit_staff_id)
        assert row is not None
        mirror = copies.RemoteMirror(str(row.id), copies.SelectedRepository("hana"), "mac", "mirror/alpha", "alpha-session")
        with (fake_remote_removal((mirror,)) as remove,
              mock.patch.object(copies, "request_mirror_removal")):
            with mock.patch.object(copies, "remove_remote_mirror", side_effect=copies.CopyError("fixture mirror removal failed")):
                code, output = self.retire()
            self.assertEqual(code, 1, output)
            self.assertIn("Copy cleanup is incomplete: fixture mirror removal failed", output)
            self.assertIsNone(staff.by_id(row.id))
            self.assertTrue(shutdown.retirement_journal(row).exists())
            self.assertTrue(self.worktree.is_dir())
            self.assertTrue(copies.remote_record_path(mirror).exists())
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        remove.assert_called_once_with(mirror)
        self.assertFalse(shutdown.retirement_journal(row).exists())
        self.assertFalse(self.worktree.exists())

    def test_remote_retirement_can_retry_by_staff_id_without_a_forwarding_journal(self) -> None:
        row = self.move_to_other_machine()
        with mock.patch.object(copies, "remove_trees", side_effect=copies.CopyError("fixture copy failure")):
            code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("Cleanup journal retained", output)
        self.assertIsNone(staff.by_id(row.id))
        shutdown.retirement_journal(row).unlink()
        code, output = self.retire()
        self.assertEqual(code, 0, output)
        self.assertIn("alpha retired", output)
        self.assertFalse(self.worktree.exists())

    def retire_with_mirror_diagnostic(self) -> tuple[int, str, str]:
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        attempts: list[str] = []

        def observe(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            if arguments[0] != "ssh" or "; copies_status=" not in arguments[-1]:
                return run(arguments, **options)
            started = time.monotonic()
            try:
                reply = run(arguments, **options)
            except subprocess.TimeoutExpired as error:
                attempts.append(f"{time.monotonic() - started:.3f}s; receiver result unavailable; " +
                                f"timeout source: caller SSH ({error.timeout}s); stderr: {error.stderr!r}")
                raise
            attempts.append(f"{time.monotonic() - started:.3f}s; receiver result: " +
                            f"{reply.returncode} {reply.stdout.strip()!r}; timeout source: {reply.stderr or 'none'}")
            return reply

        started = time.monotonic()
        with mock.patch.object(subprocess, "run", side_effect=observe):
            code, output = self.retire()
        diagnostic = f"retirement elapsed {time.monotonic() - started:.3f}s\n" + "\n".join(attempts)
        return code, output, f"{output}\n{diagnostic}"

    def test_retirement_removes_an_idle_remote_mirror_through_the_remote_command(self) -> None:
        mirror = copies.RemoteMirror(str(self.unit_staff_id), copies.SelectedRepository("hana"), "mac",
                                     str(self.root / "mirrors/alpha"), "alpha-session")
        with local_mirror_removal_transport(self.root):
            _ = write_shutdown_fixture_setting(self.root / ".claude/config/mac_test.conf", "mirror_root=~/mirrors\n")
            self.assertEqual(publish_mirror(mirror), 0)
            code, _, diagnostic = self.retire_with_mirror_diagnostic()
        self.assertEqual(code, 0, diagnostic)
        self.assertFalse(Path(mirror.path).exists(), diagnostic)
        self.assertFalse(copies.remote_record_path(mirror).exists(), diagnostic)

@final
class WorkerRenameTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_duplicate_owner_name_keeps_staff_and_stopped_worker_panes_unchanged(self) -> None:

        world = PaneWorld()
        world.setup(self)
        runner = fixture_member("showrunner", name="TEST-runner")
        owner = fixture_member("unit", name="TEST-old", parent=runner.id)
        _ = fixture_member("unit", name="TEST-taken", parent=runner.id)
        child = fixture_worker("review", owner.id)
        world.add(owner, "w1:p0")
        world.add(child, "w1:p1", live=False, label="TEST-old-review")
        world.record(child, "w1:p1")
        before = self.staff_file.read_bytes()

        def retitle(pane: str, title: str, *, tab: bool = True) -> bool:
            del tab
            world.locations[pane]["label"] = title
            return True

        with mock.patch.object(world, "retitle", side_effect=retitle):
            arguments = ["rename", str(owner.id), "TEST-taken"]
            refused = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)
            self.assertNotEqual(refused.returncode, 0, refused.stderr)
            self.assertEqual(self.staff_file.read_bytes(), before)
            self.assertEqual(world.locations["w1:p1"]["label"], "TEST-old-review")
            arguments = ["rename", str(owner.id), "TEST-free"]
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(world.locations["w1:p1"]["label"], "TEST-free-review")
        self.assertIsInstance(worker_panes.observe(owner.id, staff.snapshot())[0], worker_panes.StoppedWorker)

    def test_owner_rename_keeps_workers_findable_closable_and_dispatchable(self) -> None:
        from contextlib import chdir
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        for kind in ("unit", "showrunner"):
            with self.subTest(kind=kind):
                fixture = WorkerPaneTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                write_text_atomic(fixture.root / "conf/production.conf",
                                  "# range: 0.01..\nrename_command_timeout_seconds=30\n")
                owner = (staff.rename(fixture.parent.id, "TEST-old") if kind == "unit" else
                         fixture_member("showrunner", name="TEST-old", parent=fixture.parent.parent))
                fixture.parent_id = owner.id
                if kind == "showrunner":
                    fixture.world.add(owner, "w2:p0", workspace="w2", tab="w2:t2")
                _ = fixture.enterContext(chdir(fixture.root))
                _ = subprocess.run(["git", "init", "-q", "-b", "TEST-checkout", str(fixture.root)],
                                   check=True, capture_output=True, text=True)
                started = fixture.start("impl", "impl")
                self.assertIsInstance(started, worker_panes.OpenWorker)
                assert isinstance(started, worker_panes.OpenWorker)
                stopped = fixture.worker("review")
                location = fixture.world.locations[started.pane]
                fixture.world.add(stopped, "w1:p9", live=False, label="TEST-old-review",
                                  workspace=str(location["workspace_id"]), tab=str(location["tab_id"]))
                fixture.world.record(stopped, "w1:p9")
                old_name = fixture.world.agent_names[-1]
                agents = {old_name: started.pane}
                original_run = fixture.world.run

                def run(*arguments: str, deadline: float = math.inf) -> str:
                    if arguments[:2] == ("agent", "rename"):
                        pane, name = arguments[2:]
                        previous = next(key for key, value in agents.items() if value == pane)
                        del agents[previous]
                        agents[name] = pane
                        fixture.world.commands.append(arguments)
                        return ""
                    return original_run(*arguments, deadline=deadline)

                failed_panes = {"w1:p9"}

                def retitle(pane: str, title: str, *, tab: bool = True) -> bool:
                    del tab
                    if pane in failed_panes:
                        failed_panes.remove(pane)
                        raise herdr_types.HerdrFailure("fixture retitle failed")
                    changed = fixture.world.locations[pane]["label"] != title
                    fixture.world.locations[pane]["label"] = title
                    return changed

                arguments = ["rename", str(owner.id), "TEST-new"]
                with (mock.patch.object(fixture.world, "run", side_effect=run),
                      mock.patch.object(fixture.world, "retitle", side_effect=retitle),
                      mock.patch.object(fixture.world, "save_layout")):
                    failed = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), CHECKOUT)
                    self.assertIn("fixture retitle failed", failed.stderr)
                    self.assertEqual(staff.by_id(owner.id), owner)
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), CHECKOUT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(agents, {"TEST-new-impl": started.pane})
                self.assertEqual(fixture.world.locations[started.pane]["label"], "TEST-new-impl")
                self.assertNotIn(old_name, [pane["label"] for pane in fixture.world.locations.values()])
                self.assertNotIn("impl", [pane["label"] for pane in fixture.world.locations.values()])
                self.assertEqual(fixture.world.locations["w1:p9"]["label"], "TEST-new-review")
                self.assertIsInstance(fixture.observation(stopped), worker_panes.StoppedWorker)
                self.assertIsInstance(fixture.observation(started.row), worker_panes.OpenWorker)
                fixture.completed_dispatch(started.row, "impl")
                closed = worker_panes.close(owner.id, staff.WorkerName.parse("impl"))
                self.assertIsInstance(closed, worker_panes.Closed)
                self.assertNotIn(started.pane, fixture.world.locations)
                resumed = fixture.start("impl", "impl")
                self.assertIsInstance(resumed, worker_panes.OpenWorker)
                assert isinstance(resumed, worker_panes.OpenWorker)
                self.assertEqual(resumed.row.id, started.row.id)
                self.assertEqual(fixture.world.agent_names[-1], "TEST-new-impl")
                self.assertEqual(fixture.world.locations[resumed.pane]["label"], "TEST-new-impl")
                self.assertNotIn(old_name, [pane["label"] for pane in fixture.world.locations.values()])

        class QualifiedWorkerCase(Enum):
            OWNER_SUFFIX = "a prefix ends with the owner name"
            OWNER_PREFIX = "the owner name is the prefix"
            UNDECIDED = "the prefix does not end with the owner name"
            DASHED_ROLE = "the bare role contains a dash"
            NUMBERED_DASHED_ROLE = "the bare role contains a dash and digits"
            UNDECIDED_DASHED_ROLE = "an undecided prefix keeps the dashed role"
            SHELL_NO_TWIN = "the renamed row retains its shell pane"
            PROCESS_UNKNOWN = "the shell process evidence is temporarily unreadable"
            TERMINAL_UNKNOWN = "the shell terminal evidence is temporarily incomplete"
            RETIRE_REFUSED = "a live native process prevents retirement"
            CLOSED_CLASH = "the old row has no pane or active dispatch"
            MISLEADING_LABEL = "another native owner has the old worker display name"
            ACTIVE_CLASH = "the old row has an active dispatch"
            OPEN_CLASH = "the old row has an open pane"
            SHELL_CLASH = "the old row retains its shell pane"

        for owner_kind in ("unit", "showrunner"):
            for scenario in QualifiedWorkerCase:
                with self.subTest(owner_kind=owner_kind, migration=scenario):
                    fixture = WorkerPaneTests()
                    fixture.setUp()
                    try:
                        _ = fixture.enterContext(mock.patch.object(unit_runs, "ASTRA_RUN_ROOT", fixture.root / "astra"))
                        owner = (staff.rename(fixture.parent.id, "TEST-handler") if owner_kind == "unit" else
                                 fixture_member("showrunner", name="TEST-handler", parent=fixture.parent.parent))
                        fixture.parent_id = owner.id
                        if owner_kind == "showrunner":
                            fixture.world.add(owner, "w2:p0", workspace="w2", tab="w2:t2")
                        bare = ("astra-designer" if scenario in (QualifiedWorkerCase.DASHED_ROLE,
                                QualifiedWorkerCase.UNDECIDED_DASHED_ROLE) else
                                "astra-reviewer1481574" if scenario is QualifiedWorkerCase.NUMBERED_DASHED_ROLE else "review")
                        prefix = ("TEST-handler" if scenario is QualifiedWorkerCase.OWNER_PREFIX else
                                  "TEST-handler-enhancements" if scenario in (QualifiedWorkerCase.UNDECIDED,
                                      QualifiedWorkerCase.UNDECIDED_DASHED_ROLE) else
                                  "cargo-liner-TEST-handler")
                        qualified = fixture.worker(prefix + "-" + bare)
                        twins = (QualifiedWorkerCase.CLOSED_CLASH, QualifiedWorkerCase.MISLEADING_LABEL, QualifiedWorkerCase.ACTIVE_CLASH,
                                 QualifiedWorkerCase.OPEN_CLASH, QualifiedWorkerCase.SHELL_CLASH,
                                 QualifiedWorkerCase.RETIRE_REFUSED)
                        bare_twins = [fixture.worker("review")] if scenario in twins else []
                        later = ([fixture.worker(prefix + "-impl")] if scenario is QualifiedWorkerCase.RETIRE_REFUSED else [])
                        if scenario is QualifiedWorkerCase.RETIRE_REFUSED:
                            live = session(qualified.current_session, qualified.name, os.getpid())
                            live["procStart"] = sessions.process_start(os.getpid()) or ""
                            write_text_atomic(sessions.sessions_dir() / f"{os.getpid()}.json", json.dumps(live))
                        dispatches: list[str] = []
                        if scenario is QualifiedWorkerCase.ACTIVE_CLASH:
                            dispatch_run = fixture.run_state()
                            prompt = fixture.root / "TEST-prompt.txt"
                            write_text_atomic(prompt, "Review the TEST change.")
                            dispatches.append(progress_history.begin_dispatch(dispatch_run, slot=qualified.name, phase="earlier", role="review",
                                worker_name=qualified.name, worker_id=qualified.id, launcher_command=["assign.sh"],
                                prompt=prompt, kind="review", lens=""))
                        recovery_cases = (QualifiedWorkerCase.PROCESS_UNKNOWN, QualifiedWorkerCase.TERMINAL_UNKNOWN)
                        shell_cases = (QualifiedWorkerCase.SHELL_NO_TWIN, *recovery_cases)
                        if scenario in (QualifiedWorkerCase.OPEN_CLASH, QualifiedWorkerCase.SHELL_CLASH, *shell_cases):
                            fixture.world.add(qualified, "w1:p9", live=scenario is QualifiedWorkerCase.OPEN_CLASH,
                                              workspace="w2" if owner_kind == "showrunner" and scenario in shell_cases else "w1",
                                              tab="w2:t2" if owner_kind == "showrunner" and scenario in shell_cases else "w1:t1")
                        if scenario is QualifiedWorkerCase.PROCESS_UNKNOWN:
                            fixture.world.unknown["w1:p9"] = "TEST process evidence unavailable"
                        if scenario is QualifiedWorkerCase.TERMINAL_UNKNOWN:
                            fixture.world.locations["w1:p9"]["terminal_id"] = ""
                        if scenario is QualifiedWorkerCase.MISLEADING_LABEL:
                            foreign = fixture_member("showrunner", name="foreign-native-owner")
                            fixture.world.add(foreign, "w1:foreign", label=qualified.name)
                        before = fixture.staff_file.read_bytes()
                        arguments = ["rename", str(owner.id), owner.name]
                        interruptions = (["before label", "after label"]
                                         if scenario is QualifiedWorkerCase.SHELL_NO_TWIN else [])
                        def retitle(pane: str, title: str, *, tab: bool = True) -> bool:
                            del tab
                            if pane == "w1:p9" and interruptions == ["before label", "after label"]:
                                del interruptions[0]
                                raise herdr_types.HerdrFailure("TEST interrupted before label")
                            changed = fixture.world.locations[pane]["label"] != title
                            fixture.world.locations[pane]["label"] = title
                            if pane == "w1:p9" and interruptions:
                                del interruptions[0]
                                raise herdr_types.HerdrFailure("TEST interrupted after label")
                            return changed
                        server_read, server_command = fixture.world.result, fixture.world.run
                        workspace_labels = {"w1": "unit", "w2": "other"}
                        def migration_read(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                            result = server_read(*arguments, deadline=deadline)
                            if arguments[:2] == ("workspace", "list"):
                                for space in cast(list[dict[str, object]], result["workspaces"]):
                                    space["label"] = workspace_labels[str(space["workspace_id"])]
                            return result
                        def migration_command(*arguments: str, deadline: float = math.inf) -> str:
                            if arguments[:2] == ("workspace", "rename"):
                                workspace_labels[arguments[2]] = arguments[3]
                            return server_command(*arguments, deadline=deadline)
                        with (mock.patch.object(fixture.world, "retitle", side_effect=retitle),
                              mock.patch.object(fixture.world, "result", side_effect=migration_read),
                              mock.patch.object(fixture.world, "run", side_effect=migration_command),
                              mock.patch.object(fixture.world, "save_layout"),
                              mock.patch.object(worker, "end", wraps=worker.end) as end):
                            if scenario is QualifiedWorkerCase.SHELL_NO_TWIN:
                                for point in ("before label", "after label"):
                                    interrupted = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                                             dict(os.environ), CHECKOUT)
                                    self.assertNotEqual(interrupted.returncode, 0, interrupted.stderr)
                                    self.assertIn("TEST interrupted " + point, interrupted.stderr)
                                    self.assertEqual(fixture.staff_file.read_bytes(), before)
                            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                                dict(os.environ), CHECKOUT)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            if scenario in recovery_cases:
                                self.assertEqual(fixture.staff_file.read_bytes(), before)
                                self.assertEqual(fixture.world.locations["w1:p9"]["label"], qualified.name)
                                reason = ("TEST process evidence unavailable" if scenario is QualifiedWorkerCase.PROCESS_UNKNOWN
                                          else "recovery terminal identity is missing or duplicated")
                                self.assertEqual([line for line in result.stderr.splitlines()
                                                  if line.startswith(qualified.name + " (")], [
                                    f"{qualified.name} ({qualified.id}): kept; {reason}"])
                                fixture.world.unknown.clear()
                                fixture.world.locations["w1:p9"]["terminal_id"] = "terminal-w1:p9"
                                result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                                    dict(os.environ), CHECKOUT)
                                self.assertEqual(result.returncode, 0, result.stderr)
                            unqualified = scenario in (QualifiedWorkerCase.UNDECIDED, QualifiedWorkerCase.UNDECIDED_DASHED_ROLE)
                            unchanged_count = len(bare_twins) + int(unqualified)
                            worker_names = "worker name" if unchanged_count == 1 else "worker names"
                            summary = (f"{unchanged_count} {worker_names} unchanged: no qualified prefix for {owner.name}\n"
                                       if unchanged_count else "")
                            self.assertTrue(result.stderr.endswith(summary), result.stderr)
                            migration_errors = result.stderr.removesuffix(summary) if summary else result.stderr
                            if scenario in (QualifiedWorkerCase.UNDECIDED, QualifiedWorkerCase.UNDECIDED_DASHED_ROLE):
                                self.assertEqual(fixture.staff_file.read_bytes(), before)
                                self.assertEqual(result.stderr, summary)
                            elif scenario is QualifiedWorkerCase.RETIRE_REFUSED:
                                self.assertEqual(staff.by_id(qualified.id), qualified)
                                self.assertEqual(staff.by_id(bare_twins[0].id), bare_twins[0])
                                self.assertEqual(staff.by_id(later[0].id), replace(later[0], name="impl"))
                                self.assertEqual(migration_errors.splitlines(), [
                                    f"{qualified.name} ({qualified.id}) and {bare_twins[0].name} ({bare_twins[0].id}): kept; "
                                    + f"{qualified.id}: native session is live (pid {os.getpid()}); stop it before removing its row"])
                                end.assert_called_once()
                            elif scenario in (QualifiedWorkerCase.CLOSED_CLASH, QualifiedWorkerCase.MISLEADING_LABEL):
                                self.assertEqual(staff.snapshot().find(kind="worker", parent=owner.id), bare_twins)
                                end.assert_called_once()
                                self.assertEqual(migration_errors, "")
                            elif scenario in (QualifiedWorkerCase.ACTIVE_CLASH, QualifiedWorkerCase.OPEN_CLASH,
                                              QualifiedWorkerCase.SHELL_CLASH):
                                self.assertEqual(fixture.staff_file.read_bytes(), before)
                                reason = (f"active dispatch {dispatches[0]}" if scenario is QualifiedWorkerCase.ACTIVE_CLASH else
                                          "the old pane is not closed")
                                twin = bare_twins[0]
                                self.assertEqual(migration_errors.splitlines(), [
                                    f"{qualified.name} ({qualified.id}) and {twin.name} ({twin.id}): kept; {reason}"])
                                end.assert_not_called()
                            else:
                                self.assertEqual(staff.by_id(qualified.id), replace(qualified, name=bare))
                                self.assertEqual(migration_errors, "")
                                if scenario in shell_cases:
                                    current = staff.by_id(qualified.id)
                                    assert current is not None
                                    self.assertEqual(fixture.world.locations["w1:p9"]["label"], owner.name + "-" + bare)
                                    observed = worker_panes.observe_worker(owner.id, current, staff.snapshot())
                                    self.assertIsInstance(observed, worker_panes.StoppedWorker)
                                    assert isinstance(observed, worker_panes.StoppedWorker)
                                    self.assertEqual(observed.pane, "w1:p9")
                            retained = fixture.staff_file.read_bytes()
                            panes = {pane: dict(value) for pane, value in fixture.world.locations.items()}
                            again = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                               dict(os.environ), CHECKOUT)
                            self.assertEqual(again.returncode, 0, again.stderr)
                            self.assertEqual(fixture.staff_file.read_bytes(), retained)
                            self.assertEqual(fixture.world.locations, panes)
                            remaining = staff.snapshot().find(kind="worker", parent=owner.id)
                            current = staff.by_id(qualified.id)
                            still_qualified = current is not None and current.name == qualified.name and not unqualified
                            unchanged_count = len(remaining) - int(still_qualified)
                            worker_names = "worker name" if unchanged_count == 1 else "worker names"
                            repeated_summary = (f"{unchanged_count} {worker_names} unchanged: no qualified prefix for {owner.name}\n"
                                                if unchanged_count else "")
                            self.assertEqual(again.stderr, migration_errors + repeated_summary)
                            self.assertEqual(again.stdout, "unchanged\n")
                            self.assertEqual(fixture.world.stops, [])
                            self.assertEqual(fixture.world.closed, [])
                    finally:
                        fixture.doCleanups()

    def test_owner_self_rename_summarizes_bare_and_foreign_worker_names(self) -> None:
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        for kind in ("unit", "showrunner"):
            with self.subTest(kind=kind):
                fixture = WorkerPaneTests()
                fixture.setUp()
                try:
                    owner = (staff.rename(fixture.parent.id, "TEST-style") if kind == "unit" else
                             fixture_member("showrunner", name="TEST-style", parent=fixture.parent.parent))
                    fixture.parent_id = owner.id
                    names = ("review", "review2", "style-ticket-1493", "held-check-3", "foreign-impl")
                    rows = [fixture.worker(name) for name in names]
                    qualified = fixture.worker("project-TEST-style-test")
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        changed = shutdown.rename_qualified_workers(owner)
                    self.assertTrue(changed)
                    self.assertEqual(errors.getvalue(), "5 worker names unchanged: no qualified prefix for TEST-style\n")
                    self.assertEqual(output.getvalue(), "")
                    self.assertEqual([staff.by_id(row.id) for row in rows], rows)
                    self.assertEqual(staff.by_id(qualified.id), replace(qualified, name="test"))
                    before = fixture.staff_file.read_bytes()
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        changed = shutdown.rename_qualified_workers(owner)
                    self.assertFalse(changed)
                    self.assertEqual(errors.getvalue(), "6 worker names unchanged: no qualified prefix for TEST-style\n")
                    self.assertEqual(output.getvalue(), "")
                    self.assertEqual(fixture.staff_file.read_bytes(), before)
                finally:
                    fixture.doCleanups()

    def test_owner_self_rename_does_not_use_process_scoped_former_names(self) -> None:
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        fixture = WorkerPaneTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        owner = staff.rename(fixture.parent.id, "TEST-widget")
        old_worker = fixture.worker("widget-enhancements-impl")
        live = session(str(owner.current_session), owner.name, os.getpid())
        live["formerNames"] = ["widget-enhancements"]
        live["procStart"] = sessions.process_start(os.getpid()) or ""
        path = sessions.sessions_dir() / f"{os.getpid()}.json"
        write_text_atomic(path, json.dumps(live))
        arguments = ["rename", str(owner.id), owner.name]
        for registered in (True, False):
            with self.subTest(registered=registered):
                if not registered:
                    path.unlink()
                before = fixture.staff_file.read_bytes()
                result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                    dict(os.environ), CHECKOUT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "1 worker name unchanged: no qualified prefix for TEST-widget\n")
                self.assertEqual(staff.by_id(old_worker.id), old_worker)
                self.assertEqual(fixture.staff_file.read_bytes(), before)

    def test_worker_id_rename_keeps_the_full_pane_label_and_shared_tab(self) -> None:

        owner = fixture_member("showrunner", name="TEST-owner")
        unit = fixture_member("unit", name="TEST-member", parent=owner.id)
        for kind in ("claude", "codex"):
            with self.subTest(kind=kind):
                backend = (staff.ClaudeBackend() if kind == "claude"
                           else staff.CodexBackend(self.root / "codex"))
                row = fixture_worker(f"TEST-{kind}-worker", unit.id, backend=backend)
                name = f"TEST-{kind}-renamed"
                displays = RenameDisplays(row, backend=kind)
                arguments = ["rename", str(row.id), name]
                with displays.installed():
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), CHECKOUT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(staff.by_id(row.id), replace(row, name=name))
                title = f"{unit.name}-{name}"
                self.assertEqual(displays.commands, [("pane", "rename", "probe-pane", title)])
                self.assertEqual((displays.pane, displays.tab, displays.workspace), (title, "previous", "previous"))

    def test_unavailable_worker_pane_keeps_the_staff_rename_and_reports_one_anomaly(self) -> None:

        owner = fixture_member("showrunner", name="TEST-owner")
        unit = fixture_member("unit", name="TEST-member", parent=owner.id)
        row = fixture_worker("TEST-worker", unit.id)
        arguments = ["rename", str(row.id), "TEST-renamed"]
        with mock.patch.object(herdr.Herdr, "retitle_row", side_effect=herdr_types.HerdrFailure("pane unavailable")):
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(row.id), replace(row, name="TEST-renamed"))
        self.assertEqual(result.stderr.splitlines(), ["anomaly: worker display: pane unavailable"])


@final
class NamedProfileRenameTests(StaffTestCase):
    prefix = "i1716-rename-2-"
    registry: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        PaneWorld().setup(self)
        self.registry = self.root / "conf" / "models.conf"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.registry),
                                                                      "MODELS_CONFIG_TIER_ONLY": "1"})))
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def invoke_rename(self, old: str, new: str) -> subprocess.CompletedProcess[str]:
        arguments = ["rename", old, new]
        return invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)

    def resolve_profiles(self, *members: staff.StaffRow) -> object:
        command = """
import json, sys
from scripts.lib import models_registry
from scripts.production import staff
from scripts.production.development_roles import base_kind

record = staff.snapshot()
configuration = models_registry.preview_snapshot()
profiles = []
for kind, identity in zip(sys.argv[1::2], sys.argv[2::2], strict=True):
    member = record.by_id(staff.StaffId(identity))
    assert member is not None and member.kind == kind
    owner = models_registry.resolve_profile_owner(base_kind(member.kind), identity, record)
    profile = models_registry.resolve_owned_profile(owner, configuration)
    profiles.append([profile.key, profile.triple.value(), profile.settings.service_tier])
print(json.dumps(profiles))
"""
        result = subprocess.run([sys.executable, "-c", command,
                                 *(value for member in members for value in (member.kind, member.id))],
                                cwd=CHECKOUT, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        return cast(object, json.loads(result.stdout))

    def test_showrunner_rename_keeps_encoded_profiles_and_namesakes(self) -> None:
        old, new, literal = (self.prefix + suffix for suffix in ("ops#1=on", "ops=2#on", "ops%231%3Don"))
        owner = fixture_member("showrunner", name=old)
        other = fixture_member("showrunner", name=literal)
        control = fixture_member("showrunner", name="control-old")
        unit_name, inherited_name = self.prefix + "duplicate", self.prefix + "inherited"
        child = fixture_member("unit", name=unit_name, parent=owner.id)
        inherited = fixture_member("unit", name=inherited_name, parent=owner.id)
        namesake = fixture_member("unit", name=unit_name, parent=other.id)
        old_key, new_key, literal_key = (self.prefix + suffix for suffix in
                                         ("ops%231%3Don", "ops%3D2%23on", "ops%25231%253Don"))
        source, destination = f"showrunner.{old_key}.model", f"showrunner.{new_key}.model"
        child_source, child_destination = f"unit.{old_key}/{unit_name}.model", f"unit.{new_key}/{unit_name}.model"
        neighbor = f"unit.{literal_key}/{unit_name}.model"
        _ = write_registry(self.registry, {"roles": {
            source: "claude:opus:high", f"showrunner.{literal_key}.model": "claude:haiku:low",
            child_source: "codex:gpt-test:xhigh", neighbor: "claude:sonnet:medium",
            "unit.model": "claude:sonnet:low", "showrunner.control-old.model": "claude:sonnet:high",
            f"unit.{old_key}/{unit_name}.service_tier": "fast",
        }})

        for previous, target in ((old, new), (control.name, "control-new")):
            result = self.invoke_rename(previous, target)
            self.assertEqual(result.returncode, 0, result.stderr)

        saved = self.registry.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith((source + "=", child_source + "=")) for line in saved))
        self.assertIn("showrunner.control-old.model=claude:sonnet:high", saved)
        self.assertFalse(any(line.startswith("showrunner.control-new.model=") for line in saved))
        self.assertEqual(staff.by_id(control.id), replace(control, name="control-new"))
        self.assertEqual(self.resolve_profiles(owner, child, inherited, other, namesake), [
            [destination, "claude:opus:high", ""], [child_destination, "codex:gpt-test:xhigh", "fast"],
            ["unit.model", "claude:sonnet:low", ""], [f"showrunner.{literal_key}.model", "claude:haiku:low", ""],
            [neighbor, "claude:sonnet:medium", ""],
        ])

    def test_unit_and_worker_rename_keep_their_profiles(self) -> None:
        owner = fixture_member("showrunner", name=self.prefix + "owner")
        unit = fixture_member("unit", name=self.prefix + "unit", parent=owner.id)
        namesake_owner = fixture_member("showrunner", name=self.prefix + "namesake-owner")
        namesake = fixture_member("unit", name=self.prefix + "shared-name", parent=namesake_owner.id)
        unique = fixture_member("unit", name=self.prefix + "unique-name", parent=owner.id)
        worker = fixture_worker(self.prefix + "worker", unit.id)
        worker = staff.set_worker_role(worker.id, staff.KnownWorkerRole("review"))
        control_parent = fixture_member("showrunner", name="control-parent")
        control = fixture_member("unit", name="control-old", parent=control_parent.id)
        unit_key, worker_key = f"unit.{unit.name}.model", f"worker.{worker.id}.model"
        unique_key, namesake_key = f"unit.{unique.name}.model", f"unit.{namesake_owner.name}/{namesake.name}.model"
        new_unit = self.prefix + "renamed-unit-member"
        _ = write_registry(self.registry, {"roles": {
            unit_key: "claude:opus:high", worker_key: "codex:gpt-test:medium", "unit.control-old.model": "claude:haiku:low",
            unique_key: "claude:opus:low", namesake_key: "claude:sonnet:medium",
        }})
        for row, target in ((unit, new_unit), (unique, namesake.name), (worker, self.prefix + "renamed-worker"),
                            (control, "control-new")):
            result = self.invoke_rename(row.id, target)
            self.assertEqual(result.returncode, 0, result.stderr)
        saved = self.registry.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith(unit_key + "=") for line in saved))
        self.assertFalse(any(line.startswith((unique_key + "=", f"unit.{namesake.name}.model=")) for line in saved))
        self.assertIn("unit.control-old.model=claude:haiku:low", saved)
        self.assertEqual(staff.by_id(control.id), replace(control, name="control-new", former_names=(control.name,)))
        self.assertEqual(self.resolve_profiles(unit, worker, unique, namesake), [
            [f"unit.{new_unit}.model", "claude:opus:high", ""], [worker_key, "codex:gpt-test:medium", ""],
            [f"unit.{owner.name}/{namesake.name}.model", "claude:opus:low", ""], [namesake_key, "claude:sonnet:medium", ""],
        ])

    def test_live_rename_to_a_test_name_skips_profile_receipts(self) -> None:
        runner = fixture_member("showrunner", name=self.prefix + "gate-owner")
        live_parent = fixture_member("showrunner", name="control-parent")
        live = fixture_member("unit", name="control-live", parent=live_parent.id)
        test = fixture_member("test_unit", name="gate-test-source", parent=runner.id)
        live_target, test_target = self.prefix + "from-live", "renamed-test-member"
        _ = write_registry(self.registry, {"roles": {
            f"unit.{live.name}.model": "claude:haiku:high", f"unit.{test.name}.model": "claude:opus:high",
        }})
        for member, target, queries in ((live, live_target, 0), (test, test_target, 1)):
            with (self.subTest(source=member.name),
                  mock.patch.object(staff, "pending_profile_rename", wraps=staff.pending_profile_rename) as pending):
                result = self.invoke_rename(member.id, target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(pending.call_count, queries)
        self.assertEqual(staff.by_id(live.id), replace(live, name=live_target, former_names=(live.name,)))
        self.assertIn(f"unit.{live.name}.model=claude:haiku:high", self.registry.read_text(encoding="utf-8"))
        self.assertEqual(self.resolve_profiles(test), [[f"unit.{test_target}.model", "claude:opus:high", ""]])

    def test_test_unit_rename_preserves_the_live_namesakes_bare_profile(self) -> None:
        live_parent = fixture_member("showrunner", name="live-rename-parent")
        test_parent = fixture_member("test_showrunner", name="test-rename-parent")
        live = fixture_member("unit", name="alpha", parent=live_parent.id)
        test = fixture_unit_saved_name(fixture_member("test_unit", name="test-alpha", parent=test_parent.id), live.name)
        bare_key = f"unit.{live.name}.model"
        test_key = f"unit.{test_parent.name}/{test.name}.model"
        _ = write_registry(self.registry, {"roles": {bare_key: "claude:haiku:high", test_key: "claude:opus:high"}})
        target = self.prefix + "renamed-alpha"
        target_key = f"unit.{test_parent.name}/{target}.model"

        result = self.invoke_rename(test.id, target)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(f"{test_key}=", self.registry.read_text())
        self.assertEqual(staff.by_id(live.id), live)
        self.assertEqual(staff.by_id(test.id), replace(test, name=target, former_names=(test.name,)))
        self.assertEqual(self.resolve_profiles(live, test), [
            [bare_key, "claude:haiku:high", ""], [target_key, "claude:opus:high", ""],
        ])

    def test_pending_live_renames_do_not_hold_unowned_test_unit_addresses(self) -> None:
        for changed in ("unit", "showrunner"):
            with self.subTest(changed=changed):
                live_parent = fixture_member("showrunner", name=f"live-{changed}")
                test_parent = fixture_member("test_showrunner", name=f"test-{changed}")
                name = f"alpha-for-{changed}-rename"
                old_name = "old" if changed == "unit" else name
                live = fixture_member("unit", name=old_name, parent=live_parent.id)
                test = fixture_unit_saved_name(
                    fixture_member("test_unit", name=f"test-alpha-{changed}", parent=test_parent.id), name)
                member, target = (live, name) if changed == "unit" else (live_parent, "renamed-live")
                parent_name = live_parent.name if changed == "unit" else target
                selector = f"{parent_name}/{name}"
                _ = self.registry.write_text("[roles]\nunit=claude:opus:high\n" +
                                             f"unit.{live_parent.name}/{old_name}=claude:sonnet:high\n")

                with (mock.patch.object(models_registry, "publish_profile_ownership",
                                        side_effect=OSError("interrupt profile publication")),
                      self.assertRaisesRegex(OSError, "interrupt profile publication")):
                    _ = staff.rename(member.id, target)

                self.assertIn(live.id, staff.pending_profile_owner((f"unit.{selector}.model",), staff.StaffId("")))
                record = staff.snapshot()
                with self.assertRaisesRegex(ValueError, "^no unit owns "):
                    _ = models_registry.resolve_profile_owner("unit", selector, record)
                owner = models_registry.resolve_profile_owner("unit", test.id, record)
                self.assertIsInstance(owner, models_registry.EnrolledProfileOwner)

    def test_rename_collision_keeps_the_original_profiles(self) -> None:
        old, new = self.prefix + "collision-source", self.prefix + "collision-target"
        owner = fixture_member("showrunner", name=old)
        control = fixture_member("showrunner", name="control-old")
        first_name, second_name = self.prefix + "first", self.prefix + "second"
        first = fixture_member("unit", name=first_name, parent=owner.id)
        second = fixture_member("unit", name=second_name, parent=owner.id)
        first_key, second_key = f"unit.{old}/{first_name}.model", f"unit.{old}/{second_name}.model"
        _ = write_registry(self.registry, {"roles": {
            f"showrunner.{old}.model": "claude:opus:high", first_key: "claude:sonnet:high",
            second_key: "claude:opus:low", f"unit.{new}/{second_name}.model": "claude:opus:low",
            "showrunner.control-old.model": "claude:sonnet:high", "showrunner.control-new.model": "claude:haiku:low",
        }})
        before = self.registry.read_bytes()
        result = self.invoke_rename(old, new)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"unit.{new}/{second_name}.model", result.stderr)
        self.assertEqual(staff.by_id(owner.id), owner)
        self.assertEqual(self.resolve_profiles(owner, first, second), [
            [f"showrunner.{old}.model", "claude:opus:high", ""], [first_key, "claude:sonnet:high", ""],
            [second_key, "claude:opus:low", ""],
        ])
        result = self.invoke_rename(control.name, "control-new")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(control.id), replace(control, name="control-new"))
        self.assertEqual(self.registry.read_bytes(), before)

    def test_showrunner_rename_recovers_the_profile_and_log_after_a_staff_write_failure(self) -> None:
        _ = write_shutdown_fixture_setting(self.registry.parent / "machines.conf")
        checkout = self.root / "checkout"
        checkout.mkdir()
        _ = subprocess.run(["git", "init", "-q"], cwd=checkout, check=True, timeout=TEST_HANG_GUARD_SECS)
        document, log = checkout / "plan.md", checkout / "existing.log"
        write_text_atomic(document, "# Test plan\n")
        write_text_atomic(log, "Keep the log entry.\n")
        old, new = "test-log-source", "test-log-target"
        owner = fixture_member("test_showrunner", name=old, doc=staff.LiveDoc("natedev", document),
                               showrunner_log=staff.ShowrunnerLog(Path(log.name)))
        owner = staff.publish_owner(owner, owner.current_session, "claude", "natedev",
                                    started_at=datetime.now(timezone.utc))
        control = fixture_member("showrunner", name="control-old")
        _ = write_registry(self.registry, {"roles": {
            f"showrunner.{old}.model": "claude:opus:high", "showrunner.control-old.model": "claude:haiku:low",
        }})
        review_lists, review_links = self.root / "review-lists", self.root / "review-links"
        review_lists.mkdir()
        review_links.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CHANGE_REVIEW_DIR": str(review_lists), "REVIEW_LINKS_ROOT": str(review_links),
            "SCRATCH_HOLDS": str(self.root / "holds.json"), "NEXT_STATE_DIR": str(self.root / "next"),
        })))
        review_lists_before = {}
        for name in (old, control.name):
            path = change_review.list_file(name)
            content = change_review.skeleton(path, document, change_review.today())
            write_text_atomic(path, content)
            review_lists_before[path] = content
        real_write = atomic_file.write_text_atomic
        publish = models_registry.publish_profile_ownership

        def publish_without_rename_locks(*arguments: object, **options: object) -> str:
            for folder in (checkout, review_lists):
                descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(descriptor)
            with (review_links / ".review-link-delivery.lock").open("a") as delivery:
                fcntl.flock(delivery, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return cast(Callable[..., str], publish)(*arguments, **options)

        def fail_staff_write(path: Path, contents: str, **options: object) -> None:
            if path == self.staff_file:
                raise OSError("interrupted the staff publication")
            cast(Callable[..., None], real_write)(path, contents, **options)

        with (mock.patch.object(atomic_file, "write_text_atomic", side_effect=fail_staff_write),
              mock.patch.object(models_registry, "publish_profile_ownership", side_effect=publish_without_rename_locks)
              as publication):
            result = self.invoke_rename(old, new)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("interrupted the staff publication", result.stderr)
        publication.assert_called_once()
        self.assertEqual(staff.by_id(owner.id), owner)
        self.assertIn(f"showrunner.{new}.model=claude:opus:high", self.registry.read_text(encoding="utf-8"))
        self.assertEqual({path: path.read_text() for path in review_lists.glob("*.md")}, review_lists_before)
        session = staff.native_id(fixture_runtime_id(self.prefix + "resumed-showrunner"))
        home = self.root / "claude-home"
        opening = stop_resume.code_mode_opening(owner, staff.snapshot(), checkout, home,
                                                code_mode.CodeModeSwitch(home / "old.jsonl"))
        _ = opening.before_prompt(herdr.SessionTranscript(home, session))
        resumed = staff.by_id(owner.id)
        assert resumed is not None and isinstance(owner.ownership, staff.RecordedOwnership)
        self.assertEqual(resumed.current_session, session)
        self.assertEqual(resumed.ownership, staff.RecordedOwnership(owner.ownership.generation + 1, "claude", "natedev"))
        with mock.patch.object(change_review, "rename_list", side_effect=OSError("interrupted the review rename")):
            interrupted = self.invoke_rename(old, new)
        self.assertNotEqual(interrupted.returncode, 0, interrupted.stdout)
        self.assertIn("interrupted the review rename", interrupted.stderr)
        self.assertIsNone(staff.pending_profile_rename(owner.id, new))
        self.assertEqual(change_review.list_file(old).read_text(), review_lists_before[change_review.list_file(old)])
        result = self.invoke_rename(owner.id, new)
        self.assertEqual(result.returncode, 0, result.stderr)
        renamed = staff.by_id(owner.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.current_session, renamed.ownership, renamed.home),
                         (new, session, resumed.ownership, staff.SessionHome(home)))
        for previous, target in ((old, new), (control.name, "control-new")):
            result = self.invoke_rename(previous, target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(change_review.list_file(previous).exists())
            self.assertIn(f"showrunner: {target}\n", change_review.list_file(target).read_text())
        self.assertFalse(log.exists())
        self.assertEqual((checkout / f"{new}-log.log").read_text(encoding="utf-8"), "Keep the log entry.\n")
        self.assertEqual(staff.by_id(control.id), replace(control, name="control-new"))
        self.assertIn("showrunner.control-old.model=claude:haiku:low", self.registry.read_text(encoding="utf-8"))
        self.assertEqual(self.resolve_profiles(owner), [[f"showrunner.{new}.model", "claude:opus:high", ""]])

    def test_producer_rename_recovers_after_the_staff_write(self) -> None:
        _ = write_shutdown_fixture_setting(self.registry.parent / "machines.conf")
        _ = self.enterContext(mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])))
        _ = self.enterContext(mock.patch.object(herdr, "live_sessions", return_value=[]))
        members = [fixture_member("test_producer", name="test-producer-" + selector)
                   for selector in ("id", "name")]
        control = fixture_member("producer", name="control-producer")
        profile = "claude:opus:high"
        _ = write_registry(self.registry, {"roles": {f"producer.{row.name}.model": profile for row in (*members, control)}})
        record_stage = staff.record_profile_stage

        def interrupt_completion(identity: str, stage: staff.ProfilePublished | staff.ProfileComplete
                                 | staff.ProfileRejected) -> None:
            if isinstance(stage, staff.ProfileComplete):
                raise OSError("interrupted profile completion")
            record_stage(identity, stage)

        for member, retry in zip(members, (members[0].id, members[1].name), strict=True):
            with self.subTest(retry=retry):
                target = self.prefix + member.name + "-new"
                with mock.patch.object(staff, "record_profile_stage", side_effect=interrupt_completion):
                    failed = self.invoke_rename(member.id, target)
                self.assertNotEqual(failed.returncode, 0, failed.stdout)
                self.assertIn("interrupted profile completion", failed.stderr)
                self.assertEqual(staff.by_id(member.id), replace(member, name=target))
                self.assertEqual(staff.pending_profile_rename(member.id, target), member)
                self.assertTrue(producer_lifecycle.pending_rename(member.id))

                result = self.invoke_rename(retry, target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(staff.pending_profile_rename(member.id, target))
                self.assertFalse(producer_lifecycle.pending_rename(member.id))
                self.assertNotIn(f"producer.{member.name}.model={profile}", self.registry.read_text().splitlines())
                self.assertEqual(self.resolve_profiles(member), [[f"producer.{target}.model", profile, ""]])

        control_target = self.prefix + "from-control-producer"
        with mock.patch.object(staff, "recover_profile_rename", wraps=staff.recover_profile_rename) as recover:
            with mock.patch.object(shutdown, "rename_repair_displays", side_effect=OSError("interrupted display repair")):
                failed = self.invoke_rename(control.id, control_target)
            self.assertNotEqual(failed.returncode, 0, failed.stdout)
            self.assertIn("interrupted display repair", failed.stderr)
            result = self.invoke_rename(control.id, control_target)
        recover.assert_not_called()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(control.id), replace(control, name=control_target))
        self.assertIn(f"producer.{control.name}.model={profile}", self.registry.read_text().splitlines())

    def test_refused_producer_rename_keeps_the_original_profile(self) -> None:
        producer = fixture_member("producer", name=self.prefix + "producer")
        taken = fixture_member("showrunner", name=self.prefix + "taken")
        control = fixture_member("producer", name="morty")
        key = f"producer.{producer.name}.model"
        _ = write_registry(self.registry, {"roles": {key: "claude:opus:high", "producer.morty.model": "claude:opus:low"}})
        before = self.registry.read_bytes()
        for row, target, reason in ((producer, taken.name, "another staff row"),
                                    (control, "control-new", "keep the List producer")):
            with self.subTest(owner=row.name):
                result = self.invoke_rename(row.name, target)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(reason, result.stderr)
                self.assertEqual(staff.by_id(row.id), row)
                self.assertEqual(self.registry.read_bytes(), before)


@final
class ProductionRenameTests(support.ProductionRenameFixture):
    renamed_log = staff.ShowrunnerLog(Path(f"{NEW}-log.log"))
    @override
    def setUp(self) -> None:
        super().setUp()
        git_environment = shared_fixture_git_environment(self.root.parent)
        self.env.update({key: value for key, value in git_environment.items() if key.startswith("GIT_")})
        with mock.patch.dict(os.environ, self.env, clear=True):
            _ = production_admission.capture_rollout_inventory([self.production_row().id])

    def test_same_name_repairs_a_log_named_for_another_showrunner(self) -> None:
        row = self.production_row()
        assert isinstance(row.showrunner_log, staff.ShowrunnerLog)
        folder_path = row.showrunner_log.path
        for filename, expected in (("natedev-log.md", f"{row.name}-log.md"), ("handoff.md", "handoff.md")):
            with self.subTest(filename=filename):
                stale = staff.ShowrunnerLog(folder_path.with_name(filename))
                row = staff.rename(row.id, row.name, showrunner_log=stale)
                log = read_production(row).log
                write_text_atomic(log, "Keep this log entry.\n")
                result = self.run_command(row.name, row.name)
                self.assert_success(result)
                repaired = staff.ShowrunnerLog(folder_path.with_name(expected))
                self.assertEqual(staff.by_id(row.id), replace(row, showrunner_log=repaired))
                self.assertEqual(read_production(row.id).log.read_text(), "Keep this log entry.\n")
                self.assertEqual(log.exists(), filename == expected)
                row = staff.by_id(row.id) or row

    def test_same_name_keeps_a_pane_with_another_native_session(self) -> None:
        row = self.production_row()
        displays = support.RenameDisplays(row)
        other = herdr.NativeAgentProcess(herdr.EnvironmentThread(fixture_runtime_id("another-live-session")), "probe-generation", {})
        with (displays.installed(), mock.patch.object(herdr, "native_process", return_value=other)):
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual(displays.commands, [])
        self.assertEqual((displays.pane, displays.tab, displays.workspace), ("previous",) * 3)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("anomaly:", result.stderr)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_reports_an_unavailable_display_and_succeeds(self) -> None:
        row = self.production_row()
        displays = support.RenameDisplays(row)
        with (displays.installed(), mock.patch.object(herdr.Herdr, "panes",
                side_effect=herdr_types.HerdrFailure("display unavailable"))):
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual(result.stderr.strip(), "anomaly: set_displays: display unavailable")
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_displays_without_an_update_timer(self) -> None:
        row = self.production_row()
        (self.notifier / f"showrunner-{row.name}" / "conf").unlink()
        displays = support.RenameDisplays(row)
        with displays.installed():
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual((displays.pane, displays.tab, displays.workspace), (row.name,) * 3)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_the_current_session_and_keeps_an_old_session(self) -> None:
        row = self.production_row()
        current = staff.native_id(fixture_runtime_id("showrunner-session-after-clear"))
        row = staff.update_current_session(row.current_session, current)
        record = sessions.SessionRecord(sessionId=current, name="previous", pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        path = self.root / "state/sessions/998041.json"
        old_path = self.root / "state/sessions/998042.json"
        self.write(path, json.dumps(record))
        self.write(old_path, json.dumps({**record, "sessionId": row.id, "pid": 998042}))
        before = old_path.read_bytes(), old_path.stat().st_mtime_ns
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = row.name
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            self.assert_success(self.run_command(row.name, row.name))
            self.assertEqual(json.loads(path.read_text())["name"], row.name)
            settled = path.read_bytes(), path.stat().st_mtime_ns
            rerun = self.run_command(row.name, row.name)
        self.assert_success(rerun)
        self.assertEqual(rerun.stdout.strip(), "unchanged")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), settled)
        self.assertEqual((old_path.read_bytes(), old_path.stat().st_mtime_ns), before)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_each_display_and_keeps_the_current_row(self) -> None:
        row = self.production_row()
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("showrunner-after-clear")))
        for field in ("pane", "tab", "workspace"):
            with self.subTest(field=field):
                displays = support.RenameDisplays(row)
                displays.pane = displays.tab = displays.workspace = row.name
                setattr(displays, field, "previous")
                before = self.snapshot()
                with displays.installed():
                    result = self.run_command(row.name, row.name)
                    self.assert_success(result)
                    self.assertNotIn("unchanged", result.stdout)
                    self.assertEqual((displays.pane, displays.tab, displays.workspace), (row.name,) * 3)
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(self.snapshot(), before)
                    commands = list(displays.commands)
                    rerun = self.run_command(row.name, row.name)
                self.assert_success(rerun)
                self.assertEqual(rerun.stdout.strip(), "unchanged")
                self.assertEqual(displays.commands, commands)
                self.assertEqual(self.snapshot(), before)

    def test_document_rename_updates_a_wrapped_location_without_reactivating_its_row(self) -> None:
        row = self.production_row()
        _ = staff.set_doc(row.id, staff.WrappedDoc("natedev", self.doc))
        self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
        retained = staff.by_id(row.id)
        assert retained is not None
        self.assertEqual((retained.id, retained.name, retained.parent, retained.doc),
                         (row.id, NEW, row.parent, staff.WrappedDoc("natedev", self.new_doc)))
        before = self.snapshot()
        self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.snapshot(), before)

    def test_enrolled_document_rename_recovers_on_the_same_staff_id(self) -> None:
        with saved_fixture(self.root) as restore:
            for form in ("new", "migrated"):
                for stage in ("complete", "before staff", "after staff"):
                    with self.subTest(form=form, stage=stage):
                        restore()
                        with mock.patch.dict(os.environ, self.env, clear=True):
                            self.check_admitted_document_rename(form, stage)

    def test_retry_after_doc_move_updates_the_live_doc_on_the_same_staff_id(self) -> None:
        cases = tuple(("legacy", stage) for stage in ("complete", "before staff", "after staff",
                                                      "before move", "atomic source save", "interrupted capture"))
        with saved_fixture(self.root) as restore:
            for form, stage in (*cases, ("legacy alias", "after staff")):
                with self.subTest(form=form, stage=stage):
                    restore()
                    with mock.patch.dict(os.environ, self.env, clear=True):
                        self.check_admitted_document_rename(form, stage)
            for legacy, collision in ((False, ""), (True, ""),
                                      (False, "source tracked"), (False, "source removed")):
                with self.subTest(legacy=legacy, collision=collision):
                    restore()
                    if collision:
                        self.write(self.new_doc, "An unrelated production document.\n")
                        _ = self.git("add", "--", str(self.new_doc))
                        _ = self.git("commit", "-m", "Keep a separate document")
                        self.doc.unlink()
                        if collision == "source removed":
                            _ = self.git("rm", "--cached", "--", str(self.doc))
                        before = self.snapshot()
                        refused = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW)
                        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                        self.assertIn("destination already exists", refused.stderr)
                        self.assertEqual(self.snapshot(), before)
                        continue
                    legacy_files: dict[Path, bytes] = {}
                    if legacy:
                        owner = self.production_row()
                        for name in ("rename.json", "rename_unit.json"):
                            path = self.state / owner.id / name
                            self.write(path, '{"done": false, "step": 7, "old": "obsolete"}\n')
                            legacy_files[path] = path.read_bytes()
                    row = self.production_row()
                    _ = staff.set_doc(row.id, staff.LiveDoc("natedev", self.doc))
                    with mock.patch.object(staff, "set_doc", side_effect=OSError("stopped after doc move")):
                        interrupted = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW)
                    self.assertIn("anomaly: document_move: stopped after doc move", interrupted.stderr)
                    self.assertFalse(self.doc.exists())
                    self.assertTrue(self.new_doc.is_file())
                    retained = staff.by_id(row.id)
                    assert retained is not None
                    self.assertEqual(retained.doc, staff.LiveDoc("natedev", self.doc))
                    self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    renamed = staff.by_id(row.id)
                    assert renamed is not None
                    self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))
                    before = self.snapshot()
                    self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual({path: path.read_bytes() for path in legacy_files}, legacy_files)

    def check_admitted_document_rename(self, form: str, stage: str) -> None:
        owner = self.production_row()
        legacy = self.doc
        source, destination = legacy, self.new_doc
        machine = remote.local_machine()
        folder = production_admission.admission_folder()
        receipt = folder / f"{owner.id}.json"
        inventory = folder / "rollout-inventory.json"
        if form in ("new", "legacy alias") or stage == "interrupted capture":
            receipt.unlink()
            inventory.unlink()
        if form == "legacy alias":
            alias = source.parent / "alias" / ".." / source.name
            (source.parent / "alias").mkdir()
            owner = staff.set_doc(owner.id, staff.LiveDoc(machine, alias))
            form = "legacy"
        frozen = b""
        if stage == "interrupted capture":
            def stop_capture(path: Path, content: str) -> bool:
                if path == receipt:
                    raise OSError("Stopped before publishing the receipt")
                return atomic_file.create_text_atomic(path, content)

            with (mock.patch.object(production_admission, "create_text_atomic", side_effect=stop_capture),
                  self.assertRaisesRegex(OSError, "Stopped before publishing the receipt")):
                _ = production_admission.capture_rollout_inventory([owner.id])
            self.assertTrue(inventory.is_file())
            self.assertFalse(receipt.exists())
            self.check_rename_refuses_without_receipt(owner, destination)
            return
        if form in ("legacy", "migrated"):
            inventory = production_admission.capture_rollout_inventory([owner.id])
            frozen = inventory.read_bytes()
        if form != "legacy":
            _ = self.git("switch", "-c", "main")
            integration = self.root / "integration"
            _ = self.git("worktree", "add", str(integration), OLD)
            source = legacy.with_name("old-production-live.md")
            destination = self.new_doc.with_name("new-production-live.md")
            log = self.checkout / "production.log"
            self.write(log, "Fixture LOG.\n")
            excludes = self.checkout / ".git/info/exclude"
            with excludes.open("a", encoding="utf-8") as output:
                for path in (source, log):
                    _ = output.write(f"\n/{path.relative_to(self.checkout).as_posix()}\n")
            self.write(source, legacy.read_text()
                       + f"- **Repository:** `{self.checkout}`\n"
                       + f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")
            if form == "migrated":
                production_admission.record_verified_move(read_production(owner), source)
            owner = staff.set_doc(owner.id, staff.LiveDoc(machine, source))
            if form == "new":
                production_admission.require_admission(read_production(owner))

        binding = staff.LiveDoc(machine, destination)
        rename = (OLD, NEW, "--to-doc", str(destination), "--to-branch", OLD)
        if stage in ("before move", "atomic source save"):
            prepare = production_admission.prepare_document_rebind

            def stop_before_move(row: staff.StaffRow, target: production_admission.DocumentBinding) -> None:
                prepare(row, target)
                raise OSError("Stopped before moving the document")

            with mock.patch.object(production_admission, "prepare_document_rebind", side_effect=stop_before_move):
                interrupted = self.run_command(*rename)
            self.assertIn("Stopped before moving the document", interrupted.stderr)
            self.assertTrue(source.is_file())
            self.assertFalse(destination.exists())
            self.assertIn('"pending"', receipt.read_text())
            if stage == "atomic source save":
                write_text_atomic(source, source.read_text() + "\nAn edit before the rename.\n")
        elif stage != "complete":
            set_doc = staff.set_doc

            def interrupt(identity: staff.StaffId, doc: staff.LiveDoc, *, expected: staff.LiveDoc) -> staff.StaffRow:
                self.assertIn('"pending"', receipt.read_text())
                if stage == "after staff":
                    _ = set_doc(identity, doc, expected=expected)
                raise OSError("Stopped during document publication")

            with mock.patch.object(staff, "set_doc", side_effect=interrupt):
                interrupted = self.run_command(*rename)
            self.assertIn("Stopped during document publication", interrupted.stderr)
            self.assertFalse(source.exists())
            self.assertTrue(destination.is_file())
            current = staff.by_id(owner.id)
            assert current is not None
            self.assertEqual(current.doc, binding if stage == "after staff" else owner.doc)

        content = (source if source.exists() else destination).read_bytes()
        result = self.run_command(*rename)
        self.assert_success(result)
        self.assertNotIn("anomaly: document_move", result.stderr)
        renamed = staff.by_id(owner.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, binding)
        self.assertNotIn('"pending"', receipt.read_text())
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), content)
        self.check_renamed_document_admission(renamed)

        if form in ("legacy", "migrated"):
            self.assertEqual(production_admission.capture_rollout_inventory([owner.id]).read_bytes(), frozen)
        if form == "migrated":
            rolled_back = staff.set_doc(owner.id, staff.LiveDoc(machine, legacy))
            production_admission.require_admission(read_production(rolled_back))
            _ = staff.set_doc(owner.id, binding)
        unrelated = self.checkout / "docs/plans/unrelated.md"
        self.write(unrelated, self.production_doc())
        for rejected in (staff.LiveDoc(machine, unrelated),
                         staff.LiveDoc(remote.other_machine(), destination)):
            with self.assertRaisesRegex(staff.StaffRefused, "requires a prepared move"):
                _ = staff.set_doc(owner.id, rejected)
            self.assertEqual(staff.by_id(owner.id), renamed)
        uncaptured = fixture_member("showrunner", name="uncaptured", doc=staff.LiveDoc(machine, unrelated))
        # After the inventory capture, a document with no receipt is a new production.
        captured = form in ("legacy", "migrated")
        refusal = "new productions require Merge checkout" if captured else f"no admission receipt.+--staff-id {uncaptured.id}"
        with self.assertRaisesRegex(Refusal, refusal):
            production_admission.require_admission(read_production(uncaptured))

    def check_rename_refuses_without_receipt(self, owner: staff.StaffRow, destination: Path) -> None:
        document = self.doc.read_bytes()
        index = (self.git("ls-files", "--stage"), self.git("rev-parse", "HEAD"))
        refused = self.run_command(OLD, NEW, "--to-doc", str(destination), "--to-branch", NEW)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("requires an admission receipt", refused.stderr)
        current = staff.by_id(owner.id)
        assert current is not None
        self.assertEqual(current, owner)
        binding = staff.LiveDoc(remote.local_machine(), destination)
        with self.assertRaisesRegex(staff.StaffRefused, "requires an admission receipt"):
            production_admission.prepare_document_rebind(current, binding)
        with self.assertRaisesRegex(staff.StaffRefused, "requires an admission receipt"):
            _ = production_admission.complete_document_rebind(current, binding)
        self.assertEqual(self.doc.read_bytes(), document)
        self.assertFalse(destination.exists())
        self.assertEqual((self.git("ls-files", "--stage"), self.git("rev-parse", "HEAD")), index)

    def check_renamed_document_admission(self, owner: staff.StaffRow) -> None:
        production = read_production(owner)
        lines = production.doc.read_text().splitlines()
        with mock.patch.object(production_lifecycle, "checkout_ready", side_effect=RuntimeError("Admission passed")):
            for operation in ("load", "open"):
                with self.subTest(operation=operation), self.assertRaisesRegex(RuntimeError, "Admission passed"):
                    if operation == "load":
                        production_lifecycle.load(production, lines, False, None)
                    else:
                        production_lifecycle.open_production(production, lines)
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": owner.current_session}),
              mock.patch.object(agents_log, "append"),
              mock.patch.object(update_registration, "resolve_production_paths", side_effect=RuntimeError("Admission passed")),
              self.assertRaisesRegex(RuntimeError, "Admission passed")):
            update_registration.register(production)

    def production_row(self) -> staff.StaffRow:
        return next(row for row in staff.find(kind="showrunner") if row.name == OLD)

    def test_bare_showrunner_name_renames_the_showrunner_and_keeps_its_id(self) -> None:
        row = self.production_row()
        row = staff.rename(row.id, "old-pr")
        _ = self.git("branch", "-m", "old-provision")
        log = read_production(row).log
        write_text_atomic(log, "Keep this log entry.\n")
        result = self.run_command("old-pr", NEW)
        self.assert_success(result)
        self.assertNotIn("Suggested", result.stdout)
        self.assertEqual(staff.by_id(row.id), replace(row, name=NEW, showrunner_log=self.renamed_log))
        self.assertFalse(log.exists())
        self.assertEqual(read_production(row.id).log.read_text(), "Keep this log entry.\n")
        self.assertTrue(self.doc.is_file())
        self.assertFalse(self.new_doc.exists())
        self.assertEqual(self.git("branch", "--show-current"), "old-provision")

    def test_showrunner_rename_suggests_a_document_and_branch_before_writes(self) -> None:
        row = self.production_row()
        before = self.file_versions()
        result = self.run_rename()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        document, branch, command = result.stdout.splitlines()
        self.assertEqual(document, f"Suggested document {self.new_doc}")
        self.assertEqual(branch, f"Suggested branch {NEW}")
        self.assertEqual(shlex.split(command), ["agents", "rename", OLD, NEW, "--to-doc", str(self.new_doc),
                                                "--to-branch", NEW])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.file_versions(), before)

        self.assert_success(self.run_command(*shlex.split(command)[2:]))
        self.assertEqual(staff.by_id(row.id), replace(row, name=NEW, showrunner_log=self.renamed_log,
                                                    doc=replace(row.doc, path=self.new_doc)))
        self.assertFalse(self.doc.exists())
        self.assertTrue(self.new_doc.is_file())
        self.assertEqual(self.git("branch", "--show-current"), NEW)
        self.assertEqual(self.git("branch", "--list", OLD), "")

    def test_showrunner_rename_suggests_the_live_integration_branch(self) -> None:
        _ = self.git("switch", "-c", "main")
        integration = self.root / "integration"
        branch = "merge-notes_notes.noteshare"
        _ = self.git("worktree", "add", "-b", branch, str(integration))
        source = self.doc.with_name("shared production-live.md")
        self.write(source, self.production_doc() + f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")
        row = fixture_member("showrunner", name="notes", doc=staff.LiveDoc(remote.local_machine(), source))
        before = self.file_versions()

        result = self.run_command(str(row.id), NEW)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        document, branch_line, command = result.stdout.splitlines()
        self.assertEqual(document, f"Suggested document {source}")
        self.assertEqual(branch_line, "Suggested branch merge-new_new.noteshare")
        self.assertEqual(shlex.split(command), ["agents", "rename", row.id, NEW, "--to-doc", str(source),
                                                "--to-branch", "merge-new_new.noteshare"])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.file_versions(), before)

    def test_showrunner_rename_carries_the_list_and_its_next_number(self) -> None:
        self.check_review_list_rename("move")

    def test_showrunner_rename_joins_two_review_lists(self) -> None:
        self.check_review_list_rename("join")

    def test_showrunner_rename_without_a_review_list_keeps_the_folder_empty(self) -> None:
        self.check_review_list_rename("absent")

    def check_review_list_rename(self, action: str) -> None:
        folder = self.root / "change-review"
        folder.mkdir()
        environment = {"CHANGE_REVIEW_DIR": str(folder), "REVIEW_LINKS_ROOT": str(self.root / "review-links"),
                       "NEXT_STATE_DIR": str(self.root / "next"), "SCRATCH_HOLDS": str(self.root / "holds.json")}
        with mock.patch.dict(os.environ, {**self.env, **environment}, clear=True):
            source = change_review.list_file(OLD)
            target = change_review.list_file(NEW)
            before = change_review.skeleton(source, self.doc, change_review.today()).replace(
                "\n\n## Reviewed", "\n| C20 | Kept change | 2026-11-01 | Read it |\n\n## Reviewed")
            if action != "absent":
                _ = source.write_text(before)
            if action == "join":
                _ = target.write_text(change_review.skeleton(target, self.doc, change_review.today()).replace(
                    "\n\n## Reviewed", "\n| C1 | Joined change | 2026-11-01 | Read it |\n\n## Reviewed"))
            _ = self.doc.write_text(self.doc.read_text() + f"\n- **Change review:** `{source}`\n")
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", OLD,
                                                 **environment))
            self.assertFalse(source.exists())
            if action == "absent":
                self.assertEqual(list(folder.iterdir()), [])
                return
            content = target.read_text()
            self.assertIn(f"showrunner: {NEW}\n", content)
            self.assertIn(f"# {NEW} showrunner: changes to review\n", content)
            self.assertIn("| C20 | Kept change |", content)
            recovered = list(folder.glob(source.name + ".backup-*"))
            if action == "join":
                self.assertIn("| C1 | Joined change |", content)
                self.assertEqual([path.read_text() for path in recovered], [before])
            else:
                self.assertEqual(recovered, [])
            record = staff.snapshot()
            self.assertEqual(change_review.list_path(self.doc, record=record), target)
            rows = change_review.append_rows(target, pictured_changes([change_review.Visible("Next", "Read", "See")]),
                                             change_review.today(), "", self.doc, record=record)
            self.assertEqual([change_review.row_id(row) for row in rows], ["C21"])

    def test_taken_staff_name_refuses_before_sources_change(self) -> None:
        _ = fixture_member("showrunner", name=NEW)
        before = self.snapshot()
        failed = self.run_rename()
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertIn("StaffRefused", failed.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_missing_staff_member_refuses_before_sources_change(self) -> None:
        row = self.production_row()
        self.forget_rows(row.id, *(unit.id for unit in staff.snapshot().find(kind="unit", parent=row.id)))
        before = self.snapshot()
        failed = self.run_rename()
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_document_move_reruns_after_git_move_loses_its_index_update(self) -> None:
        row = self.production_row()
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        self.assertFalse(self.doc.exists())
        self.assertTrue(self.new_doc.exists())
        self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
        production_docs = [path for path in self.git("ls-files").splitlines()
                           if path.endswith("-production.md")]
        self.assertEqual(production_docs, ["docs/plans/new-production.md"])
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))

    def test_document_move_recovery_keeps_partial_staging(self) -> None:
        source = self.doc.relative_to(self.checkout).as_posix()
        destination = self.new_doc.relative_to(self.checkout).as_posix()
        staged = self.doc.read_bytes() + b"\nThe staged document edit.\n"
        working = staged + b"\nThe unstaged document edit.\n"
        _ = self.doc.write_bytes(staged)
        _ = self.git("add", "--", source)
        staged_blob = self.git("rev-parse", f":{source}")
        _ = self.doc.write_bytes(working)

        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assertEqual(self.git("rev-parse", f":{source}"), staged_blob)

        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.git("rev-parse", f":{destination}"), staged_blob)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assertEqual(self.git("ls-files", "--", source), "")

    def test_document_move_reruns_after_the_index_source_is_removed(self) -> None:
        row = self.production_row()
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        git = unit_move.git

        def interrupted(checkout: Path, *arguments: str) -> str:
            result = git(checkout, *arguments)
            if arguments[0] == "rm":
                raise OSError("stopped after index removal")
            return result

        with mock.patch.object(unit_move, "git", side_effect=interrupted):
            interrupted_move = self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertIn("stopped after index removal", interrupted_move.stderr)
        self.assertEqual(self.git("ls-files", "--", "docs/plans/old-production.md", "docs/plans/new-production.md"),
                         "docs/plans/new-production.md")
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.git("ls-files", "--", "docs/plans/old-production.md", "docs/plans/new-production.md"),
                         "docs/plans/new-production.md")
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))
        before = self.file_versions()
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.file_versions(), before)

    def test_document_move_keeps_the_blob_indexed_before_source_removal(self) -> None:
        source = self.doc.relative_to(self.checkout).as_posix()
        destination = self.new_doc.relative_to(self.checkout).as_posix()
        staged = self.doc.read_bytes() + b"\nThe staged document edit.\n"
        working = staged + b"\nThe unstaged document edit.\n"
        _ = self.doc.write_bytes(staged)
        self.doc.chmod(0o755)
        _ = self.git("add", "--", source)
        source_entry = self.git("ls-files", "-s", "--", source).split()[:3]
        _ = self.doc.write_bytes(working)
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        git = unit_move.git

        def interrupted(checkout: Path, *arguments: str) -> str:
            if arguments[0] == "rm":
                raise OSError("stopped before source index removal")
            return git(checkout, *arguments)

        with mock.patch.object(unit_move, "git", side_effect=interrupted):
            interrupted_move = self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertIn("stopped before source index removal", interrupted_move.stderr)
        self.assertEqual(self.git("ls-files", "-s", "--", destination).split()[:3], source_entry)
        self.assertEqual(self.git("ls-files", "-s", "--", source).split()[:3], source_entry)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.git("ls-files", "-s", "--", destination).split()[:3], source_entry)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assertEqual(self.git("ls-files", "--", source), "")


    def test_invalid_optional_move_name_leaves_no_journal_and_allows_a_corrected_request(self) -> None:
        row = self.production_row()
        before = self.file_versions()
        failed = self.run_command(OLD, "../escape",
                                  "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertFalse((self.state / row.id / "rename.json").exists())
        self.assertEqual(self.file_versions(), before)
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertTrue(self.new_doc.exists())

    def test_document_edits_after_journaling_are_kept_and_the_move_finishes(self) -> None:
        row = self.production_row()
        legacy = self.state / row.id / "rename.json"
        self.write(legacy, '{"done": true}\n')
        legacy_bytes = legacy.read_bytes()
        with mock.patch.object(staff, "rename", side_effect=OSError("stopped after journal")):
            interrupted = self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertTrue((self.state / row.id / "rename.json").exists())
        content = self.doc.read_bytes() + b"\nA new document edit.\n"
        _ = self.doc.write_bytes(content)
        result = self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assert_success(result)
        self.assertTrue(self.new_doc.exists(), result.stderr)
        self.assertEqual(self.new_doc.read_bytes(), content)
        self.assertFalse(self.doc.exists())
        self.assertEqual(legacy.read_bytes(), legacy_bytes)
        self.assertEqual(result.stderr, "")
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))
        self.assertEqual(self.git("branch", "--show-current"), NEW)
        before = self.file_versions()
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.file_versions(), before)

    def test_unit_reference_cannot_move_an_existing_showrunners_document(self) -> None:
        row = self.production_row()
        unit = fixture_member("unit", name="requested", parent=row.id)
        before = self.file_versions()
        result = self.run_command(unit.id, row.name,
            "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not a showrunner", result.stderr)
        self.assertEqual(self.file_versions(), before)
        self.assertEqual(staff.by_id(row.id), row)

    def file_versions(self) -> dict[Path, tuple[bytes, int]]:
        return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file() and path.name != "herdr.jsonl"}

    def test_rename_changes_the_row_session_tab_and_workspace_without_a_move(self) -> None:
        row = self.production_row()
        record = sessions.SessionRecord(sessionId=row.current_session, name=OLD, pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        path = self.root / "state/sessions/998041.json"
        self.write(path, json.dumps(record))
        document = self.doc.read_bytes(), self.doc.stat().st_mtime_ns
        branch = self.git("branch", "--show-current")
        tip = self.git("rev-parse", "HEAD")
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = OLD
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", branch))
        self.assertEqual(staff.by_id(row.id), replace(row, name=NEW, showrunner_log=self.renamed_log))
        self.assertEqual((displays.pane, displays.tab, displays.workspace), (NEW,) * 3)
        self.assertEqual(json.loads(path.read_text())["name"], NEW)
        self.assertEqual((self.doc.read_bytes(), self.doc.stat().st_mtime_ns), document)
        self.assertFalse(self.new_doc.exists())
        self.assertEqual((self.git("branch", "--show-current"), self.git("rev-parse", "HEAD")), (branch, tip))

    def test_same_name_is_unchanged_when_every_name_agrees(self) -> None:
        row = self.production_row()
        record = sessions.SessionRecord(sessionId=row.current_session, name=row.name, pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        self.write(self.root / "state/sessions/998041.json", json.dumps(record))
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = row.name
        before = self.file_versions()
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual(result.stdout.strip(), "unchanged")
        self.assertEqual(displays.commands, [])
        self.assertEqual(self.file_versions(), before)

    def test_to_doc_sets_the_row_after_the_file_move_and_keeps_the_document_text(self) -> None:
        row = self.production_row()
        content = self.doc.read_bytes()
        set_doc = staff.set_doc

        def publish(identity: staff.StaffId, doc: staff.LiveDoc | staff.WrappedDoc, *,
                    expected: production_admission.DocumentBinding) -> staff.StaffRow:
            self.assertEqual(identity, row.id)
            self.assertFalse(self.doc.exists())
            self.assertEqual(self.new_doc.read_bytes(), content)
            current = staff.by_id(identity)
            assert current is not None
            self.assertEqual(current.doc, row.doc)
            return set_doc(identity, doc, expected=expected)

        with mock.patch.object(staff, "set_doc", side_effect=publish) as published:
            self.assert_success(self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW))
        published.assert_called_once_with(row.id, staff.LiveDoc("natedev", self.new_doc), expected=row.doc)
        self.assertEqual(staff.by_id(row.id), replace(row, name=NEW, showrunner_log=self.renamed_log,
                                                    doc=staff.LiveDoc("natedev", self.new_doc)))
        self.assertEqual(self.git("branch", "--show-current"), NEW)
        before = self.file_versions()
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.file_versions(), before)


    def test_finished_rename_rerun_changes_no_bytes_or_times(self) -> None:
        row = self.production_row()
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = OLD
        with displays.installed():
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", OLD))
            before = self.file_versions()
            commands = list(displays.commands)
            result = self.run_rename()
        self.assert_success(result)
        self.assertEqual(result.stdout.strip(), "unchanged")
        self.assertEqual(self.file_versions(), before)
        self.assertEqual(displays.commands, commands)


    def test_rename_preserves_staff_stores_and_parent_relationships(self) -> None:
        row = self.production_row()
        child = fixture_member("showrunner", name="child", parent=row.id)
        listed = self.root / "lists/change-review - old.md"
        rows = ["| # | Change | Merged | How to check | Production |",
                "| --- | --- | --- | --- | --- |",
                f"| C1 | own | m | try | {row.id} |",
                f"| C2 | child's | m | try | {child.id} |",
                f"| C3 | root's | m | try | {row.id} |"]
        self.write(listed, "\n".join(rows) + "\n")
        pins = self.home / ".local/state/next"
        question = {"current": f"{row.id}: first",
                    "ended": {f"{row.id}: earlier": "2026-10-27T01:00:00"},
                    "moved": ["oldish: kept"]}
        pin = pins / f"question-{row.id}.json"
        aggregate = pins / f"next-{row.id}-all-below.json"
        self.write(pin, json.dumps(question))
        self.write(aggregate, json.dumps({"current": "C1", "source": "change-old"}))
        bevy = self.home / ".local/state/bevy-upgrade"
        watch = bevy / f"{row.id}.json"
        lock = bevy / f"{row.id}.lock"
        job = self.notifier / f"bevy-upgrade-{row.id}/conf"
        self.write(watch, json.dumps({"staff_id": row.id, "entries": 3}))
        self.write(lock, "")
        self.write(job, f"EVERY=240\nRUN=py bevy_upgrade.py --staff-id {row.id} check --scheduled\n"
                       + f"FROM=bevy-upgrade-{row.id}\n")
        run = self.root / "runs/current/progress_history_state.json"
        self.write(run, json.dumps({"owner_staff_id": row.id}))
        fixed = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in (listed, pin, aggregate, watch, lock, job, run)}
        displays = support.RenameDisplays(row)
        with displays.installed():
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", OLD))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in fixed}, fixed)
        self.assertEqual(json.loads(pin.read_text()), question)
        self.assertEqual(json.loads(aggregate.read_text()), {"current": "C1", "source": "change-old"})
        for content in rows[2:]:
            self.assertIn(content, listed.read_text())
        self.assertEqual(json.loads(watch.read_text()), {"staff_id": row.id, "entries": 3})
        self.assertEqual(lock.read_text(), "")
        self.assertIn(f"--staff-id {row.id} check", job.read_text())
        self.assertIn(f"FROM=bevy-upgrade-{row.id}\n", job.read_text())
        self.assertEqual(json.loads(run.read_text()), {"owner_staff_id": row.id})
        self.assertEqual(staff.by_id(row.id), replace(row, name=NEW, showrunner_log=self.renamed_log))
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(child.parent, staff.ReportsTo(row.id))

    def test_invalid_staff_name_refuses_without_writes(self) -> None:
        before = self.snapshot()
        result = self.run_rename("../escape")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("../escape", result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)


    def test_document_move_ignores_an_incomplete_legacy_staged_blob(self) -> None:
        row = self.production_row()
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        journal = self.state / row.id / "rename.json"
        with saved_fixture(self.root) as restore:
            for blob in ({}, {"mode": 100644, "object_id": "blob"},
                         {"mode": "100644", "object_id": 7},
                         {"mode": "", "object_id": ""}, None):
                with self.subTest(blob=blob):
                    restore()
                    self.write(journal, json.dumps({"staged_blob": blob}))
                    legacy = journal.read_bytes()
                    self.assert_success(self.run_command(OLD, NEW,
                        "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    self.assertEqual(journal.read_bytes(), legacy)
                    self.assertEqual(staff.by_id(row.id), replace(row, name=NEW, showrunner_log=self.renamed_log,
                        doc=staff.LiveDoc("natedev", self.new_doc)))
                    before = self.file_versions()
                    self.assert_success(self.run_command(OLD, NEW,
                        "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    self.assertEqual(self.file_versions(), before)

    def test_document_move_plan_is_proved_before_the_row_changes(self) -> None:
        row = self.production_row()
        rename = staff.rename
        plan = shutdown.rename_plan
        document = self.doc.read_bytes()
        requests: list[shutdown.RenamePlan] = []

        def read_plan(old: str, new: str, *, to_doc: str = "", to_branch: str = "") -> shutdown.RenamePlan:
            request = plan(old, new, to_doc=to_doc, to_branch=to_branch)
            requests.append(request)
            return request

        def rename_row(identity: staff.StaffId, name: str, *, showrunner_log: staff.ShowrunnerLog) -> staff.StaffRow:
            self.assertEqual(len(requests), 1)
            request = requests[0]
            self.assertEqual(request.member.id, row.id)
            self.assertIsInstance(request.move, shutdown.DocBranchMove)
            assert isinstance(request.move, shutdown.DocBranchMove)
            self.assertEqual(request.move.source, self.doc)
            self.assertEqual(request.move.destination, self.new_doc)
            self.assertEqual(request.move.branch, NEW)
            self.assertFalse((self.state / row.id / "rename.json").exists())
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual(self.doc.read_bytes(), document)
            self.assertFalse(self.new_doc.exists())
            self.assertEqual(self.git("branch", "--show-current"), OLD)
            return rename(identity, name, showrunner_log=showrunner_log)

        with (mock.patch.object(shutdown, "rename_plan", side_effect=read_plan),
              mock.patch.object(staff, "rename", side_effect=rename_row) as renamed):
            self.assert_success(self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW))
        renamed.assert_called_once_with(row.id, NEW, showrunner_log=self.renamed_log)


@final
class ProductionRenameBranchTests(support.ProductionRenameFixture):
    def test_a_merge_branch_not_named_for_the_production_is_kept(self) -> None:
        _ = self.git("branch", "-m", "merge-main")
        _ = self.git("branch", OLD)
        _ = self.git("push", "origin", "merge-main")
        tip = self.git("rev-parse", "HEAD")
        document = self.doc.read_bytes(), self.doc.stat().st_mtime_ns
        suggestion = self.run_rename()
        self.assertEqual(suggestion.returncode, 3, suggestion.stdout + suggestion.stderr)
        self.assertIn(f"Suggested document {self.new_doc}\n", suggestion.stdout)
        self.assertIn("Suggested branch merge-main\n", suggestion.stdout)
        owner = next(row for row in staff.find(kind="showrunner") if row.name == OLD)
        _ = staff.rename(owner.id, "legacy")
        self.assert_success(self.run_command("legacy", NEW))
        self.assertEqual(self.git("branch", "--show-current"), "merge-main")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", f"refs/heads/{NEW}"), "")
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{NEW}"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("rev-parse", "merge-main"), self.git("rev-parse", "origin/merge-main"))
        self.assertEqual((self.doc.read_bytes(), self.doc.stat().st_mtime_ns), document)
        self.assertFalse(self.new_doc.exists())
        self.assertEqual(self.git("rev-parse", OLD), tip)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/old"), f"{tip}\trefs/heads/old")


@final
class ProductionRenameRerunTests(ProductionRenameFixture):
    def test_rename_rerun(self) -> None:
        self.env.update(GIT_AUTHOR_DATE="2026-10-29T12:00:00Z", GIT_COMMITTER_DATE="2026-10-29T12:00:00Z")
        owner = next(row for row in staff.find(kind="showrunner") if row.name == OLD)
        _ = staff.rename(owner.id, "legacy")
        write_text_atomic(self.checkout / "production.log", "The log survives a staff write interruption.\n")
        rename = ("legacy", NEW)
        with saved_fixture(self.root) as restore:
            self.assert_success(self.run_command(*rename))
            expected = self.outcome()
            for after in (False, True):
                with self.subTest(after=after):
                    restore()

                    with stop_at_staff_write("rename", after=after):
                        failed = self.run_command(*rename)
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn("stopped at staff step", failed.stderr)
                    self.assert_success(self.run_command(*rename))
                    self.assertEqual(self.outcome(), expected)
                    finished = self.run_command(*rename)
                    self.assert_success(finished)
                    self.assertIn("unchanged", finished.stdout)
                    self.assertEqual(self.outcome(), expected)

    def outcome(self) -> tuple[dict[str, bytes], str, str, str]:
        return (final_files(self.root), self.git("show-ref"), self.git("status", "--porcelain"),
                self.git("--git-dir", str(self.origin), "show-ref"))


@final
class UnitRenameTests(UnitRenameFixture):
    send_rename_notice = staticmethod(shutdown.rename_send_notice)

    @override
    def setUp(self) -> None:
        super().setUp()
        bind_private_run_roots(self, self.root)
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_unit_name_alias_migrates_workers_without_a_folder_or_branch_move(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        worker = fixture_worker("demo-alpha-review", row.id)
        backend = FolderSessionFixture(row, live=True)
        with (backend.installed(), RenameDisplays(row).installed(),
              mock.patch.object(herdr.Herdr, "agents", return_value=[])):
            result = self.invoke(["rename", "alpha", "alpha-unit"])
        self.assert_ok(result)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(staff.by_id(worker.id), replace(worker, name="review"))
        self.assertIsNone(unit_move.pending_rename(row.id))
        self.assertTrue(folder.is_dir())
        self.assertFalse(folder.with_name("claude-demo-alpha-unit").exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "demo-alpha")
        self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_rename_refuses_the_reserved_suffix_in_the_plan_and_apply(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        path = f"demo/{row.name}-unit"
        before = file_versions(self.root)
        self.assertEqual(shutdown.rename_plan(path, row.name).member, row)
        with self.subTest(stage="plan"):
            with self.assertRaisesRegex(staff.StaffRefused, "^unit name 'x-unit' must not end in -unit$"):
                _ = shutdown.rename_plan(path, "x-unit")
            self.assertEqual(file_versions(self.root), before)
        with self.subTest(stage="apply"):
            result = self.rename(old=f"{row.name}-unit", new="x-unit")
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (2, "", "StaffRefused: unit name 'x-unit' must not end in -unit\n"))
            self.assertEqual(file_versions(self.root), before)

    def test_explicit_branch_change_keeps_the_staff_row(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        branch = "cargo-liner-handler"
        result = self.invoke(["rename", "alpha", "alpha", "--to-branch", branch])
        self.assert_ok(result)
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), branch)
        self.assertEqual(staff.by_id(row.id), row)

    def test_rename_replaces_the_old_suffix_when_it_also_matches_the_new_name(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.rename(row.id, "demo-alpha")
        folder = self.rust / "claude-demo-alpha"
        destination = self.rust / "claude-alpha"
        _ = self.git("branch", "-m", "topic-demo-alpha", cwd=folder)

        with FolderSessionFixture(row, live=False).installed(), RenameDisplays(row).installed():
            result = self.invoke(["rename", str(row.id), "alpha"])

        self.assert_ok(result)
        self.assertEqual(result.stderr, "")
        self.assertFalse(folder.exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "topic-alpha")
        self.assertEqual(staff.by_id(row.id), replace(row, name="alpha", former_names=(*row.former_names, row.name),
            worktree=staff.PresentWorktree("natedev", destination)))

    def test_review_push_uses_an_explicit_refspec_for_the_move_and_retry(self) -> None:
        from scripts.production import unit_move

        folder = self.rust / "claude-demo-alpha"
        branch = "cargo-liner-handler"
        with saved_fixture(self.root) as restore:
            for recovering in (False, True):
                with self.subTest(recovering=recovering):
                    restore()
                    _ = self.git("config", "remote.origin.push", f"refs/heads/{branch}:refs/heads/unwanted")
                    if recovering:
                        _ = self.git("branch", "-m", branch, cwd=folder)
                    git = unit_move.git
                    pushes: list[tuple[str, ...]] = []

                    def record(checkout: Path, *arguments: str) -> str:
                        if arguments[:1] == ("push",):
                            pushes.append(arguments)
                        return git(checkout, *arguments)

                    with mock.patch.object(unit_move, "git", side_effect=record):
                        result = self.invoke(["rename", "alpha", "alpha", "--to-branch", branch])
                    self.assert_ok(result)
                    self.assertEqual(pushes, [("push", "--set-upstream", "origin", f"{branch}:refs/heads/{branch}")])
                    self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", branch),
                                     self.git("rev-parse", "HEAD", cwd=folder))
                    self.assertEqual(self.git("--git-dir", str(self.origin), "for-each-ref", "refs/heads/unwanted"), "")

    def test_name_change_pushes_the_branch_with_its_new_suffix(self) -> None:
        folder = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.assert_ok(self.rename())
        destination = self.rust / "claude-demo-gamma"
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "demo-gamma")
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "demo-gamma"), tip)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=destination), "origin/demo-gamma")

    def test_to_branch_keeps_the_unit_name_folder_and_live_session(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.write(self.home / f".claude/projects/fixture/{row.current_session}.jsonl", "{}\n")
        session = FolderSessionFixture(row, live=True)
        with session.installed(), RenameDisplays(row).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "alpha", "--to-branch", "cargo-liner-handler"]))
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "cargo-liner-handler")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=folder), tip)
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "cargo-liner-handler"), tip)
        self.assertEqual(session.stops, [])
        self.assertEqual(session.starts, [])
        self.assertTrue(session.live)

    def test_to_branch_with_a_name_change_moves_the_folder_suffix_and_preserves_work(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        destination = self.rust / "claude-demo-gamma"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.write(folder / "draft.md", "Keep the draft.\n")
        self.assert_ok(self.invoke(["rename", "alpha", "gamma", "--to-branch", "cargo-liner-handler"]))
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.worktree), ("gamma", staff.PresentWorktree("natedev", destination)))
        self.assertFalse(folder.exists())
        self.assertEqual((destination / "draft.md").read_text(), "Keep the draft.\n")
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "cargo-liner-handler")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), tip)
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "cargo-liner-handler"), tip)


    def test_to_branch_refuses_an_existing_target_for_units_and_showrunners(self) -> None:
        for arguments in (["alpha", "alpha"], ["demo", "demo", "--to-doc", str(self.doc)]):
            with self.subTest(arguments=arguments):
                before = file_versions(self.root)
                result = self.invoke(["rename", *arguments, "--to-branch", "demo-mul-add"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("branch already exists: demo-mul-add", result.stderr)
                self.assertEqual(file_versions(self.root), before)

    def test_to_branch_and_suffix_rename_reruns_finish_an_interrupted_push(self) -> None:
        from scripts.production import unit_move

        with saved_fixture(self.root) as restore:
            for name, branch, options in (("alpha", "cargo-liner-handler", ["--to-branch", "cargo-liner-handler"]),
                                          ("gamma", "cargo-liner-handler", ["--to-branch", "cargo-liner-handler"]),
                                          ("gamma", "demo-gamma", [])):
                with self.subTest(name=name, branch=branch):
                    restore()
                    row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
                    displays = RenameDisplays(row)
                    arguments = ["rename", "alpha", name, *options]
                    git = unit_move.git

                    def interrupted(checkout: Path, *arguments: str) -> str:
                        if arguments[:1] == ("push",):
                            raise OSError("The push stopped.")
                        return git(checkout, *arguments)

                    with displays.installed():
                        with mock.patch.object(unit_move, "git", side_effect=interrupted):
                            failed = self.invoke(arguments)
                        self.assertNotEqual(failed.returncode, 0)
                        self.assertIn("The push stopped.", failed.stderr)
                        destination = self.rust / f"claude-demo-{name}"
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), branch)
                        self.assert_ok(self.invoke(arguments))
                        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", branch),
                                         self.git("rev-parse", "HEAD", cwd=destination))
                        before = file_versions(self.root)
                        rerun = self.invoke(arguments)
                        self.assert_ok(rerun)
                        self.assertEqual(rerun.stdout.strip(), "unchanged")
                        self.assertEqual(file_versions(self.root), before)

    def test_to_branch_does_not_allow_a_unit_document_move(self) -> None:
        before = file_versions(self.root)
        result = self.invoke(["rename", "alpha", "alpha", "--to-doc", str(self.doc)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--to-doc is only for showrunners", result.stderr)
        self.assertEqual(file_versions(self.root), before)

    def test_bare_unit_name_renames_the_unit_folder_and_branch(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        with RenameDisplays(row).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "gamma"]))
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.name, "gamma")
        self.assertEqual(renamed.worktree, staff.PresentWorktree("natedev", self.rust / "claude-demo-gamma"))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.rust / "claude-demo-gamma"), "demo-gamma")

    def test_rename_waits_for_a_named_output_and_keeps_a_held_numbered_copy(self) -> None:
        self.assert_managed_unit_rename(hold_numbered_copy=True)

    def test_idle_rename_moves_the_worktree_and_existing_output(self) -> None:
        self.assert_managed_unit_rename(hold_numbered_copy=False)

    def test_rename_keeps_the_row_and_checkout_when_the_destination_prefix_is_held(self) -> None:
        self.assert_managed_unit_rename(hold_numbered_copy=False, hold_destination=True)

    def assert_managed_unit_rename(self, *, hold_numbered_copy: bool, hold_destination: bool = False) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        source_root, build_root = self.home / "worktrees", self.root / "build"
        self.write(Path(self.env["CONF_DIR"]) / "build_folders.conf",
                   f"roots.workspace={source_root}\nroots.build={build_root}\nroots.scratch={self.root / 'scratch'}\n"
                   + "# range: 0..1\nlocks.probe_wait_seconds=0\n"
                   + "# range: 0.001..1\nlocks.probe_retry_seconds=0.01\n")
        self.env["WORKTREES_STATE_DIR"] = str(self.root / "worktree-records")
        source = source_root / "origin/alpha/director"
        source.parent.mkdir(parents=True)
        _ = self.git("worktree", "move", str(self.rust / "claude-demo-alpha"), str(source))
        _ = self.git("branch", "-m", "alpha-director", cwd=source)
        other = source.with_name("review")
        _ = self.git("worktree", "add", "-b", "alpha-review", str(other))
        output = build_root / "origin/alpha"
        self.write(output / "director/artifact", "director")
        self.write(output / "review/artifact", "review")
        with mock.patch.dict(os.environ, self.env, clear=True):
            with build_copies.take_copy(self.checkout, "HEAD", showrunner="demo", unit="alpha",
                                       work="rename", purpose="fixture") as copy:
                self.assertEqual(copy.path, output / "1")
                copy_git = git_files.at(copy.path).git_dir
                self.write(copy.path / "target/artifact", "numbered copy")
        copy_lock = output / "1.lock"
        for checkout in (source, other):
            (checkout / "target").symlink_to(output / checkout.name)
        alias = source_root / "alpha-legacy"
        internal = source.with_name("legacy")
        internal.symlink_to(source, target_is_directory=True)
        alias.symlink_to(internal, target_is_directory=True)
        with mock.patch.dict(os.environ, self.env):
            record = worktrees.new_record(source, "alpha-director", worktree_records.main_checkout(source), "base",
                                          "alpha", "demo")
            worktrees.write_record(replace(record, layout=worktrees.output_record("origin", "alpha", "director")))
            identity = worktrees.FolderIdentity.read(source)
            for former, target, stage in ((internal, source, worktrees.MoveStage.PLANNED),
                                          (alias, internal, worktrees.MoveStage.FINISHED)):
                moved = worktrees.WorktreeMove(former, target, "origin", "alpha", "director",
                                               worktrees.MoveOutput.LIVE_UNIT)
                worktrees.write_move(worktrees.MoveJournal(
                    moved, identity, identity, "", git_files.at(source).git_dir, (), stage))
        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", source), expected=row.worktree)
        destination = source_root / "origin/gamma/director"
        new_output = build_root / "origin/gamma"
        if hold_destination:
            before = staff.by_id(row.id)
            journal = unit_move.rename_move_path(row.id)
            notice = shutdown.rename_notice_path(row.id)
            with mock.patch.dict(os.environ, self.env, clear=True):
                names = build_folders.publication_names((destination.parent,))
                with build_folders.hold_publication_names(names), RenameDisplays(row).installed():
                    blocked = Context().run(self.invoke, ["rename", "alpha", "gamma"])
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
            self.assertIn("publication name is held", blocked.stderr)
            self.assertEqual(staff.by_id(row.id), before)
            self.assertFalse(journal.exists())
            self.assertFalse(notice.exists())
            self.assertTrue(source.is_dir())
            self.assertFalse(destination.exists())
            self.assertEqual((source / "target").readlink(), output / "director")
            self.assertEqual((other / "target").readlink(), output / "review")
            self.assertEqual(internal.readlink(), source)
            self.assertEqual(alias.readlink(), internal)
            return
        finish_rename = unit_move.finish_rename

        def finish_with_lock(current: staff.StaffRow, pending: unit_move.PendingRename) -> bool:
            journal = unit_move.rename_move_path(current.id)
            self.assertTrue(journal.is_file())
            finished = finish_rename(current, pending)
            self.assertTrue(finished)
            self.assertFalse(journal.exists())
            with self.assertRaises(BlockingIOError), build_folders.unit_allocation_lock(output, exclusive=False):
                self.fail("Copy allocation acquired the old unit lock during rename.")
            return finished

        with (RenameDisplays(row).installed(),
              mock.patch.object(unit_move, "finish_rename", side_effect=finish_with_lock) as finish):
            if hold_numbered_copy:
                with (output / "director.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    blocked = self.invoke(["rename", "alpha", "gamma"])
                    self.assertEqual(blocked.returncode, 1)
                    self.assertIn("Rerun when idle", blocked.stderr)
                    self.assertTrue(source.is_dir())
                    self.assertFalse(new_output.exists())
                    self.assertTrue((copy.path / "target/artifact").is_file())
            with copy_lock.open("r+") as lock:
                if hold_numbered_copy:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = self.invoke(["rename", "alpha", "gamma"])
            self.assert_ok(result)
            self.assertIn(f"kept for a manual removal list: {copy.path}", result.stderr)
            finish.assert_called_once()
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.worktree, staff.PresentWorktree("natedev", destination))
        self.assertEqual(list(source.parent.iterdir()), [])
        self.assertEqual((copy.path / "target/artifact").read_text(), "numbered copy")
        self.assertTrue(copy_lock.is_file())
        self.assertTrue((output / "1.lease.json").is_file())
        self.assertFalse((output / "director").exists())
        self.assertFalse((output / "review").exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "gamma-director")
        moved_review = destination.with_name("review")
        self.assertEqual(self.git("branch", "--show-current", cwd=moved_review), "alpha-review")
        for checkout in (destination, moved_review):
            self.assertEqual((checkout / "target").readlink(), new_output / checkout.name)
            self.assertEqual((checkout / "target/artifact").read_text(), checkout.name)
        self.assertFalse(os.path.lexists(destination.with_name(internal.name)))
        self.assertEqual(alias.readlink(), internal)
        self.assertFalse((new_output / "1").exists())
        self.assertFalse((new_output / copy_lock.name).exists())
        self.assertEqual(git_files.at(copy.path).git_dir, copy_git)
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(worktree_records.read_record(worktree_records.record_file(destination)).branch, "gamma-director")
            self.assertEqual(worktree_records.resolve_saved_path(internal), destination)
            self.assertEqual(worktree_records.resolve_saved_path(alias), destination)
            self.assertEqual(worktrees.worktree_output(destination),
                             worktrees.output_record("origin", "gamma", "director"))
            self.assertFalse(worktree_records.record_file(source).exists())

    def test_bare_unit_rename_rerun_keeps_the_callers_unit_and_leaves_the_foreign_unit_unchanged(self) -> None:
        parent = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        own = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        foreign_parent = fixture_member("showrunner", name="foreign")
        foreign = fixture_member("unit", name="alpha", parent=foreign_parent.id)
        self.env["CLAUDE_CODE_SESSION_ID"] = parent.current_session
        with RenameDisplays(own).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "gamma"]))
            before = final_files(self.root)
            rerun = self.invoke(["rename", "alpha", "gamma"])
            self.assert_ok(rerun)
            self.assertEqual(rerun.stdout.strip(), "unchanged")
            self.assertEqual(final_files(self.root), before)
        renamed = staff.by_id(own.id)
        assert renamed is not None
        self.assertEqual(renamed.name, "gamma")
        self.assertEqual(staff.by_id(foreign.id), foreign)

    def test_bare_unit_name_with_two_matches_outside_the_caller_requires_a_path(self) -> None:
        caller = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        for name in ("first", "second"):
            parent = fixture_member("showrunner", name=name)
            _ = fixture_member("unit", name="duplicate", parent=parent.id)
        self.env["CLAUDE_CODE_SESSION_ID"] = caller.current_session
        before = final_files(self.root)
        result = self.invoke(["rename", "duplicate", "renamed"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duplicate: several rows match; use showrunner/name or the staff id", result.stderr)
        self.assertEqual(final_files(self.root), before)

    def test_same_name_repairs_displays_with_an_unfilled_worktree(self) -> None:
        parent = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        row = fixture_member("unit", name="unfilled", parent=parent.id)
        displays = RenameDisplays(row)
        with displays.installed():
            result = self.rename(row.name, row.name)
        self.assert_ok(result)
        self.assertEqual((displays.pane, displays.tab), (row.name,) * 2)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_the_current_session_name_without_moving(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("unit-session-after-clear")))
        record = sessions.SessionRecord(sessionId=row.current_session, name="previous", pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        path = self.root / "state/sessions/998041.json"
        self.write(path, json.dumps(record))
        displays = RenameDisplays(row)
        displays.pane = displays.tab = row.name
        before = final_files(self.root)
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            self.assert_ok(self.rename(row.name, row.name))
            self.assertEqual(json.loads(path.read_text())["name"], row.name)
            settled = path.read_bytes(), path.stat().st_mtime_ns
            rerun = self.rename(row.name, row.name)
        self.assert_ok(rerun)
        self.assertEqual(rerun.stdout.strip(), "unchanged")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), settled)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(final_files(self.root), before)

    def test_same_name_repairs_each_display_without_moving_the_worktree(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("unit-after-clear")))
        for field in ("pane", "tab"):
            with self.subTest(field=field):
                displays = RenameDisplays(row)
                displays.pane = displays.tab = row.name
                setattr(displays, field, "previous")
                before = final_files(self.root)
                with displays.installed():
                    result = self.rename(row.name, row.name)
                    self.assert_ok(result)
                    self.assertNotIn("unchanged", result.stdout)
                    self.assertEqual((displays.pane, displays.tab), (row.name, row.name))
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(final_files(self.root), before)
                    commands = list(displays.commands)
                    rerun = self.rename(row.name, row.name)
                self.assert_ok(rerun)
                self.assertEqual(rerun.stdout.strip(), "unchanged")
                self.assertEqual(displays.commands, commands)
                self.assertEqual(final_files(self.root), before)

    def test_rename_continues_when_the_removed_worktree_is_absent(self) -> None:
        with saved_fixture(self.root) as restore:
            for branch in (staff.ParkedBranch("demo-alpha"), staff.BranchUnrecorded()):
                with self.subTest(branch=branch), ExitStack() as scope:
                    _ = scope.callback(restore)
                    _ = scope.enter_context(mock.patch.object(herdr.Herdr, "panes", return_value=[]))
                    row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
                    source = self.rust / "claude-demo-alpha"
                    _ = self.git("worktree", "remove", str(source))
                    _ = staff.set_worktree(row.id, staff.RemovedWorktree("natedev", source, branch), expected=row.worktree)
                    result = self.rename()
                    self.assert_ok(result)
                    destination = self.rust / "claude-demo-gamma"
                    renamed = staff.by_id(row.id)
                    assert renamed is not None
                    self.assertEqual((renamed.name, renamed.worktree),
                                     ("gamma", staff.RemovedWorktree("natedev", destination, branch)))
                    self.assertFalse(destination.exists())
                    self.assertIn(f"anomaly: folder is absent: {destination}", result.stderr.splitlines())
                    self.assertIsNone(unit_move.pending_rename(row.id))
                    before = final_files(self.root)
                    retry = self.rename()
                    self.assert_ok(retry)
                    self.assertEqual(retry.stdout.strip(), "unchanged")
                    self.assertEqual(retry.stderr, "")
                    self.assertEqual(final_files(self.root), before)
                    result = self.invoke(["rename", str(row.id), "omega"])
                    self.assert_ok(result)
                    destination = self.rust / "claude-demo-omega"
                    renamed = staff.by_id(row.id)
                    assert renamed is not None
                    self.assertEqual((renamed.name, renamed.worktree),
                                     ("omega", staff.RemovedWorktree("natedev", destination, branch)))
                    self.assertFalse(destination.exists())
                    self.assertIsNone(unit_move.pending_rename(row.id))
                    moved = self.rust / "moved-omega"
                    arguments = ["move-folder", "--unit", str(row.id), "--to", str(moved)]
                    result = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments, self.env, self.checkout)
                    self.assert_ok(result)
                    self.assertEqual(staff.by_id(row.id), replace(renamed,
                        worktree=staff.RemovedWorktree("natedev", moved, branch)))
                    self.assertFalse(moved.exists())
                    self.assertIsNone(unit_move.pending_rename(row.id))

    def test_worktree_rename_updates_a_removed_location_without_reactivating_its_row(self) -> None:
        with saved_fixture(self.root) as restore:
            for branch in (staff.BranchUnrecorded(), staff.ParkedBranch("demo-alpha")):
                with self.subTest(branch=branch):
                    restore()
                    row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
                    source, destination = self.rust / "claude-demo-alpha", self.rust / "claude-demo-gamma"
                    _ = staff.set_worktree(row.id, staff.RemovedWorktree("natedev", source, branch), expected=row.worktree)
                    self.assert_ok(self.rename())
                    retained = staff.by_id(row.id)
                    assert retained is not None
                    self.assertEqual((retained.id, retained.name, retained.parent, retained.worktree),
                                     (row.id, "gamma", row.parent, staff.RemovedWorktree(
                                         "natedev", destination, staff.ParkedBranch("demo-gamma"))))
                    before = final_files(self.root)
                    self.assert_ok(self.rename())
                    self.assertEqual(final_files(self.root), before)

    def test_a_retry_after_git_move_sets_the_new_staff_path_and_keeps_config_bytes_and_identity(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        source = self.rust / "claude-demo-alpha"
        destination = self.rust / "claude-demo-gamma"
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", source), expected=row.worktree)
        config = unit_config.UnitConfig(unit_config.PlanFile(Path("docs/plans/alpha.md")),
                                        unit_config.AppPort(8123), ("nightly",))
        _ = unit_config.write(source, config)
        data = (source / ".unit.toml").read_bytes()
        with mock.patch.object(staff, "set_worktree", side_effect=SystemExit(91)):
            interrupted = self.rename()
        self.assertNotEqual(interrupted.returncode, 0, interrupted.stdout + interrupted.stderr)
        self.assertFalse(source.exists())
        self.assertTrue(destination.is_dir())
        retained = staff.by_id(row.id)
        assert retained is not None
        self.assertEqual(retained.worktree, staff.PresentWorktree("natedev", source))
        self.assert_ok(self.rename())
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.parent, renamed.worktree),
                         ("gamma", row.parent, staff.PresentWorktree("natedev", destination)))
        self.assertEqual((destination / ".unit.toml").read_bytes(), data)
        self.assertEqual(self.git("check-ignore", ".unit.toml", cwd=destination), ".unit.toml")
        before = final_files(self.root)
        self.assert_ok(self.rename())
        self.assertEqual(final_files(self.root), before)

    def test_retry_after_staff_publication_keeps_the_settled_worktree(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        destination = staff.PresentWorktree("natedev", self.rust / "claude-demo-gamma")
        publish = staff.set_worktree

        def interrupted(identity: staff.StaffId, value: staff.PresentWorktree | staff.RemovedWorktree, *,
                        expected: staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled) -> staff.StaffRow:
            self.assertEqual(expected, row.worktree)
            _ = publish(identity, value, expected=expected)
            raise SystemExit(91)

        with mock.patch.object(staff, "set_worktree", side_effect=interrupted):
            stopped = self.rename()
        self.assertNotEqual(stopped.returncode, 0, stopped.stderr)
        current = staff.by_id(row.id)
        assert current is not None
        self.assertEqual(current.worktree, destination)
        self.assert_ok(self.rename())
        current = staff.by_id(row.id)
        assert current is not None
        self.assertEqual(current.worktree, destination)
        before = final_files(self.root)
        self.assert_ok(self.rename())
        self.assertEqual(final_files(self.root), before)

    def test_rename_unit_preserves_staff_and_worker_identity(self) -> None:
        row = next(row for row in staff.snapshot().find(kind="unit") if row.name == "alpha")
        worker = fixture_member("worker", name="impl1", parent=row.id)
        identity = row.id
        with saved_fixture(self.root) as restore:
            for running, followup in ((False, ""), (True, ""), (True, "pending folder move"),
                                      (True, "custom branch pending folder move"),
                                      (True, "custom branch staff id retry"),
                                      (True, "custom branch lost recovery"),
                                      (True, "long former name pending folder move"),
                                      (False, "old notice before staff rename"),
                                      (False, "new notice before staff rename"),
                                      (False, "rename again with pending notice"),
                                      (False, "first notice timeout"),
                                      (False, "document rename after promotion")):
                with self.subTest(running=running, followup=followup), ExitStack() as scope:
                    restore()
                    current = staff.by_id(identity)
                    assert current is not None
                    row = current
                    folder = self.rust / "claude-demo-alpha"
                    destination = self.rust / "claude-demo-gamma"
                    original_branch = "demo-alpha"
                    final_branch = "demo-gamma"
                    if followup == "long former name pending folder move":
                        original = folder
                        folder = original.with_name("claude-demo-alpha-foo")
                        _ = self.git("worktree", "move", str(original), str(folder))
                        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", folder), expected=row.worktree)
                        row = staff.rename(row.id, "alpha-foo")
                        original_branch = "demo-alpha-foo"
                        _ = self.git("branch", "-m", original_branch, cwd=folder)
                    if followup in {"custom branch pending folder move", "custom branch staff id retry",
                                    "custom branch lost recovery"}:
                        original_branch = final_branch = "feature"
                        _ = self.git("branch", "-m", original_branch, cwd=folder)
                    if followup.endswith("pending folder move"):
                        staging = "staging-foo" if row.name == "alpha-foo" else "staging-alpha"
                        moved = folder.with_name(staging)
                        _ = self.git("worktree", "move", str(folder), str(moved))
                        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", moved), expected=row.worktree)
                        folder = moved
                        destination = folder.with_name("staging-foo" if row.name == "alpha-foo" else "staging-gamma")
                    if followup.endswith("notice before staff rename"):
                        fields: dict[str, object] = {"key": "private-notice", "pending": [str(row.id), str(worker.id)]}
                        if followup.startswith("new"):
                            fields["attempted"] = False
                        else:
                            fields.update(name="gamma", old_name=row.name)
                        self.write(self.state / row.id / "rename-notices.json", json.dumps(fields))
                    live = {row.id, worker.id} if running else set[staff.StaffId]()
                    stopped: list[staff.StaffId] = []
                    started: list[staff.StaffId] = []
                    messages: list[tuple[str, str, str]] = []
                    attempted: list[str] = []
                    original_run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

                    def observe(members: Iterable[staff.StaffRow], record: staff.StaffSnapshot) -> list[staff.StaffRow]:
                        del record
                        return [member for member in members if member.id in live]

                    def stop(member: staff.StaffRow, client: herdr.Herdr) -> bool:
                        del client
                        stopped.append(member.id)
                        live.discard(member.id)
                        return True

                    def start(member: staff.StaffRow, record: staff.StaffSnapshot, client: herdr.Herdr) -> str:
                        del record, client
                        started.append(member.id)
                        live.add(member.id)
                        return "probe-pane"

                    def capture_transport(command: list[str], *arguments: object, **options: object) -> subprocess.CompletedProcess[str]:
                        if command[:2] == session_send.send_argv(urgent=False):
                            recipient = command[command.index("--to") + 1]
                            attempted.append(recipient)
                            if followup in {"first notice timeout", "rename again with pending notice"} and len(attempted) == 1:
                                raise subprocess.TimeoutExpired(command, 0.1)
                            text = options.get("input")
                            self.assertIsInstance(text, str)
                            messages.append((command[command.index("--to") + 1], str(text),
                                             command[command.index("--from") + 1]))
                            return subprocess.CompletedProcess(command, 0, "SENT: private fixture\n", "")
                        return original_run(command, *arguments, **options)

                    _ = scope.enter_context(mock.patch.object(restart, "live_members",
                        side_effect=observe))
                    _ = scope.enter_context(mock.patch.object(restart, "stop_row", side_effect=stop))
                    _ = scope.enter_context(mock.patch.object(restart, "start_row", side_effect=start))
                    _ = scope.enter_context(mock.patch.object(shutdown, "rename_send_notice", self.send_rename_notice))
                    _ = scope.enter_context(mock.patch.object(subprocess, "run", side_effect=capture_transport))
                    displays = RenameDisplays(row)
                    _ = scope.enter_context(displays.installed())
                    _ = scope.enter_context(mock.patch.object(herdr.Herdr, "agents", return_value=[]))
                    commands: list[subprocess.Popen[bytes]] = []
                    if running:
                        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                                   cwd=folder, stdin=subprocess.PIPE)
                        _ = scope.callback(process.communicate, timeout=TEST_HANG_GUARD_SECS)
                        commands.append(process)
                    reference = (str(row.id) if followup in {"custom branch staff id retry", "custom branch lost recovery"}
                                 else row.name)
                    result = self.invoke(["rename", reference, "gamma"])
                    self.assert_ok(result)
                    if running:
                        self.assertEqual(stopped, [])
                        self.assertEqual(started, [])
                        self.assertIsNone(commands[0].poll())
                        self.assertEqual({message[0] for message in messages}, {str(row.id), str(worker.id)})
                        self.assertEqual(len(messages), 2)
                        self.assertTrue(all("gamma" in message[1] for message in messages), messages)
                        self.assertTrue(all(message[2] == "agents rename" for message in messages), messages)
                        self.assertIn("folder and branch", result.stdout)
                        self.assertEqual(staff.by_id(row.id), replace(row, name="gamma", former_names=(*row.former_names, row.name)))
                        self.assertEqual(self.git("branch", "--show-current", cwd=folder), original_branch)
                        self.assertEqual((displays.pane, displays.tab), ("gamma", "gamma"))
                        _ = commands[0].communicate(timeout=TEST_HANG_GUARD_SECS)
                        if followup == "custom branch staff id retry":
                            retry = self.invoke(["rename", str(row.id), "gamma"])
                            self.assert_ok(retry)
                            self.assertEqual(retry.stdout.splitlines()[-1], "done")
                            self.assertEqual((stopped, started), ([], []))
                        elif followup == "custom branch lost recovery":
                            path = unit_move.rename_move_path(row.id)
                            saved = unit_move.json_object(unit_move.read_json(path))
                            fields = dict(saved)
                            del fields["source_branch"]
                            unit_move.write_json(path, fields)
                            retry = self.invoke(["rename", str(row.id), "gamma"])
                            self.assertEqual(retry.returncode, 1)
                            self.assertIn("the pending rename record is invalid", retry.stderr)
                            self.assertIn(str(path), retry.stderr)
                            self.assertNotIn("unchanged", retry.stdout)
                            self.assertEqual(staff.by_id(row.id), replace(row, name="gamma", former_names=(*row.former_names, row.name)))
                            self.assertTrue(folder.is_dir())
                            self.assertFalse(destination.exists())
                            self.assertEqual(self.git("branch", "--show-current", cwd=folder), "feature")
                            unit_move.write_json(path, saved)
                            self.assert_ok(self.invoke(["rename", str(row.id), "gamma"]))
                            self.assertEqual((stopped, started), ([], []))
                        elif followup.endswith("pending folder move"):
                            reference = row.name if followup != "pending folder move" else str(row.id)
                            self.assert_ok(self.invoke(["rename", reference, "gamma"]))
                        else:
                            self.assert_ok(self.rename())
                        self.assertEqual(len(messages), 2)
                    self.assertEqual(staff.snapshot().by_id(row.id), staff.StaffRow(
                        row.id, "unit", "gamma", row.parent, current_session=row.id,
                        worktree=staff.PresentWorktree("natedev", destination), doc=row.doc,
                        unit_type=staff.UnitDetails("direct"), former_names=(*row.former_names, row.name)))
                    self.assertEqual(staff.snapshot().by_id(worker.id), worker)
                    self.assertEqual(self.git("branch", "--show-current", cwd=destination), final_branch)
                    if followup == "rename again with pending notice":
                        self.assertEqual([message[0] for message in messages], [str(worker.id)])
                        self.assert_ok(self.invoke(["rename", str(row.id), "omega"]))
                        self.assertEqual({message[0] for message in messages if "omega" in message[1]},
                                         {str(row.id), str(worker.id)})
                        self.assertEqual(len(messages), 3)
                        settled = self.invoke(["rename", str(row.id), "omega"])
                        self.assertEqual((settled.returncode, settled.stdout, settled.stderr),
                                         (0, "unchanged\n", "1 worker name unchanged: no qualified prefix for omega\n"))
                        self.assertEqual(len(messages), 3)
                        continue
                    if followup == "first notice timeout":
                        self.assertEqual([message[0] for message in messages], [str(worker.id)])
                        self.assertIn("anomaly:", result.stderr)
                        self.assertIn(str(row.id), result.stderr)
                        self.assertEqual(len(result.stderr.splitlines()), 1)
                        self.assert_ok(self.rename())
                        self.assertEqual([message[0] for message in messages], [str(worker.id), str(row.id)])
                    rerun = self.rename()
                    self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr),
                                     (0, "unchanged\n", "1 worker name unchanged: no qualified prefix for gamma\n"))
                    if followup == "document rename after promotion":
                        self.assertIsInstance(row.parent, staff.ReportsTo)
                        assert isinstance(row.parent, staff.ReportsTo)
                        document = destination / "docs/plans/alpha.md"
                        self.write(document, document.read_text() + "\n".join((
                            "", "## Production Context", "",
                            f"- **Merge branch:** `{final_branch}`", "",
                        )))
                        content = document.read_bytes()
                        promoted = staff.promote_unit(row.id, name="gamma", parent=row.parent.id,
                            doc=staff.LiveDoc("natedev", document),
                            showrunner_log=staff.ShowrunnerLog(Path("production.log")))
                        with mock.patch.dict(os.environ, self.env, clear=True):
                            _ = production_admission.capture_rollout_inventory([promoted.id])
                        new_document = document.with_name("omega.md")
                        moved = self.invoke(["rename", str(promoted.id), "omega", "--to-doc", str(new_document),
                                             "--to-branch", "promoted-omega"])
                        self.assert_ok(moved)
                        self.assertEqual(staff.by_id(row.id), replace(promoted, name="omega",
                            showrunner_log=staff.ShowrunnerLog(Path("omega-log.log")),
                            doc=staff.LiveDoc("natedev", new_document)))
                        self.assertEqual(new_document.read_bytes(), content)
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "promoted-omega")

    def test_uncommitted_work_between_phases_also_keeps_the_tip(self) -> None:
        worktree = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=worktree)
        self.write(worktree / "draft.md", "a new file\n")
        self.assert_ok(self.rename())
        new = self.rust / "claude-demo-gamma"
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=new), tip)
        self.assertEqual((new / "draft.md").read_text(), "a new file\n")

    def test_a_mid_phase_rename_keeps_the_commits_and_the_uncommitted_work(self) -> None:
        source = self.rust / "claude-demo-alpha"
        self.write(source / "work.md", "phase work\n")
        _ = self.git("add", "work.md", cwd=source)
        _ = self.git("commit", "-m", "checkpoint: phase 1", cwd=source)
        tip = self.git("rev-parse", "HEAD", cwd=source)
        self.write(source / "work.md", "phase work\nmore, not committed\n")
        self.write(source / "draft.md", "a new file\n")
        plan = (source / "docs/plans/alpha.md").read_bytes()
        self.assert_ok(self.rename())
        destination = self.rust / "claude-demo-gamma"
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "demo-gamma")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), tip)
        self.assertEqual((destination / "work.md").read_text(), "phase work\nmore, not committed\n")
        self.assertEqual((destination / "draft.md").read_text(), "a new file\n")
        self.assertEqual((destination / "docs/plans/alpha.md").read_bytes(), plan)


    def test_review_refuses_a_branch_that_differs_from_the_pending_move(self) -> None:
        from scripts.production import unit_move

        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        with saved_fixture(self.root) as restore:
            for pending_name in ("", "alpha"):
                with self.subTest(pending_name=pending_name):
                    restore()
                    _ = unit_move.prepare_rename(row, folder, "pending-branch", pending_name or row.name)
                    if not pending_name:
                        path = unit_move.rename_move_path(row.id)
                        fields = unit_move.json_object(unit_move.read_json(path))
                        fields["name"] = ""
                        unit_move.write_json(path, fields)
                    before = file_versions(self.root)
                    result = self.invoke(["rename", "alpha", "alpha", "--to-branch", "cargo-liner-handler"])
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("finish the pending rename to alpha" if pending_name else
                                  "the pending rename record is invalid", result.stderr)
                    self.assertEqual(file_versions(self.root), before)

    def test_to_branch_keeps_the_unit_name_and_folder_and_resumes_its_session(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.write(self.home / f".claude/projects/fixture/{row.current_session}.jsonl", "{}\n")
        session = FolderSessionFixture(row, live=True)
        with session.installed(), RenameDisplays(row).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "alpha", "--to-branch", "cargo-liner-handler"]))
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "cargo-liner-handler")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=folder), tip)
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "cargo-liner-handler"), tip)
        self.assertEqual(session.stops, [])
        self.assertEqual([resumed.id for resumed in session.starts], [])


@final
class FolderRenameTests(FolderRenameFixture):
    old_name: str = "port"
    new_name: str = "x"

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_rename_finishes_a_pending_folder_move_before_renaming_its_folder_and_branch(self) -> None:
        from dataclasses import replace
        from scripts.production import unit_move

        moved = self.source.with_name("staging-port")
        destination = moved.with_name("staging-x")
        real_git, publish, rename = unit_move.git, staff.set_worktree, staff.rename
        with saved_fixture(self.root) as restore:
            for point in ("complete", "folder move", "folder publication", "staff rename", "rename move", "rename branch", "rename publication"):
                with self.subTest(point=point):
                    restore()
                    displays = RenameDisplays(self.owner)
                    displays.pane = displays.tab = self.owner.name

                    interrupted = False

                    def stop_after(step: str) -> None:
                        nonlocal interrupted
                        if step == point and not interrupted:
                            interrupted = True
                            raise SystemExit(91)

                    def git(folder: Path, *arguments: str) -> str:
                        result = real_git(folder, *arguments)
                        if arguments[:2] == ("worktree", "move"):
                            stop_after("folder move" if folder == self.source else "rename move")
                        elif arguments[:2] == ("branch", "-m"):
                            stop_after("rename branch")
                        return result

                    def publish_worktree(identity: staff.StaffId,
                                         value: staff.PresentWorktree | staff.RemovedWorktree, *,
                                         expected: staff.PresentWorktree | staff.RemovedWorktree |
                                         staff.WorktreeUnfilled) -> staff.StaffRow:
                        result = publish(identity, value, expected=expected)
                        stop_after("folder publication" if value.path == moved else "rename publication")
                        return result

                    def rename_row(identity: staff.StaffId, name: str) -> staff.StaffRow:
                        result = rename(identity, name)
                        stop_after("staff rename")
                        return result

                    with FolderSessionFixture(self.owner, live=False).installed(), displays.installed():
                        with (mock.patch.object(unit_move, "git", side_effect=git),
                              mock.patch.object(staff, "set_worktree", side_effect=publish_worktree),
                              mock.patch.object(staff, "rename", side_effect=rename_row)):
                            try:
                                _ = unit_move.move_folder(self.owner.id, moved)
                            except SystemExit as error:
                                self.assertEqual(error.code, 91)
                                _ = unit_move.move_folder(self.owner.id, moved)
                            result = self.command()
                        if point not in ("complete", "folder move", "folder publication"):
                            self.assertEqual(result.returncode, 91, result.stdout + result.stderr)
                            result = self.command()
                        self.assertEqual((result.returncode, result.stderr), (0, ""))
                        self.assertEqual(result.stdout.splitlines()[-1], "done")
                        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="x", former_names=(self.owner.name,),
                            worktree=staff.PresentWorktree("natedev", destination)))
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "cargo-liner-x")
                        self.assertEqual((destination / "kept.txt").read_text(), "Keep this work.\n")
                        self.assertEqual((displays.pane, displays.tab), ("x", "x"))
                        before = file_versions(self.root)
                        commands = list(displays.commands)
                        rerun = self.command()
                        self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
                        self.assertEqual(file_versions(self.root), before)
                        self.assertEqual(displays.commands, commands)

    def test_same_name_with_unit_suffix_changes_nothing(self) -> None:
        from scripts.production import unit_move
        from scripts.agents import shutdown

        displays = RenameDisplays(self.owner)
        displays.pane = displays.tab = self.owner.name
        labels = displays.pane, displays.tab, displays.workspace
        before = file_versions(self.root)
        parent = staff.snapshot().parent_of(self.owner)
        assert parent is not None
        arguments = ["rename", f"{parent.name}/port-unit", "port"]
        with (FolderSessionFixture(self.owner, live=False).installed(), displays.installed(),
              mock.patch.object(unit_move, "move_folder", wraps=unit_move.move_folder) as move):
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                dict(os.environ), self.checkout)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "unchanged\n", ""))
        move.assert_not_called()
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-port")
        self.assertEqual((displays.pane, displays.tab, displays.workspace), labels)
        self.assertEqual(displays.commands, [])

    def test_finished_pending_rename_reports_done_then_unchanged(self) -> None:
        from dataclasses import replace

        renamed = staff.rename(self.owner.id, "x")
        _ = self.git("worktree", "move", str(self.source), str(self.destination))
        _ = self.git("branch", "-m", "cargo-liner-x", cwd=self.destination)
        renamed = staff.set_worktree(renamed.id, staff.PresentWorktree("natedev", self.destination),
                                    expected=renamed.worktree)
        displays = RenameDisplays(renamed)
        displays.pane = displays.tab = renamed.name
        with FolderSessionFixture(renamed, live=False).installed(), displays.installed():
            result = self.command()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(result.stdout.splitlines()[-1], "unchanged")
            self.assertEqual(staff.by_id(renamed.id), replace(self.owner, name="x", former_names=(self.owner.name,),
                worktree=staff.PresentWorktree("natedev", self.destination)))
            self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "cargo-liner-x")
            before = file_versions(self.root)
            rerun = self.command()
        self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
        self.assertEqual(file_versions(self.root), before)

    def test_displays_change_before_the_folder_and_branch(self) -> None:
        from scripts.production import unit_move

        displays = RenameDisplays(self.owner)
        events: list[str] = []
        real_git = unit_move.git

        def display(*arguments: str, **options: object) -> str:
            result = displays.run(*arguments, **options)
            events.append(arguments[0])
            return result

        def git(folder: Path, *arguments: str) -> str:
            if arguments[:2] == ("worktree", "move"):
                events.append("folder")
            elif arguments[:2] == ("branch", "-m"):
                events.append("branch")
            return real_git(folder, *arguments)

        with (FolderSessionFixture(self.owner, live=False).installed(), displays.installed(),
              mock.patch.object(herdr.Herdr, "run", side_effect=display),
              mock.patch.object(unit_move, "git", side_effect=git)):
            result = self.command()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(events, ["pane", "tab", "folder", "branch"])
        self.assertEqual((displays.pane, displays.tab), ("x", "x"))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "cargo-liner-x")
        self.assertEqual((self.destination / "kept.txt").read_text(), "Keep this work.\n")

    def test_same_name_writes_nothing_and_moves_nothing(self) -> None:
        from scripts.production import unit_move
        from scripts.agents import shutdown

        before = file_versions(self.root)
        with (mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
              mock.patch.object(unit_move, "move_folder") as move):
            result = self.command(new="port")
        self.assertEqual(result.returncode, 0, result.stderr)
        move.assert_not_called()
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-port")

    def test_new_name_preserves_the_folder_parent_and_branch_prefix(self) -> None:
        from dataclasses import replace
        from scripts.agents import shutdown

        with (FolderSessionFixture(self.owner, live=False).installed(),
              mock.patch.object(shutdown, "rename_repair_displays", return_value=False)):
            result = self.command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination, self.home / "rust/cargo-liner-x")
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "cargo-liner-x")
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="x", former_names=(self.owner.name,),
            worktree=staff.PresentWorktree("natedev", self.destination)))
        self.assertFalse((self.home / "worktrees/x").exists())

    def test_unmatched_folder_stays_and_reports_one_anomaly_while_branch_moves(self) -> None:
        from dataclasses import replace
        from scripts.agents import shutdown

        original = self.source
        self.source = original.with_name("unmatched")
        _ = self.git("worktree", "move", str(original), str(self.source))
        _ = staff.set_worktree(self.owner.id, staff.PresentWorktree("natedev", self.source),
                              expected=staff.PresentWorktree("natedev", original))
        with (FolderSessionFixture(self.owner, live=False).installed(),
              mock.patch.object(shutdown, "rename_repair_displays", return_value=False)):
            result = self.command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertTrue(result.stderr.startswith("anomaly:"), result.stderr)
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-x")
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="x", former_names=(self.owner.name,)))


@final
class StartupRenameTests(FolderRenameFixture):
    old_name: str = "startup"

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))
        _ = self.enterContext(mock.patch.object(shutdown, "rename_repair_displays", return_value=False))
        _ = fixture_unit_saved_name(self.owner, "startup-unit")

    def restore_startup_name(self) -> subprocess.CompletedProcess[str]:
        arguments = ["rename", str(self.owner.id), "startup"]
        return invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), self.checkout)

    def test_restore_startup_name_keeps_the_matching_folder_and_branch_quiet(self) -> None:
        result = self.restore_startup_name()

        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "done\n", ""))
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, former_names=("startup-unit",)))
        self.assertTrue(self.source.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-startup")
        self.assertIsNone(unit_move.pending_rename(self.owner.id))

    def test_restore_startup_name_reports_only_the_unmatched_folder(self) -> None:
        folder = self.source.with_name("unmatched")
        _ = self.git("worktree", "move", str(self.source), str(folder))
        location = staff.PresentWorktree(remote.local_machine(), folder)
        _ = staff.set_worktree(self.owner.id, location, expected=self.owner.worktree)

        result = self.restore_startup_name()

        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, "done\n", f"anomaly: folder {folder} does not end with -startup-unit\n"))
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, worktree=location, former_names=("startup-unit",)))
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "cargo-liner-startup")
        self.assertIsNone(unit_move.pending_rename(self.owner.id))


class UnitRenameSessionsTests(UnitRenameFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        bind_private_run_roots(self, self.root)
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_recordless_rename_keeps_the_staff_session_without_a_launch(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        panes: list[herdr.PaneIdentity] = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "t1",
             "label": "alpha", "session_id": row.current_session},
            {"pane_id": "w1:p2", "workspace_id": "w1", "terminal_id": "t2",
             "label": "other", "session_id": "unrelated-session"},
        ]
        def native_process(pane: str, kind: str, timeout: float, *,
                           pane_row: Mapping[str, object] | herdr.PaneNotRead = herdr.PANE_NOT_READ) -> herdr.NativeAgentProcess:
            del timeout, pane_row
            session = row.current_session if pane == "w1:p1" else "unrelated-session"
            identity = herdr.PaneSessionReport(session) if kind == "codex" else herdr.EnvironmentThread(session)
            return herdr.NativeAgentProcess(identity, "fixture-generation", {})

        with (mock.patch.object(herdr.Herdr, "panes", return_value=panes),
              mock.patch.object(herdr.Herdr, "native_pane_process", side_effect=native_process),
              mock.patch.object(herdr.Herdr, "retitle", return_value=True) as displays,
              mock.patch.object(herdr.Herdr, "start_agent") as launches):
            self.assert_ok(self.rename())
        displays.assert_called_once_with("w1:p1", "gamma")
        launches.assert_not_called()
        self.assertEqual(staff.by_id(row.id), replace(
            row, name="gamma", former_names=(row.name,),
            worktree=staff.PresentWorktree("natedev", self.rust / "claude-demo-gamma")))
