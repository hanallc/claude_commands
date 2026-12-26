"""Test the agents CLI with private staff rows and temporary repositories."""
from __future__ import annotations
import fcntl
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Sequence
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, cast, final, override
from unittest import mock
from scripts.accounts import accounts, role_map
from scripts.agents import set_model, shutdown_failures, shutdown_record, status_entry, test_stop_resume
from scripts.agents.shutdown import retirement_production_of
from scripts.copies import copies
from scripts.copies.workspace_test_support import registered_workspace
from scripts.herdr import pane_reader, herdr, pane_launch, worker_panes
from scripts.lib import atomic_file, build_folders, conf, merged_branch, models_registry, peer_reach, process_start, scratch
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import live_settings, main_push_lock, session_move
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import unchanged_profile, write_registry
from scripts.mac_test.mac_ssh_test_support import real_exit_codes
from scripts.message import roster, sessions
from scripts.production import showrunners, staff, staff_test_support, unit_config, add_unit, the_list, update_registration
from scripts.production.cli_fixture import ImmutableGitSeed
from scripts.production.production_doc import read_production
from scripts.production.staff import StaffId
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, StaffTestCase, fixture_runtime_id
from scripts.agents import (
    shutdown, remote, stop_resume, restart, unit_retirement, pane_record, producer_lifecycle, producer_transfer,
)
from scripts.agents.stop_results import StopResult
from scripts.worktree import worktree_links, worktree_records, worktrees
from scripts.agents.shutdown_cli_test_support import (
    DIRECTOR as DIRECTOR, RUN_COMMAND, RetireUnitFixture, SEAT, git, session, setUpModule as setUpModule,
    shutdown_fixture_configuration, write_shutdown_fixture_setting,
)


class AgentsUsageTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        _ = self.enterContext(real_exit_codes())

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
            self.assertTrue(unit_retirement.unit_machine_is_local(host))
            return nullcontext()

        def run_ssh(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:6], ["ssh", *peer_reach.ssh_options(), "mac"])
            command = shlex.split(argv[6].partition(";")[0])
            self.assertEqual(command[-6:],
                ["resume", "--here", "--why=retry after exit", "--to=claude 4", "--", row.id])
            with (mock.patch.object(shutdown, "local_machine", return_value=host),
                  mock.patch.object(unit_retirement, "local_machine", return_value=host),
                  mock.patch.object(shutdown, "other_machine", return_value="natedev"),
                  mock.patch.object(unit_retirement, "other_machine", return_value="natedev")):
                code, output, errors = self.invoke(command[2:])
            self.assertEqual((code, errors), (0, ""))
            return subprocess.CompletedProcess(argv, 0, output + f"rc={code}\n", "")

        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.dict(os.environ, shutdown_fixture_configuration(Path(folder))),
              mock.patch.object(shutdown, "local_machine", return_value="natedev"),
              mock.patch.object(unit_retirement, "local_machine", return_value="natedev"),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(unit_retirement, "other_machine", return_value="mac"),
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
              mock.patch.object(unit_retirement, "local_machine", return_value="natedev"),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(unit_retirement, "other_machine", return_value="mac"),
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

        def restore_worker(_parent: StaffId, *, only: frozenset[StaffId], worker_hold: worker.WorkerHold,
                           report: worker.RestoreReport) -> worker.ExitCode:
            self.assertIs(worker_hold, worker.WorkerHold.END)
            identity, = only
            report.running[identity] = worker_panes.OpenWorker(child, "w1:p2", "t2", herdr.AgentStatus.WORKING)
            report.elapsed[identity] = 0.1
            return worker.ExitCode.OK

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
                      mock.patch.object(unit_retirement, "local_machine", return_value="natedev"),
                      mock.patch.object(shutdown, "other_machine", return_value="mac"),
                      mock.patch.object(unit_retirement, "other_machine", return_value="mac"),
                      mock.patch.object(remote, "other_machine", return_value="mac"),
                      mock.patch.object(herdr, "reboot_lock", return_value=nullcontext()),
                      mock.patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((parent, child))),
                      mock.patch.object(staff, "backend", return_value=staff.CodexBackend(Path(folder))),
                      mock.patch.object(worker, "restore", side_effect=restore_worker) as restore,
                      mock.patch.object(stop_resume, "resume") as resume,
                      mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                          ["ssh"], 0, "p40-tooltip: restored under alpha\nrc=0\n", "")) as ssh):
                    code, output, errors = self.invoke(["resume", child.id])
                self.assertEqual((code, errors), (0, ""))
                self.assertIn("p40-tooltip: restored under alpha", output)
                self.assertEqual(len(output.splitlines()), 1)
                self.assertEqual(ssh.call_count, calls)
                if calls:
                    restore.assert_not_called()
                    self.assertEqual(shlex.split(cast(list[str], ssh.call_args.args[0])[6].partition(";")[0])[-2:],
                                     ["--", child.id])
                else:
                    self.assertIn("is up on Codex, account unknown", output)
                    restore.assert_called_once_with(parent.id, only=frozenset({child.id}),
                                                    worker_hold=worker.WorkerHold.END, report=mock.ANY)
                resume.assert_not_called()

    def test_remote_worker_resume_returns_the_worker_failure(self) -> None:
        from scripts.production import worker

        parent = staff.StaffRow(StaffId("unit-row"), "unit", "alpha", staff.StaffRoot(),
            current_session=StaffId("alpha-session"), worktree=staff.PresentWorktree("mac", Path("/fixture/alpha")),
            unit_type=staff.UnitDetails("direct"))
        child = staff.StaffRow(StaffId("worker-row"), "worker", "writer", staff.ReportsTo(parent.id),
                               current_session=StaffId("worker-session"))

        def fail(_parent: StaffId, *, report: worker.RestoreReport, **_options: object) -> worker.ExitCode:
            report.failures[child.id] = child.name, "session did not start"
            return worker.ExitCode.UNCERTAIN

        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.dict(os.environ, shutdown_fixture_configuration(Path(folder))),
              mock.patch.object(herdr, "reboot_lock", return_value=nullcontext()),
              mock.patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((parent, child))),
              mock.patch.object(shutdown, "other_machine", return_value="mac"),
              mock.patch.object(remote, "other_machine", return_value="mac"),
              mock.patch.object(worker, "restore") as restore):
            for effect, status, reason in ((fail, 8, "session did not start"),
                                           (ValueError("invalid restart record"), 2, "invalid restart record")):
                restore.side_effect = effect
                with mock.patch.object(unit_retirement, "unit_machine_is_local", return_value=True):
                    code, output, errors = self.invoke(["resume", "--here", "--", child.id])
                reply = subprocess.CompletedProcess(["ssh"], 0, f"{output}rc={code}\n", errors + "transport warning\n")
                with (mock.patch.object(unit_retirement, "unit_machine_is_local", return_value=False),
                      mock.patch.object(subprocess, "run", return_value=reply)):
                    self.assertEqual(self.invoke(["resume", child.id]), (status, "", f"writer: {reason}\n"))
                restore.assert_called_once()
                restore.reset_mock()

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
            (["units", "sol", "high", "--account", "codex2", "--preview-id", "fixture-preview"],
             "Use --account with --dry-run, with MODEL, or with the --request-id and --preview-id of a saved move"),
            (["units", "--member", identity, "--account", "codex2", "--dry-run"],
             "the following arguments are required: MODEL"),
            (["units", "--member", test_id, "--account", "codex2", "--dry-run"],
             "the following arguments are required: MODEL"),
            (["units", "sol", "--member", identity, "--account", "codex2", "--request-id", "request", "--preview-id", "preview"],
             "Use --account with --dry-run, with MODEL, or with the --request-id and --preview-id of a saved move"),
            (["units", "sol", "--member", test_id, "--account", "codex2", "--request-id", "request", "--preview-id", "preview"],
             "Use --account with --dry-run, with MODEL, or with the --request-id and --preview-id of a saved move"),
            (["units", "sol", "--member", "live-option-unit", "--account", "codex2", "--request-id", "request", "--preview-id", "preview"],
             "Use --account with --dry-run, with MODEL, or with the --request-id and --preview-id of a saved move"),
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
        self.check_producer_switch("i1716-gomez-13-peer-producer")

    def test_set_model_with_an_account_moves_a_test_producer(self) -> None:
        self.check_producer_switch("i1716-gomez-13-account-producer", "--account", "codex1")

    def test_set_model_with_an_account_moves_a_live_producer(self) -> None:
        from scripts.agents.test_set_model import SetModelTests
        from scripts.lib.fixture_test_support import set_up_fixture

        fixture = set_up_fixture(self.addCleanup, SetModelTests())
        with fixture.live_move_world("producer", "claude") as (world, _key):
            code, output, errors = self.invoke(["set-model", "producer", "sol", "high", "--member", world.member.id,
                                                "--account", world.account("codex").label])
            self.assertEqual(code, 0, errors or output)
            self.assertEqual(cast(set_model.ModelPreview, json.loads(output)).get("status"), "confirmed", output)
            world.assert_settled(world.row.current_session, "codex")
            self.assertEqual(world.launches[-1].home, staff.SessionHome(world.account("codex").home))

    def test_set_model_accepts_the_open_move_command_of_a_group(self) -> None:
        from scripts.accounts import moves
        from scripts.agents.test_set_model import SetModelTests
        from scripts.lib.fixture_test_support import set_up_fixture

        fixture = set_up_fixture(self.addCleanup, SetModelTests())
        with fixture.live_move_world("producer", "claude") as (world, _key):
            scope, target = moves.ProfileMoveScope("workers"), moves.ProfileMoveTarget("sol", "high", "codex1")
            operation = "a" * 32
            request = moves.MemberMoveRequest(operation, "fixture revision", "codex1", moves.ProfileFamilyMove.SWITCH)
            with moves.claim_profile_submission("group-request", moves.profile_submission_inputs(scope, target), "group-preview",
                                                "{}", operation_id=operation):
                text = stop_resume.open_move_refusal(world.member, request)
            command = text.split("`")[1]
            self.assertEqual(command, "agents set-model workers sol high --account codex1 "
                                      + "--request-id group-request --preview-id group-preview")
            report = cast(set_model.ModelPreview, cast(object, {"status": "confirmed"}))
            with mock.patch.object(set_model, "apply_move", return_value=moves.ProfileMoveResult(report, 0)) as apply:
                code, output, errors = self.invoke(command.split()[1:])
            self.assertEqual(code, 0, errors or output)
            apply.assert_called_once_with("group-preview", "group-request", scope=scope, target=target, pilot=True)

    def check_producer_switch(self, name: str, *options: str) -> None:
        from scripts.lib.conf_fixture import APPROVED_MODEL_PROFILES
        from scripts.lib.fixture_test_support import set_up_fixture

        configuration = test_stop_resume.profile_switch_configuration()
        fixture = set_up_fixture(self.addCleanup, test_stop_resume.StopResumeTests(configuration=configuration))
        machine = remote.local_machine()
        member = fixture_member("test_producer", name=name, worktree=staff.PresentWorktree(machine, fixture.root))
        member = staff.set_home(member.id, staff.SessionHome(fixture.root / ".claude3"))
        member = staff.publish_owner(member, member.current_session, "claude", machine,
                                     started_at=datetime.now(timezone.utc))
        self.assertIsInstance(member.run, staff.NoRun)
        registry = models_registry.registry_path()
        _ = write_registry(registry, {"roles": {f"producer.{name}": "claude:opus:high"}},
                           base_text=registry.read_text() + APPROVED_MODEL_PROFILES)
        fixture.select_launch_account("workers", "codex1")
        fixture.set_test_accounts()
        account = accounts.CodexWorkersAccount("codex1", fixture.root / ".codex1")
        peer = test_stop_resume.ProfileSwitchRevision(self)
        with (peer.connected((member,)), mock.patch.object(accounts, "check_profile_switch_account", return_value=account)):
            code, output, errors = self.invoke(["set-model", "producers", "gpt-test", "high", "--member", name, *options])
            self.assertEqual(code, 0, errors or output)
            report = cast(set_model.ModelPreview, json.loads(output))
            self.assertEqual(report.get("status"), "confirmed", report)
            self.assertEqual(peer.preflight_attempts, [frozenset({member.id})])
            _ = peer.assert_revision(report.get("operation_id", ""), (member,))
            published = staff.authority_snapshot().by_id(member.id)
            assert published is not None
            self.assertIsInstance(published.run, staff.NoRun)
            self.assertEqual(models_registry.member_family(published), "codex")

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
        _ = write_registry(registry, {"roles": {f"producer.{name}": "claude:opus:high"}},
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
        for name in ("i1716-gomez-2-cli-account", "live-cli-account"):
            with self.subTest(name=name):
                self.check_account_submission(name)

    def check_account_submission(self, name: str) -> None:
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
        home = fixture.root / ".claude1"
        row = replace(fixture.member(name), id=staff.native_id(fixture_runtime_id(name + "-staff")),
                      home=staff.SessionHome(home),
                      current_session=staff.native_id(fixture_runtime_id(name + "-source")),
                      ownership=staff.RecordedOwnership(1, "claude", remote.local_machine()))
        _ = fixture.row(name, FakePane("claude", "Fixture history", status="Opus 5.5 high",
                                       conversation=row.current_session), member=row)
        destination = accounts.NamedAccount("claude2", fixture.root / ".claude2")
        operations: list[str] = []
        prove = False
        observed_home = destination.dir

        def account_source(_identity: str, _name: str) -> tuple[Literal["claude"], dict[str, str], list[str]]:
            return "claude", {"CLAUDE_CONFIG_DIR": str(home)}, ["--model", "claude-opus-5-5", "--effort", "high"]

        def move_native(_ids: list[str], target: str, *, operation: str, **_options: object) -> list[stop_resume.ClaudeUp]:
            nonlocal home, row
            operations.append(operation)
            home = destination.dir
            row = replace(row, home=staff.SessionHome(home))
            return [stop_resume.ClaudeUp(row.current_session, name, target)]

        def native_process(_pane: str, _family: str, _timeout: float, *,
                           pane_row: object = None) -> pane_reader.NativeAgentProcess:
            del pane_row
            thread = row.current_session if prove else "fixture-unproved"
            return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(thread), "fixture-start",
                                            {"CLAUDE_CONFIG_DIR": str(observed_home)})

        arguments = ("producers", "--member", row.name, "--account", "claude2", "--request-id", name)
        choice = accounts.PickReason("claude2", accounts.NoWindow(), accounts.NoWindow(), "ready")
        capacity = accounts.ProfileAccountCapacity("claude2", (choice,))
        with (mock.patch.object(accounts, "check_profile_switch_account", return_value=destination),
              mock.patch.object(accounts, "profile_account_capacity", return_value=capacity),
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
                changed = replace(changed, home=staff.SessionHome(home))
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
                             ("claude2", {"family": "claude", "model": "claude-opus-5-5", "effort": "high"}))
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
        profiles = conf_fixture.APPROVED_MODEL_PROFILES.replace("unit=claude:opus:xhigh", "unit=claude:opus:high")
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


STOP_SESSION = stop_resume.stop


class NamedModelCommandTests(StaffTestCase):
    def test_document_roles_refuse_a_named_model_edit_for_an_unlisted_member(self) -> None:
        _ = fixture_list_producer()
        registry = write_registry(self.root / "models.conf", {"roles": {"producer": "claude:opus:high"}})
        before = registry.read_bytes()
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}):
            for role, selector, flags in (("designer", "fixture-i1716-design-5", []),
                                          ("reviewer", "fixture-i1716-review-5", ["--dry-run"])):
                with self.subTest(role=role, selector=selector), redirect_stderr(io.StringIO()) as errors:
                    status = shutdown.main(["set-model", role, "opus", "high", "--member", selector, *flags])
                    self.assertEqual(status, 2)
                    self.assertIn("--member requires a test role", errors.getvalue())
                    self.assertEqual(registry.read_bytes(), before)


class RetiredTestStateTests(StaffTestCase):
    def test_individual_worker_retirement_removes_its_named_profile_and_pin(self) -> None:
        from scripts.accounts import moves
        from scripts.lib import registry_rows

        _, unit, first = self.tree()
        second = fixture_member("worker", name="offline", parent=unit.id)
        for worker, available in ((first, True), (second, False)):
            key = f"worker.{worker.id}"
            registry = write_registry(self.root / "retire.conf", {"roles": {key: "claude:sonnet:high"}})
            with (self.subTest(available=available), mock.patch.object(staff, "require_stopped"),
                  mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
                  mock.patch.object(role_map, "is_role_map_host", return_value=True),
                  mock.patch.object(shutdown_record, "record_path", return_value=self.root / "restart.json")):
                _ = moves.pin_member(worker.id, "showrunners", "claude3", test_member=False)
                shutdown_record.save([unit.id, worker.id])
                with (mock.patch.object(role_map, "is_role_map_host", return_value=available),
                      mock.patch.object(shutdown, "other_machine", return_value="mac"),
                      mock.patch.object(unit_retirement, "other_machine", return_value="mac"),
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(staff.retire(worker.id), worker)
                self.assertIsNone(staff.by_id(worker.id))
                self.assertEqual(shutdown_record.read(), [unit.id])
                saved = registry_rows.values(registry.read_text())
                if available:
                    self.assertNotIn(("roles", key), saved)
                    groups = cast(dict[str, dict[str, object]], json.loads(role_map.groups_file().read_text()))
                    self.assertNotIn(worker.id, groups[role_map.LIVE_MEMBER_PINS])
                else:
                    self.assertEqual(saved["roles", key], "claude:sonnet:high")
                    line, = errors.getvalue().splitlines()
                    self.assertIn(worker.name, line)
                    self.assertIn("authority is unavailable", line)
                    self.assertIn("model row stays", line)
                    self.assertIn(f"Run agents retire {worker.id}.", line)
                    self.assertEqual(shutdown.main(["retire", worker.id]), 0)
                    self.assertNotIn(("roles", key), registry_rows.values(registry.read_text()))
                    groups = cast(dict[str, dict[str, object]], json.loads(role_map.groups_file().read_text()))
                    self.assertNotIn(worker.id, groups[role_map.LIVE_MEMBER_PINS])

    def test_prune_reports_the_recovery_command_once(self) -> None:
        from scripts.accounts import moves

        for reason in ("The model registry kept changing.", "The model registry disappeared."):
            message = f"{reason} Run agents prune-test-state."
            with (self.subTest(reason=reason),
                  mock.patch.object(role_map, "is_role_map_host", return_value=True),
                  mock.patch.object(moves, "test_pin_members", return_value=frozenset()),
                  mock.patch.object(models_registry, "remove_retired_models", side_effect=OSError(message))):
                with self.assertRaises(staff.StaffRefused) as refusal:
                    shutdown.cleanup_retired_test_state()
                self.assertEqual(str(refusal.exception), f"test retirement cleanup is incomplete: {message}")

    def test_retiring_a_test_producer_removes_its_override_and_pins(self) -> None:
        keeper = fixture_member("producer", name="morty")
        _ = self.enterContext(mock.patch.object(staff, "list_keeper_id", return_value=keeper.id))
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
              mock.patch.object(producer_lifecycle, "_protect_list_producer")):
            self.check_cleanup(member, ["retire", member.name], retry=True)
        self.assertIsNone(staff.authority_snapshot().by_id(member.id))

    def test_prune_keeps_a_named_override_without_staff_evidence(self) -> None:
        member = replace(fixture_member("producer", name="live-source"),
                         kind="test_producer", id=staff.native_id(fixture_runtime_id("absent-test-producer")),
                         name="i1716-absent-producer")
        self.check_cleanup(member, ["prune-test-state"], keep_profile=True)

    def test_prune_removes_an_absent_test_producer_override_and_keeps_a_live_namesake(self) -> None:
        removed = fixture_member("test_producer", name="removed-producer")
        shared = fixture_member("test_producer", name="shared-producer")
        with mock.patch.object(staff, "require_stopped"):
            self.assertEqual(staff.retire(removed.id), removed)
            self.assertEqual(staff.retire(shared.id), shared)
        live = fixture_member("producer", name=shared.name)
        profile = "claude:opus:high"
        kept = {f"producer.{live.name}": profile}
        registry = write_registry(self.root / "models.conf", {
            "roles": {**kept, f"producer.{removed.name}": profile},
        }, replace_sections=("roles",))
        groups = self.root / "groups.json"
        _ = groups.write_text("{}")
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
              mock.patch.object(role_map, "groups_file", return_value=groups),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
            self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"], kept)
            remaining = staff.authority_snapshot().retired_test_model_keys
            self.assertNotIn(f"producer.{removed.name}.model", remaining)
            self.assertIn(f"producer.{live.name}.model", remaining)

            # A live launch can save a profile before it has a staff row.
            restored = {**kept, f"producer.{removed.name}": "claude:sonnet:high"}
            _ = write_registry(registry, {"roles": restored}, replace_sections=("roles",))
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
            self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"], restored)

    def test_prune_clears_absent_keys_and_retries_after_a_staff_write_failure(self) -> None:
        removed = fixture_member("test_producer", name="removed-profile")
        missing = fixture_member("test_producer", name="missing-profile")
        with mock.patch.object(staff, "require_stopped"):
            _ = staff.retire(removed.id)
            _ = staff.retire(missing.id)
        removed_key = f"producer.{removed.name}.model"
        missing_key = f"producer.{missing.name}.model"
        registry = write_registry(self.root / "models.conf", {"roles": {removed_key.removesuffix(".model"): "claude:opus:high"}})
        environment = {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}
        with mock.patch.dict(os.environ, environment):
            with (mock.patch.object(staff, "clear_retired_test_model_keys", side_effect=OSError("staff write failed")),
                  self.assertRaisesRegex(OSError, "staff write failed")):
                models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assertEqual(staff.authority_snapshot().retired_test_model_keys, {removed_key, missing_key})
            self.assertNotIn(removed_key.removesuffix(".model"), models_registry.parse_registry(registry.read_text()).get("roles", {}))

            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
            self.assertFalse(staff.authority_snapshot().retired_test_model_keys)
            live_profiles = {removed_key.removesuffix(".model"): "claude:opus:high",
                             missing_key.removesuffix(".model"): "claude:sonnet:high"}
            _ = write_registry(registry, {"roles": live_profiles}, replace_sections=("roles",))
            models_registry.remove_retired_models(None, frozenset(), pilot_reserved=add_unit.pilot_profile_reserved)
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"], live_profiles)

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
              mock.patch.object(unit_retirement, "retirement_run", return_value=subprocess.CompletedProcess([], 0)),
              mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(self.root / "shutdown")}),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            for row in (removed, shared):
                token = "a" * 32
                original = staff.authority_snapshot()
                staff.remove_showrunner_for_retirement(row, (), token)
                members = shutdown.ShowrunnerCleanupMembers(row, token, ())
                shutdown.save_showrunner_retirement(shutdown.CompletedShowrunnerCleanup(members))
                with (mock.patch.object(models_registry, "remove_retired_models", side_effect=OSError("registry unavailable")),
                      self.assertRaisesRegex(staff.StaffRefused, "Run agents prune-test-state")):
                    _ = shutdown.finish_showrunner_retirement(shutdown.CompletedShowrunnerCleanup(members), original)
            live = fixture_member("showrunner", name=shared.name)
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"],
                         dict.fromkeys(preserved, profile))
        self.assertEqual(staff.authority_snapshot().by_id(live.id), live)

    def test_prune_uses_the_retired_unit_kind_for_current_and_former_names(self) -> None:
        parent = fixture_member("test_showrunner", name="prune-test-parent")
        test = fixture_member("test_unit", name="fixture-original-pilot", parent=parent.id)
        live_parent = fixture_member("showrunner", name="prune-live-parent")
        live = fixture_member("unit", name="fixture-live-director", parent=live_parent.id)
        registry = write_registry(self.root / "models.conf")
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}):
            renamed_test = staff.rename(test.id, "fixture-renamed-pilot")
            renamed_live = staff.rename(live.id, "i1716-retired-live")
        self.assertEqual(renamed_live.kind, "unit")
        with mock.patch.object(staff, "_require_stopped"):
            staff.retire_unit(renamed_test)
            staff.retire_unit(renamed_live)

        profile = "claude:opus:high"
        kept = {f"unit.{renamed_live.name}": profile, "unit.i1716-unknown-pilot": profile}
        removed = {f"unit.{name}": profile for name in renamed_test.current_and_former_names}
        removed[f"unit.{parent.name}/{test.name}"] = profile
        _ = write_registry(registry, {"roles": {**kept, **removed}}, replace_sections=("roles",))
        groups = self.root / "groups.json"
        _ = groups.write_text("{}")
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "MODELS_CONFIG_PUBLISH": "0"}),
              mock.patch.object(role_map, "groups_file", return_value=groups),
              mock.patch.object(role_map, "is_role_map_host", return_value=True),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
        self.assertEqual(models_registry.parse_registry(registry.read_text())["roles"], kept)

    def test_prune_removes_only_worker_rows_with_test_pin_evidence(self) -> None:
        _ = fixture_member("producer", name="live-producer")
        test_id = staff.native_id(fixture_runtime_id("retired-test-worker"))
        unknown_id = staff.native_id(fixture_runtime_id("retired-unknown-worker"))
        registry = self.root / "models.conf"
        profiles = {"worker.implement": "codex:sol:high", f"worker.{unknown_id}": "codex:sol:high"}
        _ = write_registry(registry, {"roles": {**profiles, f"worker.{test_id}": "codex:sol:high"}},
                           replace_sections=("roles",))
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
                           replace_sections=("roles",))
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
                with mock.patch.object(models_registry, "remove_retired_models",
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


class RepositoryCleanupTests(unittest.TestCase):
    def test_exhausted_pool_reports_the_private_directory_cleanup_error(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "nested"
            root.with_suffix(".snapshot").mkdir()
            with mock.patch.object(RetireUnitFixture, "available_roots", [root]), ExitStack() as cleanup:
                pooled = RetireUnitFixture()
                pooled.restore_repository()
                _ = cleanup.callback(pooled.doCleanups)
                case = RetireUnitFixture()
                directory = tempfile.TemporaryDirectory()
                _ = cleanup.callback(directory.cleanup)
                with (mock.patch.object(tempfile, "TemporaryDirectory", return_value=directory),
                      mock.patch.object(case, "build_repository")):
                    case.restore_repository()
                self.assertEqual(case.root, Path(directory.name).resolve())
                error = PermissionError("Permission denied")
                with mock.patch.object(directory, "cleanup", side_effect=error), self.assertRaises(PermissionError) as caught:
                    case.doCleanups()
                self.assertIs(caught.exception, error)
                self.assertIn(str(case.root), " ".join(error.__notes__))
                self.assertEqual(case.available_roots, [])

    def test_nested_cleanup_reports_the_failed_path_and_withholds_the_root(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "nested"
            root.with_suffix(".snapshot").mkdir()
            with mock.patch.object(RetireUnitFixture, "available_roots", [root]):
                case = RetireUnitFixture()
                case.restore_repository()
                error = PermissionError(13, "Permission denied", str(root))
                with mock.patch("shutil.rmtree", side_effect=error), self.assertRaises(PermissionError) as caught:
                    case.doCleanups()
                self.assertIs(caught.exception, error)
                self.assertIn(str(root), str(caught.exception))
                self.assertEqual(case.available_roots, [])


@final
class ShowrunnerStateTests(unittest.TestCase):
    def test_retirement_checks_the_state_folder_in_bubblewrap(self) -> None:
        self.run_state_sandbox()

    def test_retirement_refuses_writable_bind_mounts(self) -> None:
        for mount in ("staff", "nested"):
            with self.subTest(mount=mount):
                self.run_state_sandbox(mount)

    def run_state_sandbox(self, mount: str = "") -> None:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            raise AssertionError("removal proof requires bwrap on PATH")
        with tempfile.TemporaryDirectory() as temporary:
            root = str(Path(temporary).resolve())
            script = ("import sys; from scripts.agents.test_shutdown_cli import ShowrunnerStateTests; "
                      "ShowrunnerStateTests().check_state_removal(sys.argv[1])")
            command = [bwrap, "--ro-bind", "/", "/", "--bind", root, root]
            if mount:
                source = Path(root) / fixture_runtime_id("live") / "list"
                target = Path(root) / fixture_runtime_id(mount)
                if mount == "nested":
                    target /= "list"
                source.mkdir(parents=True)
                target.mkdir(parents=True)
                command.extend(["--bind", str(source), str(target)])
            command.extend([
                "--setenv", "TMPDIR", root, "--setenv", "SHOWRUNNER_STATE_DIR", root,
                "--setenv", "SHUTDOWN_STATE_DIR", root, "--", sys.executable, "-c", script, mount,
            ])
            result = subprocess.run(command, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)

    def check_state_removal(self, mount: str) -> None:
        root = Path(os.environ["SHOWRUNNER_STATE_DIR"])
        live = StaffId(fixture_runtime_id("live"))
        neighbour = staff.StaffRow(live, "showrunner", "live", staff.StaffRoot(), current_session=live)
        keep = root / live / "list" / "keep"
        keep.parent.mkdir(parents=True, exist_ok=True)
        _ = keep.write_text("live")
        token = "a" * 32
        cases = (mount,) if mount else ("wrong kind", "present", "wrong token", "link", "path", "valid")
        for case in cases:
            identity = StaffId(fixture_runtime_id(case))
            folder = root / identity
            if case == "link":
                folder.symlink_to(root / live, target_is_directory=True)
            elif mount:
                exposed = folder if mount == "staff" else folder / "list"
                self.assertTrue((exposed / "keep").samefile(keep))
            else:
                folder.mkdir()
            if case == "path":
                identity = StaffId(f"{identity}/../{live}")
            row = staff.StaffRow(identity, "showrunner" if case == "wrong kind" else "test_showrunner",
                                 "example", staff.StaffRoot(), current_session=identity,
                                 doc=staff.LiveDoc("natedev", root / "example.md"))
            receipt = staff.ShowrunnerRetirementReceipt("b" * 32 if case == "wrong token" else token,
                                                        "natedev", (row.name,))
            rows = (neighbour, row) if case == "present" else (neighbour,)
            record = staff.StaffSnapshot(rows, retirement_cleanup={identity: receipt})
            saved = shutdown.CompletedShowrunnerCleanup(shutdown.ShowrunnerCleanupMembers(row, token, ()))
            if mount:
                shutdown.save_showrunner_retirement(saved)
            elif case == "valid":
                _ = shutdown_failures.reserve_notice_key(row.current_session)
            with (mock.patch.object(staff, "authority_snapshot", side_effect=[record, staff.StaffSnapshot((neighbour,))]),
                  mock.patch.object(shutdown, "showrunner_retirement_machine", return_value="natedev"),
                  mock.patch.object(unit_retirement, "unit_machine_is_local", return_value=True),
                  mock.patch.object(shutdown, "release_retirement_groups", return_value=True),
                  mock.patch.object(shutdown, "cleanup_retired_test_state"),
                  mock.patch.object(staff, "is_owner", return_value=True),
                  mock.patch.object(showrunners, "timer_name", return_value="timer"),
                  mock.patch.object(unit_retirement, "retirement_run", return_value=subprocess.CompletedProcess([], 0)),
                  mock.patch.object(staff, "finish_unit_retirement") as finish):
                if case == "valid":
                    self.assertTrue(shutdown.finish_showrunner_retirement(saved, record))
                    finish.assert_called_once()
                    self.assertFalse(shutdown_failures.any_active())
                else:
                    with self.assertRaises((OSError, ValueError, staff.StaffRefused), msg=case) as refused:
                        _ = shutdown.finish_showrunner_retirement(saved, record)
                    finish.assert_not_called()
                    if mount:
                        self.assertIsInstance(refused.exception, session_move.MoveRefused)
                        self.assertIn("another mount", str(refused.exception))
            if mount:
                self.assertEqual(shutdown.read_showrunner_retirement(row), saved)
                self.assertEqual(record.retirement_cleanup[identity], receipt)
            self.assertTrue(keep.is_file(), case)
            self.assertEqual(keep.read_text(), "live", case)
            self.assertEqual(folder.is_dir(), case != "valid", case)


@final
class RetireUnitTests(RetireUnitFixture):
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
        with mock.patch.object(shutdown, "retirement_retire", side_effect=OSError("fixture interrupted retirement")):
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

    def interrupted_showrunner_retirement(self) -> tuple[staff.StaffRow, Path]:
        document = self.checkout / "interrupted.md"
        _ = document.write_bytes(self.doc.read_bytes())
        owner = fixture_member("test_showrunner", name="interrupted", doc=staff.LiveDoc(remote.local_machine(), document))
        timer = Path(os.environ["NOTIFIER_STATE_DIR"]) / f"showrunner-{owner.id}"
        timer.mkdir(parents=True)
        _ = (timer / "conf").write_text(f"TARGET=session:{owner.id}\n", encoding="utf-8")
        with mock.patch.object(shutdown, "cleanup_retired_test_state", side_effect=OSError("fixture interruption")):
            code, output = self.retire(reference=owner.id)
        self.assertNotEqual(code, 0, output)
        self.assertIn("fixture interruption", output)
        self.assertIsInstance(shutdown.read_showrunner_retirement(owner), shutdown.CompletedShowrunnerCleanup)
        self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
        self.assertTrue(timer.is_dir())
        return owner, timer

    def shared_retirement_registry(self, *keys: str) -> Path:
        path = write_registry(self.checkout / "config/models.conf", {"roles": dict.fromkeys(keys, "claude:opus:high")})
        _ = git(self.checkout, "add", "config/models.conf")
        _ = git(self.checkout, "commit", "-qm", "Add the retirement profiles")
        _ = git(self.checkout, "push", "-q", "origin", "main")
        self.enterContext(mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(path), "MODELS_CONFIG_PUBLISH": "1",
            "MODELS_CONFIG_TIER_ONLY": "1", "XDG_STATE_HOME": str(self.root / "state")}))
        _ = self.enterContext(mock.patch.object(models_registry, "DEFAULT_PATH", path))
        return path

    def test_retry_removes_live_profiles_after_publication_fails(self) -> None:
        document = self.checkout / "retiring.md"
        _ = document.write_bytes(self.doc.read_bytes())
        owner = fixture_member("showrunner", name="retiring", doc=staff.LiveDoc(remote.local_machine(), document))
        _ = fixture_list_producer()
        folder = self.root / "retiring-producer"
        folder.mkdir()
        (folder / "handoff.md").touch()
        producer = fixture_member("producer", name="retiring-producer", doc=staff.LiveDoc("natedev", folder))
        cases = ((self.unit_staff_id, "unit.alpha/alpha"), (owner.id, "showrunner.retiring"),
                 (producer.id, "producer.retiring-producer"))
        path = self.shared_retirement_registry(*(key for _, key in cases))
        for identity, key in cases:
            with self.subTest(key=key), ExitStack() as context:
                if identity == producer.id:
                    _ = context.enter_context(mock.patch.object(producer_lifecycle, "_machinery_stop"))
                    _ = context.enter_context(mock.patch.object(staff, "require_stopped"))
                    _ = context.enter_context(mock.patch.object(update_registration, "question_records_for_document", return_value=[]))
                    _ = context.enter_context(mock.patch.object(the_list, "records", return_value=[]))
                    _ = context.enter_context(mock.patch.object(the_list, "require_no_open_producer_items", return_value=nullcontext()))
                with mock.patch.object(models_registry, "_fetch", side_effect=OSError("Offline")):
                    _, output = self.retire(reference=identity)
                self.assertIn("Offline", output)
                self.assertIn(f"Run agents retire {identity}.", output)
                self.assertNotIn("prune-test-state", output)
                self.assertIn(key, models_registry.parse_registry(path.read_text())["roles"])
                if identity == producer.id:
                    # The live file lost the row. Local main still has it.
                    _ = write_registry(path)
                code, output = self.retire(reference=identity)
                self.assertEqual(code, 0, output)
                self.assertNotIn(key, models_registry.parse_registry(path.read_text())["roles"])
                shared = git(self.checkout, "show", "origin/main:config/models.conf")
                self.assertNotIn(key, models_registry.parse_registry(shared)["roles"])
                self.assertEqual(git(self.checkout, "log", "-1", "--format=%s", "origin/main"),
                                 "config(models): remove retired model rows")

    def test_retire_of_a_cast_unit_removes_its_model_row(self) -> None:
        # A cast saves the live model of the session as unit.<name>.
        path = self.shared_retirement_registry("unit.alpha", "unit.other")
        code, output = self.retire(reference=self.unit_staff_id)
        self.assertEqual(code, 0, output)
        for text in (path.read_text(), git(self.checkout, "show", "origin/main:config/models.conf")):
            roles = models_registry.parse_registry(text)["roles"]
            self.assertNotIn("unit.alpha", roles)
            self.assertIn("unit.other", roles)

    def test_retire_during_a_merge_removes_the_test_profile_on_main(self) -> None:
        document = self.checkout / "merging.md"
        _ = document.write_bytes(self.doc.read_bytes())
        owner = fixture_member("test_showrunner", name="merging", doc=staff.LiveDoc(remote.local_machine(), document))
        key = f"showrunner.{owner.name}"
        path = self.shared_retirement_registry(key)
        with main_push_lock.merge_lock(self.checkout, "retirement-test"):
            code, output = self.retire(reference=owner.id)
            self.assertEqual(code, 0, output)
            self.assertNotIn(key, models_registry.parse_registry(path.read_text())["roles"])
            self.assertNotIn(owner.id, staff.authority_snapshot().retirement_cleanup)
            self.assertIn(key, git(self.checkout, "show", "origin/main:config/models.conf"))
            publication = live_settings.publish_in_merge(self.checkout)
            self.assertFalse(publication.failed, publication.lines)
        shared = git(self.root / "origin.git", "show", "main:config/models.conf")
        self.assertNotIn(key, models_registry.parse_registry(shared)["roles"])

    def test_retire_removes_only_the_test_showrunner_state(self) -> None:
        root = Path(os.environ["SHOWRUNNER_STATE_DIR"])
        pending = root / fixture_runtime_id("unpublished") / "add_showrunner.json"
        pending.parent.mkdir(parents=True)
        _ = pending.write_text('{"doc":"pending.md"}')
        for kind in ("showrunner", "test_showrunner"):
            document = self.checkout / f"{kind}.md"
            _ = document.write_bytes(self.doc.read_bytes())
            owner = fixture_member(kind, name=f"example-{kind}", doc=staff.LiveDoc(remote.local_machine(), document))
            folder = root / owner.id
            for name in ("session", "questions", "investigations", "list"):
                (folder / name).mkdir(parents=True)
                (folder / name / "entry").touch()
            code, output = self.retire(reference=owner.id)
            self.assertEqual(code, 0, output)
            self.assertEqual(pending.read_text(), '{"doc":"pending.md"}')
            if kind == "showrunner":
                self.assertTrue((folder / "list" / "entry").is_file())
            else:
                self.assertFalse(folder.exists())

    def test_prune_finishes_a_test_showrunner_retirement(self) -> None:
        owner, timer = self.interrupted_showrunner_retirement()
        folder = Path(os.environ["SHOWRUNNER_STATE_DIR"]) / owner.id
        folder.mkdir(parents=True, exist_ok=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(shutdown.main(["prune-test-state"]), 0, errors.getvalue())
        self.assertFalse(folder.exists())
        self.assertFalse(timer.exists())
        self.assertNotIn(owner.id, staff.authority_snapshot().retirement_cleanup)
        self.assertFalse(unit_retirement.retirement_journal(owner).exists())

    def test_retry_completes_test_showrunner_retirement(self) -> None:
        owner, timer = self.interrupted_showrunner_retirement()
        folder = Path(os.environ["SHOWRUNNER_STATE_DIR"]) / owner.id
        folder.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(session_move, "remove_tree", side_effect=OSError("state removal interrupted")):
            code, output = self.retire(reference=owner.id)
        self.assertNotEqual(code, 0, output)
        self.assertIn("state removal interrupted", output)
        self.assertFalse(timer.exists())
        self.assertTrue(folder.exists())
        self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
        self.assertTrue(unit_retirement.retirement_journal(owner).exists())
        code, output = self.retire(reference=owner.id)
        self.assertFalse(folder.exists())
        self.assertEqual(code, 0, output)
        self.assertNotIn(owner.id, staff.authority_snapshot().retirement_cleanup)
        self.assertFalse(unit_retirement.retirement_journal(owner).exists())
        self.assertFalse(timer.exists())

    def test_only_an_absent_retirement_journal_reports_missing_facts(self) -> None:
        owner, timer = self.interrupted_showrunner_retirement()
        journal = unit_retirement.retirement_journal(owner)
        other = staff.by_id(self.unit_staff_id)
        assert other is not None
        for text, reason in (
            ("{}", "no completed staff row"),
            ("{", "cannot read the retirement journal"),
            (json.dumps({"completed_row": other.to_json()}), "different staff ID"),
            (json.dumps({"completed_row": replace(other, id=owner.id).to_json()}), "expected showrunner"),
        ):
            with self.subTest(reason=reason):
                _ = journal.write_text(text, encoding="utf-8")
                code, output = self.retire(reference=owner.id)
                self.assertNotEqual(code, 0, output)
                self.assertNotIn("cleanup facts are missing", output)
                self.assertIn(reason, output)
                self.assertEqual(journal.read_text(), text)
                self.assertIn(owner.id, staff.authority_snapshot().retirement_cleanup)
                self.assertTrue(timer.is_dir())
        journal.unlink()
        code, output = self.retire(reference=owner.id)
        self.assertNotEqual(code, 0, output)
        self.assertIn(f"Cleanup is incomplete: the staff claim for {owner.id} remains, but the cleanup facts are missing.",
                      output.splitlines())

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

                def rename_before_removal(checked: unit_retirement.RetiringUnit, tips: merged_branch.BranchTips,
                                          targets: merged_branch.BranchTips, *,
                                          settings: conf.ConfigRead, proof: merged_branch.RetirementTargets) -> list[str]:
                    reasons = branch_refusals(checked, tips, targets, settings=settings, proof=proof)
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
                            _ = failures.enter_context(mock.patch.object(unit_retirement, "retirement_run", side_effect=fail_timer))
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
                journal = unit_retirement.retirement_journal(owner)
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

    def use_lagging_merge_branch(self, *, published: bool) -> str:
        base = git(self.root / "origin.git", "rev-parse", "main")
        _ = git(self.checkout, "switch", "-c", "integration", base)
        _ = git(self.checkout, "push", "origin", "integration")
        if published:
            _ = git(self.root / "origin.git", "update-ref", "refs/heads/main", "refs/heads/alpha-branch")
        else:
            _ = git(self.checkout, "update-ref", "refs/remotes/origin/main", "alpha-branch")
        _ = self.enterContext(mock.patch.object(shutdown, "retirement_production_of", retirement_production_of))
        return base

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

        for scenario in ("main only", "merge only", "merge with work", "neither branch", "work after publication"):
            with self.subTest(scenario=scenario):
                case = RetireUnitTests()
                case.setUp()
                try:
                    published = scenario != "neither branch"
                    base = case.use_lagging_merge_branch(published=published)
                    original = git(case.worktree, "rev-parse", "HEAD")
                    if scenario == "merge only":
                        _ = git(case.worktree, "merge", "--no-ff", "-qm", "Merge the old main", "main")
                    elif scenario == "merge with work":
                        _ = git(case.worktree, "merge", "--no-ff", "--no-commit", "main")
                        write_text_atomic(case.worktree / "work.txt", "Work in the merge\n")
                        _ = git(case.worktree, "commit", "-qam", "Keep the merge resolution")
                    elif scenario == "work after publication":
                        write_text_atomic(case.worktree / "work.txt", "Unpublished work\n")
                        _ = git(case.worktree, "commit", "-qam", "Continue the unit")
                    tip = git(case.worktree, "rev-parse", "HEAD")
                    code, output = case.retire()
                    case.assertEqual(git(case.checkout, "rev-parse", "refs/remotes/origin/main"), base if published else tip)
                    case.assertEqual(git(case.checkout, "rev-parse", "integration"), base)
                    case.assertEqual(git(case.root / "origin.git", "rev-parse", "integration"), base)
                    if scenario in ("main only", "merge only"):
                        case.assertEqual(code, 0, output)
                        case.assertNotIn("refused:", output)
                        case.assertIsNone(staff.by_id(case.unit_staff_id))
                        case.assertFalse(case.worktree.exists())
                        case.assertEqual(git(case.checkout, "branch", "--list", "alpha-branch"), "")
                        case.assertEqual(git(case.checkout, "ls-remote", "--heads", "origin", "alpha-branch"), "")
                    elif scenario == "merge with work":
                        case.assertEqual(code, 0, output)
                        case.assertIn(f"Retirement kept {case.worktree} and its branch refs: "
                                      + f"unmerged commits on alpha-branch: {tip}.", output)
                        case.assertIsNone(staff.by_id(case.unit_staff_id))
                        case.assertEqual(git(case.worktree, "rev-parse", "HEAD"), tip)
                        case.assertEqual(git(case.checkout, "rev-parse", "alpha-branch"), tip)
                        case.assertEqual(git(case.root / "origin.git", "rev-parse", "alpha-branch"), original)
                    else:
                        case.assertEqual(code, 1, output)
                        case.assertIn(f"refused: unmerged commits on alpha-branch: {tip}", output)
                        case.assertTrue(case.worktree.is_dir())
                        case.assertEqual(git(case.checkout, "rev-parse", "alpha-branch"), tip)
                        case.assertEqual(git(case.root / "origin.git", "rev-parse", "alpha-branch"), original)
                finally:
                    case.doCleanups()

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
        from scripts.accounts import moves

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
        registry = self.shared_retirement_registry()
        idle = fixture_member("worker", name="idle", parent=self.unit_staff_id)
        _ = moves.pin_member(idle.id, "showrunners", "claude3", test_member=False)
        with (mock.patch.object(models_registry, "save_registry", side_effect=AssertionError("Unexpected save")),
              mock.patch.object(models_registry, "_fetch", side_effect=AssertionError("Unexpected fetch")),
              mock.patch.object(models_registry, "_registry_publication_lock", side_effect=AssertionError("Unexpected lock")),
              mock.patch.object(worker_panes, "worker_run", return_value=self.run_folder),
              mock.patch.object(worker_panes, "observe", side_effect=observe),
              mock.patch.object(restart, "stop_row", side_effect=stop) as stops):
            with mock.patch.object(staff, "require_stopped"):
                self.assertEqual(staff.retire(idle.id), idle)
            groups = cast(dict[str, dict[str, object]], json.loads(role_map.groups_file().read_text()))
            self.assertNotIn(idle.id, groups[role_map.LIVE_MEMBER_PINS])
            unpinned = fixture_member("worker", name="unpinned", parent=self.unit_staff_id)
            with mock.patch.object(staff, "require_stopped"), unchanged_profile(self, registry):
                self.assertEqual(staff.retire(unpinned.id), unpinned)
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

    def test_retirement_keeps_the_busy_copy_and_removes_the_unit(self) -> None:
        with copies.standing(str(self.unit_staff_id), self.checkout, copies.CommittedSource("HEAD")) as tree:
            code, output = self.retire()
            self.assertEqual(code, 0, output)
            self.assertIsNone(staff.by_id(self.unit_staff_id))
            self.assertFalse(self.worktree.exists())
            self.assert_slot_held(tree)
            self.assertTrue(tree.exists())
        self.assertEqual(build_folders.build_folder_state(tree), "free")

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
                  mock.patch.object(unit_retirement, "unit_machine_is_local", return_value=False),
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
                    run = unit_retirement.retirement_git
                    def advance_after_local_delete(unit: unit_retirement.RetiringUnit, *args: str,
                                                   settings: conf.ConfigRead) -> subprocess.CompletedProcess[str]:
                        result = run(unit, *args, settings=settings)
                        if args[:3] == ("update-ref", "-d", ref):
                            case.assertEqual(args[3:], (tip,))
                            case.assertEqual(result.returncode, 0, result.stderr)
                            _ = git(origin, "update-ref", ref, advanced, tip)
                        return result

                    with mock.patch.object(unit_retirement, "retirement_git", side_effect=advance_after_local_delete):
                        code, output = case.retire()
                    case.assertEqual(code, 1, output)
                    case.assertIn("retirement is pending", output)
                    case.assertFalse(case.worktree.exists())
                    case.assertEqual(git(origin, "rev-parse", ref), advanced)
                finally:
                    case.doCleanups()

    def test_remote_retirement_settles_origin_after_checkout_removal(self) -> None:
        _ = self.enterContext(mock.patch.object(shutdown, "other_machine", return_value="mac"))
        _ = self.enterContext(mock.patch.object(unit_retirement, "other_machine", return_value="mac"))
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

                    run = unit_retirement.retirement_git

                    def finish_checkout(unit: unit_retirement.RetiringUnit, *args: str,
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

                    with mock.patch.object(unit_retirement, "retirement_git", side_effect=finish_checkout):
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
        key = "unit.alpha/alpha"
        path = self.shared_retirement_registry(key)
        with (mock.patch.object(models_registry, "_fetch", side_effect=OSError("fixture deferred profile write")),
              mock.patch.object(shutdown, "resume_retired_copy_cleanup",
                                return_value=shutdown.RetirementResult.COMPLETE) as cleanup):
            code, output = self.retire()
        cleanup.assert_called_once()
        self.assertEqual(code, 2, output)
        self.assertIn("fixture deferred profile write", output)
        self.assertIn(f"Run agents retire {row.id}.", output)
        code, output = self.retire(reference=row.id)
        self.assertEqual(code, 0, output)
        self.assertNotIn(key, models_registry.parse_registry(path.read_text())["roles"])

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

                    def change_local_authority(unit: unit_retirement.RetiringUnit, tips: merged_branch.BranchTips,
                                               targets: merged_branch.BranchTips, *,
                                               settings: conf.ConfigRead, proof: merged_branch.RetirementTargets) -> list[str]:
                        reasons = branch_refusals(unit, tips, targets, settings=settings, proof=proof)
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
            ("main only", ""),
            ("neither branch", "unmerged commits on alpha-branch (local)"),
            ("peer main only", ""),
            ("peer neither branch", "unmerged commits on alpha-branch (mac)"),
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
                    if scenario.endswith(("main only", "neither branch")):
                        _ = case.use_lagging_merge_branch(published=scenario.endswith("main only"))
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
                        elif scenario in ("peer unmerged", "peer main only", "peer neither branch"):
                            if scenario == "peer unmerged":
                                _ = git(case.checkout, "push", "-q", "origin", "main")
                            peer = case.root / "mac-checkout"
                            _ = git(case.root, "clone", "-q", "--branch", "alpha-branch", str(origin), str(peer))
                            if scenario == "peer unmerged":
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
                        _ = checks.enter_context(mock.patch.object(unit_retirement, "retirement_run", side_effect=run))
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
                            or cleanup_timeout or scenario in ("peer journal unlink fails", "peer main only")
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

    def test_retirement_refuses_a_failed_worktree_scan_before_inspecting_git_files(self) -> None:
        def fail_scan(argv: list[str], cwd: Path | None = None, *,
                      settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT
                      ) -> subprocess.CompletedProcess[str]:
            if argv[3:] == ["worktree", "list", "--porcelain", "-z"]:
                self.assertIsInstance(settings, conf.ConfigRead)
                return subprocess.CompletedProcess(argv, 128, f"worktree {self.root}\0\0", "scan failed")
            return self.fake_run(argv, cwd=cwd, settings=settings)

        with mock.patch.object(unit_retirement, "retirement_run", side_effect=fail_scan):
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
