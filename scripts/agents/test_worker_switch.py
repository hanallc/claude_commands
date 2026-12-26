"""Move a running worker between Claude and Codex with its open task."""
from __future__ import annotations

import html
import json
import os
import re
import shlex
import time
import unittest
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stderr, redirect_stdout, nullcontext
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from io import StringIO
from itertools import product
from pathlib import Path
from threading import Barrier, Event
from typing import cast, override
from unittest.mock import Mock, PropertyMock, patch
from uuid import uuid4

from scripts.accounts import accounts, moves, pane_moves, role_map, test_accounts
from scripts.agents import detached_results, detached_runs, member_launch, restart, set_model, shutdown, stop_results, stop_resume, worker_switch
from scripts.agents.test_set_model import OPUS_ID, SetModelTests
from scripts.direct import progress_history
from scripts.herdr import herdr, herdr_types, pane_launch, pane_reader, pass_notices, turn_end, worker_panes
from scripts.lib import file_lock, models_registry, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.conf_fixture import TEST_CONFIG_DEFAULTS
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.recorder_snapshot import OldRecorderState
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, send, switch_queue
from scripts.production import hold_registry, staff, worker, worker_admission
from scripts.production.staff_test_support import fixture_member
from scripts.production.worker_codes import ExitCode
from scripts.review_links import accounts_page, console, serve
from scripts.review_links.accounts_move_test_support import program_move, save_program_move
from scripts.whoami import agent_accounts, note_file, quota_alert, quota_state

NO_HOLD = staff.Active()
HOLDS: tuple[staff.Paused | staff.Exited, ...] = (staff.Paused("now", "user", "Fixture pause."), staff.Exited("now", "user", "Fixture exit."))
HELD_WORKERS: tuple[tuple[staff.NativeFamily, staff.Paused | staff.Exited], ...] = tuple(
    (family, hold) for family in ("codex", "claude") for hold in HOLDS)


class WorkerSwitchCommandTests(unittest.TestCase):
    """Run the set-model command against one live worker and its real pane, records and transcripts."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.models: SetModelTests = SetModelTests()
        self.fixture: test_accounts.PaneWorkerMoveTests = test_accounts.PaneWorkerMoveTests()
        self.prompts: list[str] = []
        self.previews: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.models = set_up_fixture(self.addCleanup, SetModelTests())
        self.fixture = self.models.pane_move_fixture(test_roles=False)
        with (self.fixture.root / "conf/shutdown.conf").open("a") as config:
            _ = config.write("# range: 1..300\nstart_seconds=2\n# range: 0..300\nstay_seconds=0\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.registry),
                                                                   "USER_ZONE": "UTC"})))
        self.models.write_cache("gpt-test")
        for label in ("claude1", "claude2"):
            home = self.fixture.account_home(label)
            home.mkdir(exist_ok=True)
            self.models.write_catalog(home, OPUS_ID)
        _ = (self.fixture.root / "conf/review_links.conf").write_text("# whole: 0..1440\naccounts_moves_shown_after_end_minutes=1\n")
        self.prompts, self.previews = [], {}

    @property
    def registry(self) -> Path:
        return self.fixture.root / "conf/models.conf"

    def worker(self, family: staff.NativeFamily, *, open_task: bool = True) -> staff.StaffRow:
        """Give the director one live worker that has an open task."""
        row = self.fixture.worker("writer", family=family)
        self.fixture.dispatch(row, status="active" if open_task else "completed")
        account = "claude1" if family == "claude" else "codex1"
        _ = write_registry(self.registry,
                           {"roles": {f"worker.{row.id}": "claude:opus:high" if family == "claude" else "codex:gpt-test:high"}}, update=True)
        at = datetime.now(timezone.utc).isoformat()
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture pool.", at))
        role_map.write_role_map(role_map.RoleMapChange("units", "claude1", "Fixture pool.", at))
        return staff.set_home(row.id, staff.SessionHome(self.fixture.account_home(account)))

    def current(self, row: staff.StaffRow) -> staff.StaffRow:
        current = staff.authority_snapshot().by_id(row.id)
        assert current is not None
        return current

    def transcript(self, row: staff.StaffRow) -> Path:
        backend = staff.backend(row)
        assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
        return worker_admission.transcript_source(row, backend)

    def write(self, row: staff.StaffRow, role: str, text: str) -> None:
        codex = isinstance(staff.backend(row), staff.CodexBackend)
        record: dict[str, object] = (
            {"type": "event_msg", "payload": {"type": "user_message" if role == "user" else "agent_message", "message": text}}
            if codex else {"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}})
        record["timestamp"] = datetime.now(timezone.utc).isoformat()
        with self.transcript(row).open("a") as stream:
            _ = stream.write(json.dumps(record) + "\n")

    @contextmanager
    def connected(self, row: staff.StaffRow) -> Generator[None]:
        world = self.fixture.world

        def stop(identity: str, _family: str, **_options: object) -> stop_resume.Stopped | stop_results.NotRunning:
            found = [(pane, pid) for pane, (pid, _, _) in world.foreground.items()
                     if world.processes[pid].current_identity == identity]
            if not found:
                return stop_results.NotRunning(identity)
            (pane, pid), = found
            world.end_agent(pane)
            world.stops.append(identity)
            return stop_resume.Stopped(identity, pid)

        def launch(name: str, destination: herdr.ExistingPane, prepared: herdr.PreparedAgentEnvironment,
                   kind: str, arguments: list[str], opening: herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                   agent_name: str | herdr.AgentNameSource, configured: member_launch.ConfiguredLaunch,
                   client: herdr.Herdr | None = None) -> herdr.AgentLaunched:
            # Only the switch gives its client. An account move starts the worker without one.
            self.assertIs(client, world if isinstance(destination, herdr.ProfileSwitchPaneLaunch) else None)
            prepared = replace(prepared, env={**prepared.env, "HERDR_PANE_ID": destination.pane, "HERDR_SESSION": world.session})
            started = world.launch(name, destination, prepared, kind, arguments, opening, timeout_ms, agent=agent,
                                   agent_name=agent_name, configured=configured)
            pid, _, _ = world.foreground[started.pane]
            process = world.processes[pid]
            # A new Codex session has no ID in its arguments. The fixture reads the account of a process from them.
            family, saved, environment = world.requests[-1]
            world.requests[-1] = (family, [*saved, process.identity.id], environment)
            world.locations[started.pane]["agent_session"] = {"value": process.identity.id}
            world.processes[pid] = replace(process, identity=pane_reader.PaneSessionReport(process.identity.id))
            return started

        def codex_prompt(_pane: str, prompt: str, *, target: str) -> None:
            self.assertEqual(target, self.current(row).current_session)
            self.prompts.append(prompt)
            self.write(self.current(row), "user", prompt)

        def claude_prompt(_pane: str, opening: herdr.OpeningPrompt, since: datetime, _timeout: int) -> herdr.PromptSubmitted:
            self.prompts.append(opening.text)
            self.write(self.current(row), "user", opening.text)
            return herdr.PromptSubmitted(since)

        with (patch.object(stop_resume, "stop", side_effect=stop),
              patch.object(herdr, "open_tab", side_effect=AssertionError("The worker left its place beside the director.")),
              patch.object(herdr, "launch_prepared_agent", side_effect=launch),
              patch.object(world, "command_footer", return_value=("gpt-test high", "claude2 | Opus 5.5 high")),
              patch.object(switch_queue, "read_source_queue", return_value=()),
              patch.object(world, "prompt", side_effect=codex_prompt),
              patch.object(world, "submit_opening_prompt", side_effect=claude_prompt)):
            yield

    @contextmanager
    def codex_refuses(self) -> Generator[None]:
        """Start each Claude session, and no Codex session."""
        launch = cast(Callable[..., herdr.AgentLaunched], herdr.launch_prepared_agent)

        def start(name: str, destination: herdr.ProfileSwitchPaneLaunch, prepared: herdr.PreparedAgentEnvironment,
                  kind: str, *arguments: object, **options: object) -> herdr.AgentLaunched:
            if kind == "codex":
                return herdr.AgentLaunched(destination.pane, herdr.AgentNotStarted("Fixture agent did not start."))
            return launch(name, destination, prepared, kind, *arguments, **options)

        with patch.object(herdr, "launch_prepared_agent", side_effect=start):
            yield

    @contextmanager
    def effort_refuses(self, effort: str) -> Generator[None]:
        """Start no session with this effort."""
        launch = cast(Callable[..., herdr.AgentLaunched], herdr.launch_prepared_agent)

        def start(name: str, destination: herdr.ExistingPane, *arguments: object,
                  configured: member_launch.ConfiguredLaunch, **options: object) -> herdr.AgentLaunched:
            if configured.effort == effort:
                return herdr.AgentLaunched(destination.pane, herdr.AgentNotStarted("Fixture agent did not start."))
            return launch(name, destination, *arguments, configured=configured, **options)

        with patch.object(herdr, "launch_prepared_agent", side_effect=start):
            yield

    def move(self, row: staff.StaffRow, family: staff.NativeFamily, request: str, account: str = "") -> set_model.ProfileMoveResult:
        scope = moves.ProfileMoveScope("worker", row.id)
        target = moves.ProfileMoveTarget("opus" if family == "claude" else "gpt-test", "high", account)
        if request not in self.previews:
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)
            self.previews[request] = preview["preview_id"]
        return accounts.apply_move(self.previews[request], request, scope=scope, target=target)

    def check_round_trip(self, first: staff.NativeFamily, second: staff.NativeFamily) -> None:
        source = self.worker(first)
        instance = f"dispatch-{source.name}"
        line = progress_history.dispatch_delivery(worker_panes.worker_pass(source, self.fixture.run_dir)).line
        pane = self.pane(source)
        sessions_seen = [source.current_session]
        with self.connected(source):
            for index, family in enumerate((second, first)):
                result = self.move(source, family, f"round-trip-{index}")
                self.assertEqual((result.exit_code, result.report.get("status")), (0, "confirmed"), result.report)
                moved = self.current(source)
                self.assertEqual((moved.id, moved.kind, moved.parent, moved.role),
                                 (source.id, source.kind, source.parent, source.role))
                self.assertEqual(self.fixture.world.foreground[pane][1], family)
                passed = worker_panes.worker_pass(moved, self.fixture.run_dir)
                self.assertEqual((passed["instance_id"], passed["status"]), (instance, "active"))
                self.assertEqual(passed["submitted_worker_thread"], moved.current_session)
                self.assertEqual(len(self.prompts), index + 1)
                self.assertEqual(self.prompts[-1].count(line), 1, self.prompts[-1])
                self.assertIn(sessions_seen[-1], self.prompts[-1])
                sessions_seen.append(moved.current_session)
        self.assertEqual(len(set(sessions_seen)), 3)
        for (_, _, environment), agent in zip(self.fixture.world.requests, self.fixture.world.agent_names, strict=True):
            self.assertEqual((environment["UNIT_TEAM_ROLE"], environment["UNIT_RUN_DIR"]),
                             (source.name, str(self.fixture.run_dir)))
            self.assertEqual(agent, "director-writer")

    def test_a_running_worker_moves_to_codex_and_back_with_its_task(self) -> None:
        self.check_round_trip("claude", "codex")

    def test_a_running_worker_moves_to_claude_and_back_with_its_task(self) -> None:
        self.check_round_trip("codex", "claude")

    def check_page_request(self, source: staff.NativeFamily, profile: str, account: str) -> None:
        row = self.worker(source)
        ready = accounts.PickReason(account, accounts.NoWindow(), accounts.NoWindow(), "ready")
        with (self.connected(row),
              patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity(account, (ready,)))):
            [saved] = save_program_move(program_move("workers", row.id, profile, account), "page-request")
        self.assertEqual((saved["state"], saved["reason"]), ("proved", ""), saved)
        current = self.current(row)
        self.assertNotEqual(current.current_session, row.current_session)
        self.assertEqual(current.home, staff.SessionHome(self.fixture.account_home(account)))
        self.assertEqual(self.task(current)["submitted_worker_thread"], current.current_session)

    def test_the_accounts_page_request_moves_a_live_worker_to_codex(self) -> None:
        self.check_page_request("claude", "codex:gpt-test:high", "codex1")

    def test_the_accounts_page_request_moves_a_live_worker_to_claude(self) -> None:
        self.check_page_request("codex", "claude:opus:high", "claude2")

    def task(self, row: staff.StaffRow) -> dict[str, object]:
        return dict(worker_panes.worker_pass(row, self.fixture.run_dir))

    @contextmanager
    def empty_account(self, empty: str) -> Generator[None]:
        def block(label: str, _now: datetime) -> accounts.TargetCanWork | accounts.CreditsOffTarget:
            return accounts.CreditsOffTarget("Fixture quota is gone.") if label == empty else accounts.TargetCanWork()

        with patch.object(accounts, "_codex_target_credit_block", side_effect=block):
            yield

    def stop_switch(self, row: staff.StaffRow, family: staff.NativeFamily, at: str, request: str = "stopped", *,
                    account: str = "") -> None:
        """Leave the change to this program open at one step, or between the fence and the save of its journal."""
        failure = herdr_types.HerdrFailure("fixture", "Fixture stop.")
        fence = staff.fence_switch_owner

        def fence_and_stop(expected: staff.StaffRow, *, new_family: str = "") -> staff.StaffRow:
            _ = fence(expected, new_family=new_family)
            raise failure

        name = "fence_switch_owner" if at == "after the fence" else at
        if at == "prompt" and family == "claude":
            name = "submit_opening_prompt"
        target = (self.fixture.world if at == "prompt" else moves if name == "finish_member_move"
                  else staff if name.endswith("_switch_owner") or name in ("record_switch_source", "end_live_switch")
                  else restart if name == "export_profile_work" else stop_resume)
        with patch.object(target, name, side_effect=fence_and_stop if at == "after the fence" else failure):
            result = self.move(row, family, request, account)
        self.assertEqual(result.report.get("status"), "pending", result.report)
        self.assertTrue(moves.has_open_family_switch(row.id))

    def schedule_switch(self, row: staff.StaffRow, family: staff.NativeFamily) -> None:
        """Pause a worker, save its change to this program, and end its session."""
        _ = staff.pause(row.id, "fixture")
        result = self.move(row, family, "paused")
        self.assertEqual((result.exit_code, result.report.get("status")), (0, "scheduled"), result.report)
        self.assertEqual((self.prompts, self.fixture.world.stops), ([], []))
        self.assertFalse(moves.has_open_family_switch(row.id))
        self.fixture.world.end_agent(self.pane(row))

    def pane(self, row: staff.StaffRow) -> str:
        return next(pane for pane, place in self.fixture.world.locations.items() if place["label"] == row.name)

    def leave_unsaved_switch(self, row: staff.StaffRow, family: staff.NativeFamily, at: str) -> None:
        """Leave the change open at one step, and remove its saved request."""
        self.stop_switch(row, family, at)
        saved, = moves.profile_submissions()
        cast(Callable[[str], Path], vars(moves)["_profile_submission_path"])(saved.request_id).unlink()

    def switch_journal(self, row: staff.StaffRow) -> Path:
        claim = moves.read_member_move_claims(row.id).admitted
        assert isinstance(claim, moves.MemberMoveClaim)
        return cast(Callable[[str, str], Path], vars(stop_resume)["_profile_switch_path"])(claim.request.operation, row.id)

    def check_worker_runs(self, source: staff.StaffRow, account: str, profile: str, *, family: str = "") -> staff.StaffRow:
        """Prove that no switch is open and that the worker runs on this account with its task and its model row."""
        current = self.current(source)
        self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertEqual(current.home, staff.SessionHome(self.fixture.account_home(account)))
        self.assertEqual(current.ownership, staff.LegacyOwnership())
        world = self.fixture.world
        self.assertEqual([kind for pane, (_, kind, _) in world.foreground.items() if world.locations[pane]["label"] == source.name],
                         [family or profile.partition(":")[0]])
        self.assertEqual(self.task(current)["status"], "active")
        self.assertIn(f"worker.{source.id}={profile}", self.registry.read_text())
        return current

    def check_group_move(self, row: staff.StaffRow, account: str, launches: int) -> accounts.SessionMoveOutcome:
        """Move the Codex group to codex2 and prove where the worker runs with its one open task."""
        before = len(self.fixture.world.requests)
        result = self.fixture.move("codex2", why="Fixture move.")
        outcome, = (item for item in result.outcomes if item.session_id == row.id)
        self.assertIsInstance(outcome, stop_results.ClaudeUp, result.stderr)
        self.assertEqual(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
        current = self.current(row)
        self.assertEqual(current.home, staff.SessionHome(self.fixture.account_home(account)))
        self.assertEqual(len(self.fixture.world.requests) - before, launches)
        passed = self.task(current)
        self.assertEqual((passed["instance_id"], passed["status"]), (f"dispatch-{row.name}", "active"))
        return outcome

    def test_a_group_move_finishes_a_switch_whose_account_is_empty_and_moves_the_worker(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "prompt")
            line = progress_history.dispatch_delivery(worker_panes.worker_pass(self.current(source), self.fixture.run_dir)).line
            with self.empty_account("codex1"):
                _ = self.check_group_move(source, "codex2", 1)
        self.assertEqual([prompt.count(line) for prompt in self.prompts], [1, 0], self.prompts)

    def test_a_group_move_finishes_a_switch_to_claude_whose_old_session_ended(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_switch(source, "claude", "_reserve_profile_destination")
            preview = accounts.move_workers("codex1", dry_run=True)
            assert isinstance(preview, accounts.GroupMoveDryRun)
            self.assertIn("would end its open switch between Claude and Codex", "\n".join(preview.lines))
            outcome = self.check_group_move(source, "claude2", 1)
        assert isinstance(outcome, stop_results.ClaudeUp)
        self.assertEqual((outcome.account, models_registry.member_family(self.current(source))), ("claude2", "claude"))
        self.assertEqual(len(self.prompts), 1)

    def check_a_stopped_switch_starts_on_the_target(self, at: str) -> None:
        source = self.worker("claude")
        with self.connected(source), self.empty_account("codex1"):
            with self.empty_account(""):
                self.stop_switch(source, "codex", at)
            _ = self.check_group_move(source, "codex2", 1)
        self.assertEqual(len(self.prompts), 1)
        self.assertNotIsInstance(moves.member_pin(source.id, "workers", test_member=False), note_file.NumberedAccountLabel)

    def test_an_account_move_starts_a_stopped_switch_on_its_own_target(self) -> None:
        self.check_a_stopped_switch_starts_on_the_target("_reserve_profile_destination")

    def test_an_account_move_uses_its_target_after_a_fence_that_the_journal_does_not_have(self) -> None:
        self.check_a_stopped_switch_starts_on_the_target("after the fence")

    def test_a_switch_with_a_new_account_names_the_move_that_finishes_it(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            with patch.object(stop_resume, "_reserve_profile_destination", side_effect=OSError("Fixture stop.")):
                result = self.fixture.move("codex2")
            command = f"To finish it, run `agents move {source.id} codex2`."
            self.assertIn(command, result.stderr)
            self.assertIn(command, str(self.move(source, "codex", "stopped").report))
            _ = self.check_group_move(source, "codex2", 1)
        self.assertEqual(len(self.prompts), 1)

    def test_the_move_of_one_worker_finishes_its_stopped_switch(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            other = accounts.move(source.name, "codex2")
            role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", datetime.now(timezone.utc).isoformat()))
            preview = accounts.move(source.name, "codex2", dry_run=True)
            result = accounts.move(source.name, "codex2")
        self.assertEqual(other, accounts.MoveRefused("workers role is codex1; run accounts.py swap workers codex2 to select it"))
        self.assertEqual(preview, accounts.MoveDryRun(source.id, (
            f"{source.name}: would end its open switch between Claude and Codex, then move to codex2",)))
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertFalse(moves.has_open_family_switch(source.id))
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex2")))
        self.assertEqual((self.task(source)["status"], len(self.prompts)), ("active", 1))

    def test_the_move_of_one_worker_continues_a_switch_to_the_program_of_its_target_before_the_fence(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "fence_switch_owner")
            self.set_workers_role("codex2")
            with self.empty_account("codex1"):
                result = accounts.move(source.name, "codex2")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertFalse(moves.has_open_family_switch(source.id))
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex2")))
        self.assertEqual((self.task(source)["status"], len(self.prompts)), ("active", 1))

    def test_the_move_of_one_codex_worker_uses_the_workers_role(self) -> None:
        source = self.worker("codex")
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture pool.", datetime.now(timezone.utc).isoformat()))
        with self.connected(source):
            result = accounts.move(source.name, "codex2")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex2")))
        self.assertEqual(self.current(source).current_session, source.current_session)

    @contextmanager
    def group_move_before_the_lock(self, source: staff.StaffRow, account: str) -> Generator[None]:
        """Finish a group move while the move of one worker waits for the run lock."""
        lock = cast(Callable[[], AbstractContextManager[None]], vars(accounts)["_worker_moves_run"])
        waited: list[bool] = []

        @contextmanager
        def wait() -> Generator[None]:
            if not waited:
                waited.append(True)
                _ = self.check_group_move(source, account, 1)
            with lock():
                yield

        with patch.object(accounts, "_worker_moves_run", side_effect=wait):
            yield

    def test_the_move_of_one_worker_reads_its_row_again_after_the_lock(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            self.set_workers_role("codex2")
            with self.group_move_before_the_lock(source, "codex2"):
                result = accounts.move(source.id, "codex2")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        record, = (record for record in moves.read_move_progress() if record.scope is moves.MoveScope.MEMBER)
        self.assertIsInstance(record.members[0].state, moves.MemberAlreadyOnTarget)
        self.assertEqual(len(self.prompts), 1)

    def test_the_move_of_one_worker_checks_its_program_again_after_the_lock(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_switch(source, "claude", "_reserve_profile_destination")
            self.set_workers_role("codex2")
            with self.group_move_before_the_lock(source, "claude2"):
                result = accounts.move(source.id, "codex2")
        self.assertEqual(result, accounts.MoveRefused("writer runs Claude. Use agents set-model to change its program."))
        self.assertEqual(models_registry.member_family(self.current(source)), "claude")

    def set_workers_role(self, account: str) -> None:
        role_map.write_role_map(role_map.RoleMapChange("workers", account, "Fixture pool.", datetime.now(timezone.utc).isoformat()))

    def test_the_move_of_one_worker_to_claude_finishes_its_stopped_switch(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_switch(source, "claude", "_reserve_profile_destination")
            result = accounts.move(source.name, "claude2")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertFalse(moves.has_open_family_switch(source.id))
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("claude2")))
        self.assertEqual((self.task(source)["status"], len(self.prompts)), ("active", 1))

    def test_the_move_of_one_claude_worker_keeps_its_conversation(self) -> None:
        source = self.worker("claude")
        world = self.fixture.world

        def runs(pid: int, _started: str) -> bool:
            return any(pid == found for found, _, _ in world.foreground.values())

        def end(pid: int, _number: int) -> None:
            world.end_agent(next(pane for pane, (found, _, _) in world.foreground.items() if found == pid))

        def resume(identity: str, target: str, *_arguments: object) -> stop_resume.ClaudeUp:
            self.assertFalse(any(kind == "claude" and world.processes[pid].current_identity == identity
                                 for pid, kind, _ in world.foreground.values()))
            return stop_resume.ClaudeUp(identity, "w1:p1", target)

        with (self.connected(source), patch("scripts.message.sessions.process_start", return_value="fixture-generation"),
              patch.object(stop_resume, "_same_process", side_effect=runs),
              patch.object(stop_resume, "_signal_process", side_effect=end),
              patch.object(stop_resume, "_resume_move", side_effect=resume) as resumed):
            result = accounts.move(source.name, "claude2")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        resumed.assert_called_once()
        self.assertEqual(resumed.call_args.args[:2], (source.current_session, "claude2"))

    def press_retry(self, source: staff.StaffRow) -> moves.MoveProgress:
        """Press the Retry button of the one failed worker and run the program that it starts."""
        page = self.moves_window()
        button = re.search(r'data-retry-move="([0-9a-f]+)" data-move-member="([^"]+)">Move showrunner/director/writer again<', page)
        assert button is not None, page
        self.assertEqual(button[2], source.id)
        with patch.object(stop_resume, "_detach") as detach:
            self.assertEqual(serve.retry_account_move(button[1], button[2]), accounts_page.Saved())
        arguments = cast(list[str], detach.call_args.args[0])
        self.assertEqual(cast(Path, detach.call_args.kwargs["program"]), Path(accounts.__file__))
        log = self.fixture.root / "retry.log"
        code = accounts.main([arguments[0], "--log", str(log), "--requester", "", *arguments[1:]])
        self.assertEqual(code, 0, log.read_text())
        shown, = accounts_page.join_move_retries(moves.read_move_progress())
        return shown

    def moves_window(self) -> str:
        """Render the Moves window with the checks of the Accounts page."""
        now = datetime.now(timezone.utc)
        history, retryable = accounts_page.checked_move_history(
            moves.read_move_progress(), accounts.StatusReading((), (), (), timezone.utc, now))
        return accounts_page.moves_board(history, now, timezone.utc, retryable=retryable)

    def test_retry_of_a_refused_worker_runs_it_on_the_new_account(self) -> None:
        source = self.worker("claude")
        self.set_workers_role("codex2")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            with patch.object(stop_resume, "_reserve_profile_destination", side_effect=OSError("Fixture stop.")):
                self.assertEqual(self.fixture.move("codex2").returncode, 1)
            page = self.moves_window()
            self.assertIn("workers → codex2", page)
            self.assertIn("<strong>Not moved.</strong>", page)
            shown = self.press_retry(source)
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex2")))
        self.assertEqual((self.task(source)["status"], len(self.prompts)), ("active", 1))
        member, = shown.members
        self.assertIsInstance(member.state, moves.MemberMoved)
        self.assertNotIn("attention", self.moves_window())

    def test_a_workers_move_records_each_worker_that_has_something_to_move(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        with self.connected(source), patch.object(staff, "caller_identity", return_value=""):
            _ = self.fixture.move("codex2")
            _ = self.fixture.move("codex2")
            _ = accounts.move(source.id, "codex2")
        single, again, first = moves.read_move_progress()
        self.assertEqual([record.scope for record in (single, again, first)],
                         [moves.MoveScope.MEMBER, moves.MoveScope.GROUP, moves.MoveScope.GROUP])
        self.assertEqual((first.group, first.target, first.initiator), ("workers", "codex2", moves.MoveInitiator.HAND))
        self.assertEqual([(row.member.reference, row.member.name) for row in first.members], [(source.id, "showrunner/director/writer")])
        self.assertIsInstance(first.members[0].state, moves.MemberMoved)
        self.assertIsInstance(again.members[0].state, moves.MemberAlreadyOnTarget)
        self.assertFalse(first.active or again.active)

    def test_a_workers_move_with_nothing_to_move_leaves_no_record(self) -> None:
        cases: tuple[tuple[staff.NativeFamily, bool], ...] = (("claude", True), ("claude", False), ("codex", False))
        for family, pinned in cases:
            for found in ("idle pane", "no pane"):
                with self.subTest(family=family, pinned=pinned, found=found), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker(family, open_task=False)
                    world, pane = case.fixture.world, case.pane(source)
                    role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.",
                                                                   datetime.now(timezone.utc).isoformat()))
                    if pinned:
                        self.assertTrue(moves.pin_member(source.id, "showrunners", "claude1", test_member=False))
                    if found == "no pane":
                        world.end_agent(pane)
                        _ = world.locations.pop(pane)
                    target = f"{family}2"
                    with case.connected(source):
                        if family == "claude":
                            preview = accounts.move_workers(target, dry_run=True)
                            assert isinstance(preview, accounts.GroupMoveDryRun)
                            if found == "no pane":
                                self.assertEqual(preview.lines, (f"1 workers: nothing to move now; their next task starts on {target}",))
                            else:
                                self.assertIn(f"the next assign starts it on {target}", preview.lines[0])
                        result = case.fixture.move(target)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(moves.read_move_progress(), ())
                        outcome, = result.outcomes
                        if family == "claude":
                            self.assertEqual(role_map.read_role_map().workers_claude, role_map.claude_workers_route(target))
                        case.check_next_assignment(source, target, found, pane, outcome, follows_route=True)

    def test_an_individual_move_overrides_the_claude_workers_route(self) -> None:
        source = self.worker("claude", open_task=False)
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.",
                                                      datetime.now(timezone.utc).isoformat()))
        self.assertTrue(moves.pin_member(source.id, "showrunners", "claude2", test_member=False))
        with self.connected(source):
            preview = accounts.move_workers("claude1", dry_run=True)
            assert isinstance(preview, accounts.GroupMoveDryRun)
            self.assertEqual(preview.lines, ("1 workers: nothing to move now; their next task starts on claude1",))
            self.assertEqual(moves.member_pin(source.id, "showrunners", test_member=False),
                             note_file.NumberedAccountLabel("claude", 2))
            self.assertEqual(self.fixture.move("claude1").returncode, 0)
            self.assertEqual(moves.member_pin(source.id, "showrunners", test_member=False), moves.FollowMemberGroup())
            pane = self.pane(source)
            outcome = pane_moves.move_worker(source, staff.authority_snapshot(), "claude2", "by hand", self.fixture.run_dir)
            self.assertEqual(role_map.read_role_map().workers_claude, role_map.claude_workers_route("claude1"))
            self.check_next_assignment(source, "claude2", "idle pane", pane, outcome)

    def test_a_queued_claude_move_replaces_the_old_claude_account_of_an_idle_codex_worker(self) -> None:
        source = self.fixture.worker("writer", family="codex")
        self.fixture.dispatch(source, status="completed")
        source = staff.set_home(source.id, staff.SessionHome(self.fixture.account_home("codex1")))
        pane = self.pane(source)
        self.fixture.world.end_agent(pane)
        _ = self.fixture.world.locations.pop(pane)
        _ = write_registry(self.registry, {"roles": {"worker": "codex:gpt-test:high, claude:opus:high",
                                                     "worker.implement": None}}, update=True)
        now = datetime.now(timezone.utc)
        self.set_workers_role("codex1")
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.", now.isoformat()))
        self.assertTrue(moves.pin_member(source.id, "showrunners", "claude1", test_member=False))
        with (self.fixture.root / "conf/accounts.conf").open("a") as config:
            _ = config.write("\n# whole: 1..\nquota_edit_timeout_seconds=30\n")
        queued = quota_alert.ScheduledWorkersMove(uuid4().hex, now, "codex1", [], {})
        with (self.connected(source), patch.object(quota_alert, "STATE", self.fixture.root / "quota-state.json"),
              patch.object(quota_alert, "notify_blocked_next_move", return_value=False)):
            quota_alert.move_workers_now("claude2", queued)
            self.check_assignment_account(source, "claude2", follows_route=True)

    def test_the_move_of_one_worker_with_nothing_to_move_writes_no_empty_record(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        nothing = accounts.SessionMoveRefused(source.id, "nothing to move", 0)
        with (self.connected(source), patch.object(accounts, "_move_worker_row", return_value=nothing),
              patch.object(moves, "write_move_progress", wraps=moves.write_move_progress) as write):
            self.assertIsInstance(accounts.move(source.id, "codex2"), accounts.MoveStarted)
        written = [cast(moves.TrackedMove, call.args[0]).progress.members for call in write.call_args_list]
        self.assertTrue(written)
        self.assertTrue(all(written), written)
        self.assertEqual(moves.read_move_progress(), ())

    def test_a_workers_move_that_raises_leaves_no_running_record(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        fault = RuntimeError("Fixture fault.")
        with self.connected(source):
            with patch.object(accounts, "_move_worker_row", side_effect=OSError("Fixture fault.")):
                self.assertEqual(accounts.move(source.id, "codex2"), accounts.MoveRefused("Fixture fault."))
            self.assertEqual(len(moves.read_move_progress()), 1)
            with patch.object(accounts, "_move_worker_row", side_effect=fault), self.assertRaises(RuntimeError):
                _ = accounts.move(source.id, "codex2")
            with patch.object(accounts, "_move_worker_row", side_effect=fault):
                self.assertEqual(self.fixture.move("codex2").returncode, 1)
            refused = moves.read_move_progress()
            with patch.object(accounts, "_worker_move_state", side_effect=fault), self.assertRaises(RuntimeError):
                _ = self.fixture.move("codex2")
        self.assertEqual(len(refused), 3)
        for record in refused:
            self.assertFalse(record.active)
            state = record.members[0].state
            assert isinstance(state, moves.MemberMoveFailed)
            self.assertEqual(state.reason, "Fixture fault.")
        records = moves.read_move_progress()
        self.assertEqual((len(records), any(record.active for record in records)), (4, False))

    def test_a_workers_card_has_no_stop_or_move_back_and_clears_after_its_end(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        run = cast(Callable[..., accounts.SessionMoveOutcome], vars(accounts)["_move_worker_row"])
        pages: list[str] = []

        def during(*arguments: object, **options: object) -> accounts.SessionMoveOutcome:
            running, = moves.read_move_progress()
            pages.append(self.moves_window())
            self.assertEqual(accounts_page.clear_moves(running.batch_id), accounts_page.Refused("A running move cannot be cleared."))
            return run(*arguments, **options)

        with self.connected(source), patch.object(accounts, "_move_worker_row", side_effect=during):
            _ = self.fixture.move("codex2")
        ended, = moves.read_move_progress()
        pages.append(self.moves_window())
        self.assertEqual(ended.moved_count, 1)
        for page in pages:
            self.assertIn("workers → codex2", page)
            self.assertNotIn("data-stop-move", page)
            self.assertNotIn("data-move-back", page)
        self.assertEqual(accounts_page.clear_moves(f"back/{ended.batch_id}"),
                         accounts_page.Refused("Choose a stopped move with members to move back."))
        self.assertEqual(accounts_page.clear_moves(ended.batch_id), accounts_page.Saved())
        self.assertEqual(moves.read_move_progress(), ())

    def test_a_worker_stays_when_the_new_account_has_no_usage(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        with self.connected(source), self.empty_account("codex2"):
            self.assertEqual(self.fixture.move("codex2").returncode, 1)
        self.assertIn("<strong>Not moved.</strong> The account has no usage left.", self.moves_window())
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex1")))

    def test_a_worker_stays_when_the_claude_account_has_no_usage(self) -> None:
        source = self.worker("codex")
        refused = accounts.MoveRefused("Fixture quota is gone.", quota=True)
        with self.connected(source):
            self.stop_switch(source, "claude", "_reserve_profile_destination")
            with patch.object(accounts, "check_move_target", return_value=refused):
                self.assertEqual(accounts.move(source.id, "claude2"), refused)
        self.assertIn("<strong>Not moved.</strong> The account has no usage left.", self.moves_window())

    def test_a_refused_codex_worker_shows_as_moved_only_after_a_later_start(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        with self.connected(source):
            with self.empty_account("codex2"):
                self.assertEqual(self.fixture.move("codex2").returncode, 1)
            self.assertEqual(self.fixture.move("codex2").returncode, 0)
        home = self.fixture.account_home("codex2")
        self.assertEqual(self.current(source).home, staff.SessionHome(home))
        refused = moves.read_move_progress()[-1].members[0].state
        assert isinstance(refused, moves.MemberMoveFailed)  # The fixture record has no process start.
        failed = moves.read_tracked_move(moves.read_move_progress()[-1].batch_id)
        later = refused.ended + timedelta(microseconds=1)
        for case, started, hold, moved in (
                ("before the refusal", refused.ended - timedelta(seconds=1), staff.Active(), False),
                ("from an earlier boot", datetime.now(timezone.utc) + timedelta(days=1), staff.Active(), False),
                ("account not saved", later, staff.Active(), False),
                ("after the refusal", later, staff.Active(), True),
                *(("still running", later, hold, True) for hold in HOLDS),
                *(("after the refusal, then stopped", later, hold, True) for hold in HOLDS)):
            with self.subTest(case, hold=hold), patch.object(staff, "session_started_at", return_value=started):
                moves.remove_move_progress(failed.progress.batch_id)
                record = failed
                if case == "account not saved":
                    row, = failed.progress.members
                    unsaved = replace(row, state=replace(refused, account_unsaved=True))
                    record = replace(failed, progress=replace(failed.progress, members=(unsaved,)))
                moves.write_move_progress(record)
                _ = staff.set_hold(source.id, hold)
                entry = pane_launch.launch("w1:p1", str(source.current_session), str(self.fixture.root),
                                           {"CODEX_HOME": str(home)}, ["codex"], kind="codex")
                entry["proc_start"] = "fixture-start"
                pane_launch.write(pane_launch.record_directory() / f"{self.fixture.world.session}.json", entry)
                if case == "still running":
                    uncertain = worker_panes.UncertainWorker(source, "Pane unavailable.")
                    for observation in (uncertain, OSError("Pane read failed.")):
                        with patch.object(worker_panes, "observe_worker", side_effect=[observation]) as observe:
                            self.assertEqual(moves.read_move_progress()[-1].members[0].state, refused)
                        observe.assert_called_once()
                        self.assertEqual(moves.read_tracked_move(failed.progress.batch_id), failed)
                pane = (worker_panes.OpenWorker(source, "w1:p1", "", herdr.AgentStatus.WORKING)
                        if case == "still running" else worker_panes.ClosedWorker(source))
                with patch.object(worker_panes, "observe_worker", return_value=pane) as observe:
                    recovered = moves.read_move_progress()[-1]
                self.assertEqual(observe.call_count, int(hold in HOLDS))
                state = recovered.members[0].state
                self.assertEqual(isinstance(state, moves.MemberMoved) and state.later, moved)
                self.assertEqual(isinstance(state, moves.MemberMoved) and state.kept_stopped, case == "after the refusal, then stopped")
                if case == "still running":
                    board = accounts_page.moves_dialog((recovered,), timezone.utc)
                    self.assertIn('data-move-stage="running">1</b> running', board)
                    self.assertEqual(moves.read_tracked_move(recovered.batch_id).progress.members[0].state, state)
        # The pane record goes away when the pane of the worker closes.
        (pane_launch.record_directory() / f"{self.fixture.world.session}.json").unlink()
        with patch.object(moves, "_save_recovered_members") as save:
            state = moves.read_move_progress()[-1].members[0].state
        assert isinstance(state, moves.MemberMoved)
        self.assertTrue(state.later and state.kept_stopped)
        save.assert_not_called()

    def test_a_worker_whose_new_session_does_not_start_shows_where_it_runs(self) -> None:
        source = self.worker("codex")
        self.set_workers_role("codex2")
        start = worker_panes.start_or_resume
        refused: list[bool] = []

        def refuse_first(*arguments: object, **options: object) -> object:
            if not refused:
                refused.append(True)
                return worker_panes.AdmissionRefused("Fixture refusal.")
            return cast(Callable[..., object], start)(*arguments, **options)

        with self.connected(source), patch.object(worker_panes, "start_or_resume", side_effect=refuse_first):
            _ = self.fixture.move("codex2")
        self.assertIn("<strong>Not moved.</strong> Runs on codex1.", self.moves_window())

    def test_the_move_of_a_claude_worker_to_codex_without_a_switch_names_set_model(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            result = accounts.move(source.id, "codex2")
        self.assertEqual(result, accounts.MoveRefused("writer runs Claude. Use agents set-model to change its program."))
        self.assertEqual(self.fixture.world.requests, [])

    def test_a_move_keeps_a_held_worker_with_an_open_switch_and_its_resume_starts_it_on_the_new_account(self) -> None:
        for at in ("after the fence", "_reserve_profile_destination"):
            for hold in HOLDS:
                with self.subTest(at=at, hold=hold), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("claude")
                    with case.connected(source):
                        case.stop_switch(source, "codex", at)
                        case.set_workers_role("codex2")
                        _ = staff.set_hold(source.id, hold)
                        before, task = case.current(source), case.task(source)
                        preview = accounts.move_workers("codex2", dry_run=True)
                        assert isinstance(preview, accounts.GroupMoveDryRun)
                        self.assertIn("would not start; its switch between Claude and Codex stays open", "\n".join(preview.lines))
                        old = case.save_older_failure(source)
                        result = case.fixture.move("codex2")
                        if at == "after the fence":
                            self.assertEqual(moves.read_tracked_move(old.progress.batch_id), old)
                            self.assertIn("Not moved.", case.moves_window())
                        else:
                            case.check_settled(old, "codex2", hold)
                            self.assertNotIn("Not moved.", case.moves_window())
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(f"{source.id}: not started: The worker ", result.stdout)
                        self.assertIn(f"Run `agents resume {source.id}`", result.stdout)
                        self.assertEqual((case.fixture.world.requests, case.prompts), ([], []))
                        self.assertEqual((case.current(source), case.task(source)), (before, task))
                        self.assertEqual(case.open_request(source).account, "codex2")
                        code, _, errors = case.resume(source.id)
                        self.assertEqual((code, len(case.fixture.world.requests)), (0, 1), errors)
                    self.assertFalse(moves.has_open_family_switch(source.id))
                    current = case.current(source)
                    self.assertEqual((current.paused, current.exited), (staff.Active(), staff.Active()))
                    self.assertEqual(case.task(current)["status"], "active")
                    _ = case.check_worker_runs(source, "codex2", "codex:gpt-test:high")

    def test_a_move_of_a_held_worker_closes_its_finished_switch(self) -> None:
        for hold in HOLDS:
            with self.subTest(hold=hold), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude")
                with case.connected(source):
                    case.stop_switch(source, "codex", "finish_member_move")
                    case.set_workers_role("codex2")
                    case.fixture.world.end_agent(case.pane(source))
                    _ = staff.set_hold(source.id, hold)
                    before, launches = case.current(source), len(case.fixture.world.requests)
                    result = case.fixture.move("codex2")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"{source.id}: not started: ", result.stdout)
                    self.assertEqual(len(case.fixture.world.requests), launches)
                    current = case.current(source)
                    self.assertEqual((current.paused, current.exited, current.current_session),
                                     (before.paused, before.exited, before.current_session))
                    self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
                    code, _, errors = case.resume(source.id)
                    self.assertEqual((code, len(case.fixture.world.requests)), (0, launches + 1), errors)
                self.assertEqual(case.current(source).home, staff.SessionHome(case.fixture.account_home("codex2")))

    def test_a_move_keeps_the_requested_change_of_a_held_worker_to_the_other_program(self) -> None:
        for hold in HOLDS:
            with self.held_worker("codex", hold) as (case, source, account):
                case.stop_switch(source, "claude", "fence_switch_owner")
                _ = staff.set_hold(source.id, hold)
                result = case.fixture.move(account)
                self.assertEqual((result.returncode, case.fixture.world.requests), (0, []), result.stderr)
                self.assertIn("This finishes its open switch on claude", result.stdout)
                case.check_resume_changes_the_program(source, "claude")

    def same_name_workers(self) -> tuple[staff.StaffRow, staff.StaffRow]:
        """Give each of two directors one live Claude worker with the same name and an open task."""
        first = self.fixture.owner
        other_run = self.fixture.root / "other-run"
        other_run.mkdir()
        second = fixture_member("unit", name="other-director", parent=first.parent,
                                worktree=staff.PresentWorktree("natedev", other_run))
        _ = (other_run / unit_runs.STATE_FILE).write_text(json.dumps({unit_runs.OWNER_FIELD: second.id}))
        with patch.object(self.fixture, "owner_id", second.id), patch.object(self.fixture, "run_dir", other_run):
            other = self.worker("claude")
        source = self.worker("claude")
        _ = write_registry(self.registry, {"roles": {f"worker.{other.id}": "claude:opus:high"}}, update=True)
        self.assertEqual(source.name, other.name)
        self.assertNotEqual(source.parent, other.parent)
        return source, other

    def test_an_unreadable_run_keeps_the_other_workers_open_task(self) -> None:
        other, source = self.same_name_workers()
        record = staff.authority_snapshot()
        _ = (self.fixture.root / "other-run" / unit_runs.STATE_FILE).write_text("{")
        self.assertEqual(worker_switch.with_open_task([source, other], record), [other])

    def test_a_refusal_names_a_resume_of_only_its_worker_when_two_workers_have_the_same_name(self) -> None:
        source, other = self.same_name_workers()
        with self.connected(source):
            for row in (source, other):
                self.stop_switch(row, "codex", "_reserve_profile_destination", f"stopped-{row.id}")
                _ = staff.set_hold(row.id, staff.Paused("now", "user", "Fixture pause."))
            before = self.current(other)
            code, _, errors = self.resume(source.name)
            self.assertNotEqual(code, 0)
            self.assertIn("ambiguous name", errors)
            refusals = {row.id: stop_resume.open_move_refusal(self.current(row), self.open_request(row)) for row in (source, other)}
            for identity, refusal in refusals.items():
                self.assertIn(f"To finish it, run `agents resume {identity}`.", refusal)
            command = shlex.split(refusals[source.id].split("`")[1])
            self.assertEqual(command[:2], ["agents", "resume"])
            self.assertEqual(self.move(source, "codex", f"stopped-{source.id}").report.get("reason"),
                             f"the member paused during the switch. To finish the move, run `agents resume {source.id}`.")
            self.check_resume_changes_the_program(source, "codex", command[2])
        self.assertEqual(self.current(other), before)
        self.assertTrue(moves.has_open_family_switch(other.id))

    def test_a_refusal_names_a_move_of_only_its_worker_when_two_workers_have_the_same_name(self) -> None:
        source, other = self.same_name_workers()
        with self.connected(source):
            for row in (source, other):
                self.stop_switch(row, "codex", "_reserve_profile_destination", f"stopped-{row.id}")
            with patch.object(stop_resume, "_reserve_profile_destination", side_effect=OSError("Fixture stop.")):
                _ = self.fixture.move("codex2")
            before = self.current(other)
            code, output, errors = self.agents("move", source.name, "codex2")
            self.assertNotEqual(code, 0)
            self.assertIn("names multiple members", output + errors)
            refusal = str(self.move(source, "codex", f"stopped-{source.id}").report)
            self.assertIn(f"To finish it, run `agents move {source.id} codex2`.", refusal)
            code, _, errors = self.agents(*shlex.split(refusal.split("`")[1])[1:])
            self.assertEqual(code, 0, errors)
        self.assertFalse(moves.has_open_family_switch(source.id))
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex2")))
        self.assertEqual(self.current(other), before)
        self.assertTrue(moves.has_open_family_switch(other.id))

    def open_request(self, row: staff.StaffRow) -> moves.MemberMoveRequest:
        claim = moves.read_member_move_claims(row.id).admitted
        assert isinstance(claim, moves.MemberMoveClaim)
        return claim.request

    def test_an_account_move_clears_a_switch_that_did_not_change_the_worker(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_switch(source, "claude", "fence_switch_owner")
            _ = self.check_group_move(source, "codex2", 1)
            self.assertEqual(self.current(source).current_session, source.current_session)
            self.assertEqual(self.move(source, "claude", "stopped").report.get("status"), "confirmed")
        self.assertEqual(models_registry.member_family(self.current(source)), "claude")

    def test_an_account_move_continues_after_the_switch_gives_the_old_session_back(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_switch(source, "claude", "_reserve_profile_destination")
            with patch.object(restart, "start_profile_destination", side_effect=self.refuse_first_start()):
                _ = self.check_group_move(source, "codex2", 2)
        self.assertEqual(self.current(source).current_session, source.current_session)

    @staticmethod
    def refuse_first_start() -> Callable[..., object]:
        start = cast(Callable[..., object], restart.start_profile_destination)
        refused: list[bool] = []

        def run(*arguments: object, **options: object) -> object:
            if not refused:
                refused.append(True)
                raise restart.ProfileDestinationNotStarted("Fixture agent did not start.")
            return start(*arguments, **options)
        return run

    def test_an_account_move_refuses_a_running_switch_and_keeps_a_paused_one(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_switch(source, "claude", "_reserve_profile_destination")
            claims = moves.read_member_move_claims(source.id)
            launches = len(self.fixture.world.requests)
            saved, = moves.profile_submissions()
            with moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview):
                running = self.fixture.move("codex2")
            # The row names the target before the move. That does not prove a start there.
            _ = staff.set_home(source.id, staff.SessionHome(self.fixture.account_home("codex2")))
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            self.assertEqual(moves.clear_moves(None), 1)
            old = self.save_older_failure(source)
            with moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview):
                busy = self.fixture.move("codex2")
            self.check_not_settled(old)
            paused = self.fixture.move("codex2")
            self.check_not_settled(old)
        self.assertEqual((running.returncode, paused.returncode, busy.returncode), (1, 0, 0), paused.stderr + busy.stderr)
        self.assertIn(f"Run `agents resume {source.id}`. The account of its open switch is not changed: "
                      + "the profile move request is in progress", busy.stdout)
        self.assertEqual(busy.stdout.count("agents resume"), 1, busy.stdout)
        self.assertIn("To finish it, run `agents set-model worker", running.stderr)
        self.assertIn("The account move could not finish it: the profile move request is in progress", running.stderr)
        self.assertIn(f"Run `agents resume {source.id}`. This finishes its open switch on claude", paused.stdout)
        self.assertEqual((moves.read_member_move_claims(source.id), len(self.fixture.world.requests)), (claims, launches))

    def resume(self, name: str) -> tuple[int, str, str]:
        """Run `agents resume NAME`."""
        return self.agents("resume", name)

    def agents(self, *words: str) -> tuple[int, str, str]:
        """Run one command of `agents`."""
        _ = (self.fixture.root / "conf/machines.conf").write_text(TEST_CONFIG_DEFAULTS["machines.conf"])
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = shutdown.main(list(words))
        return code, output.getvalue(), errors.getvalue()

    def check_resume(self, family: staff.NativeFamily, at: str, *,
                     hold: staff.Paused | staff.Exited | staff.Active = NO_HOLD) -> None:
        """Resume a worker by name after its change stopped, and prove that it runs the same task."""
        source = self.worker("codex" if family == "claude" else "claude")
        with self.connected(source):
            self.stop_switch(source, family, at)
            if not isinstance(hold, staff.Active):
                _ = staff.set_hold(source.id, hold)
            self.check_resume_changes_the_program(source, family)

    def check_resume_changes_the_program(self, source: staff.StaffRow, family: staff.NativeFamily, reference: str = "") -> None:
        """Resume the worker, and prove that it runs its task on this program."""
        line = progress_history.dispatch_delivery(worker_panes.worker_pass(self.current(source), self.fixture.run_dir)).line
        code, output, errors = self.resume(reference or source.name)
        current = self.current(source)
        self.assertEqual(code, 0, errors)
        self.assertNotIn(source.name, errors)
        self.assertIn(f"{current.current_session}: {family.capitalize()} is up on ", output)
        self.assertIn(f"{source.name}: restored under ", output)
        self.assertEqual(models_registry.member_family(current), family)
        self.assertFalse(moves.has_open_family_switch(source.id))
        self.assertEqual((current.paused, current.exited), (staff.Active(), staff.Active()))
        passed = self.task(current)
        self.assertEqual((passed["instance_id"], passed["status"], passed["submitted_worker_thread"]),
                         (f"dispatch-{source.name}", "active", current.current_session))
        self.assertEqual(sum(prompt.count(line) for prompt in self.prompts), 1, self.prompts)
        account, profile = ("codex1", "codex:gpt-test:high") if family == "codex" else ("claude2", "claude:opus:high")
        _ = self.check_worker_runs(source, account, profile)

    def test_a_resume_finishes_a_stopped_switch_to_codex(self) -> None:
        from scripts.agents import shutdown_record

        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            shutdown_record.save([str(source.id)])
            with (patch.object(worker_panes, "wake_worker_results", wraps=worker_panes.wake_worker_results) as wake,
                  patch.object(worker_panes, "observe_worker", return_value=worker_panes.WorkerNotObserved.CURRENT) as scan):
                self.check_resume_changes_the_program(source, "codex")
            scan.assert_called_once()
            wake.assert_called()
            self.assertNotIn(str(source.id), shutdown_record.read())

    def test_a_resume_finishes_a_switch_to_codex_that_stopped_at_its_prompt(self) -> None:
        self.check_resume("codex", "prompt")

    def test_a_resume_finishes_a_stopped_switch_to_claude(self) -> None:
        self.check_resume("claude", "_reserve_profile_destination")

    def test_a_resume_ends_the_pause_and_the_switch_to_codex(self) -> None:
        self.check_resume("codex", "_reserve_profile_destination", hold=staff.Paused("now", "user", "Fixture pause."))

    def test_a_resume_ends_the_pause_and_the_switch_to_claude(self) -> None:
        self.check_resume("claude", "_reserve_profile_destination", hold=staff.Paused("now", "user", "Fixture pause."))

    def test_a_resume_ends_the_exit_and_the_switch_to_codex(self) -> None:
        self.check_resume("codex", "_reserve_profile_destination", hold=staff.Exited("now", "user", "Fixture exit."))

    def test_a_resume_ends_the_exit_and_the_switch_to_claude(self) -> None:
        self.check_resume("claude", "_reserve_profile_destination", hold=staff.Exited("now", "user", "Fixture exit."))

    def test_a_restore_keeps_a_switch_open_for_a_held_worker_and_in_no_worker_mode(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            launches = len(self.fixture.world.requests)
            output, errors = StringIO(), StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                with patch.object(quota_state, "no_worker_mode", return_value=True):
                    held = worker.restore(source.parent.id)
                _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
                paused = worker.restore(source.parent.id)
                _ = staff.set_hold(source.id, staff.Exited("now", "user", "Fixture exit."))
                exited = worker.restore(source.parent.id)
        self.assertEqual((held, paused, exited), (ExitCode.OK, ExitCode.OK, ExitCode.OK), errors.getvalue())
        self.assertIn(f"{source.name}: not resumed: no-worker mode", output.getvalue())
        for state in ("is paused", "exited"):
            self.assertIn(f"{source.name}: The worker {state} and stays stopped. Run `agents resume {source.id}`", output.getvalue())
        self.assertTrue(moves.has_open_family_switch(source.id))
        self.assertEqual((len(self.fixture.world.requests), self.prompts), (launches, []))

    def check_resume_keeps_the_worker_stopped(self, source: staff.StaffRow, reason: str,
                                              expected: ExitCode = ExitCode.REFUSED) -> None:
        """Resume a worker that cannot start, and prove that nothing changed."""
        before, launches = self.current(source), len(self.fixture.world.requests)
        claims = moves.read_member_move_claims(source.id)
        code, output, errors = self.resume(source.name)
        self.assertEqual(code, int(expected), errors)
        self.assertIn(f"{source.name}: {reason}", output + errors)
        self.assertNotIn("restored", output)
        self.assertEqual((self.current(source), moves.read_member_move_claims(source.id)), (before, claims))
        self.assertEqual((len(self.fixture.world.requests), self.prompts), (launches, []))

    @staticmethod
    def start_hold(scope: str) -> hold_registry.Hold:
        now = datetime.now(timezone.utc)
        return hold_registry.Hold("fixture", scope, "Start no fixture worker.", Path("fixture"), now.date(),
                                  now, now + timedelta(hours=1))

    def check_held_resume(self, hold: staff.Paused | staff.Exited) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            _ = staff.set_hold(source.id, hold)
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_keeps_the_worker_stopped(source, "not resumed: no-worker mode")
            blocked = self.start_hold("workers")
            with patch.object(hold_registry, "in_force", return_value=[blocked]):
                self.check_resume_keeps_the_worker_stopped(source, blocked.refusal())

    def test_a_resume_that_cannot_start_a_paused_worker_keeps_its_pause(self) -> None:
        self.check_held_resume(staff.Paused("now", "user", "Fixture pause."))

    def test_a_resume_that_cannot_start_an_exited_worker_keeps_its_exit(self) -> None:
        self.check_held_resume(staff.Exited("now", "user", "Fixture exit."))

    def test_a_resume_in_no_worker_mode_keeps_the_pause_of_a_worker_without_a_change(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.fixture.world.end_agent(self.pane(source))
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_keeps_the_worker_stopped(source, "not resumed: no-worker mode")
                with patch.object(detached_runs, "resume_context_for_staff", return_value=("Detached run gate-1 remains live.",)):
                    self.check_resume_keeps_the_worker_stopped(source, "not resumed: no-worker mode")

    def test_a_resume_ends_the_pause_of_a_worker_that_needs_no_start(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.fixture.world.locations[self.pane(source)]["agent_status"] = "working"
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            code, output, errors = self.resume(source.name)
        self.assertEqual(code, 0, errors)
        self.assertIn(f"{source.name}: restored under ", output)
        self.assertEqual(self.current(source).paused, staff.Active())
        self.assertEqual((self.fixture.world.requests, self.prompts), ([], []))

    def test_no_worker_mode_keeps_the_pause_of_a_worker_with_a_scheduled_change_to_codex(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.schedule_switch(source, "codex")
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_keeps_the_worker_stopped(source, "not resumed: no-worker mode")

    def test_no_worker_mode_permits_a_scheduled_change_to_claude(self) -> None:
        source = self.worker("codex")
        with self.connected(source), patch.object(quota_state, "no_worker_mode", return_value=True):
            self.schedule_switch(source, "claude")
            self.check_resume_changes_the_program(source, "claude")

    def test_a_resume_during_the_move_keeps_the_pause(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            with self.move_process():
                self.check_resume_keeps_the_worker_stopped(source, "the profile move request is in progress",
                                                           ExitCode.UNCERTAIN)

    def test_a_restore_keeps_a_held_worker_with_a_scheduled_change_stopped(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        with self.connected(source):
            self.schedule_switch(source, "codex")
            for state, hold in (("is paused", staff.Paused("now", "user", "Fixture pause.")),
                                ("exited", staff.Exited("now", "user", "Fixture exit."))):
                with self.subTest(state=state):
                    _ = staff.set_hold(source.id, hold)
                    before = self.current(source)
                    with redirect_stdout(StringIO()) as output:
                        code = worker.restore(source.parent.id, only=frozenset({source.id}))
                    self.assertIs(code, ExitCode.OK)
                    self.assertIn(f"{source.name}: The worker {state} and stays stopped. Run `agents resume {source.id}`",
                                  output.getvalue())
                    self.assertEqual(self.current(source), before)
        self.assertEqual((self.fixture.world.requests, self.prompts), ([], []))

    def test_a_normal_restore_keeps_a_held_worker_with_an_open_task_stopped(self) -> None:
        for state, held in (("is paused", staff.Paused("now", "user", "Fixture pause.")),
                            ("exited", staff.Exited("now", "user", "Fixture exit."))):
            with self.subTest(state=state), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("codex")
                assert isinstance(source.parent, staff.ReportsTo)
                reason = f"The worker {state} and stays stopped. Run `agents resume {source.id}`"
                with case.connected(source):
                    case.fixture.world.end_agent(case.pane(source))
                    _ = staff.set_hold(source.id, held)
                    before, report = (case.current(source), case.task(source)), worker.RestoreReport()
                    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
                        codes = worker.restore(source.parent.id), worker.restore(source.parent.id, report=report)
                    self.assertEqual((case.fixture.world.requests, case.prompts), ([], []))
                    self.assertEqual(codes, (ExitCode.OK, ExitCode.OK), errors.getvalue())
                    self.assertNotIn(source.name, errors.getvalue())
                    self.assertIn(f"{source.name}: {reason}", output.getvalue())
                    self.assertEqual((report.restored, report.failures, report.skipped), (set(), {}, {source.id: reason}))
                    self.assertEqual((case.current(source), case.task(source)), before)
                    code, _, problems = case.resume(source.id)
                    self.assertEqual((code, len(case.fixture.world.requests)), (0, 1), problems)
                current = case.current(source)
                self.assertEqual((current.paused, current.exited), (staff.Active(), staff.Active()))
                self.assertEqual((case.task(current)["instance_id"], case.task(current)["status"]),
                                 (before[1]["instance_id"], "active"))

    def test_the_restore_report_names_a_held_worker_and_no_other_skipped_worker(self) -> None:
        source = self.worker("codex")
        assert isinstance(source.parent, staff.ReportsTo)
        owner, other, report = staff.by_id(source.parent.id), staff.StaffId("other-worker"), worker.RestoreReport()
        assert owner is not None
        with self.connected(source):
            self.fixture.world.end_agent(self.pane(source))
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            self.assertIs(worker.restore(owner.id, report=report), ExitCode.OK)
        report.skipped[other] = "The worker has no active dispatch"
        reports = restart.WorkerRestoreReports({owner.id: (owner, report)})
        with redirect_stdout(StringIO()) as output:
            reports.report()
        self.assertEqual(output.getvalue().splitlines(), [
            f"{owner.name}: worker {source.name}: The worker is paused and stays stopped. Run `agents resume {source.id}`",
            f"{owner.name}: 0 workers restored"])
        self.assertEqual(reports.resolved(owner.id), {source.id, other})

    def test_a_normal_restore_does_not_change_a_held_worker_whose_session_runs(self) -> None:
        for open_task in (True, False):
            with self.subTest(open_task=open_task), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude", open_task=open_task)
                assert isinstance(source.parent, staff.ReportsTo)
                with case.connected(source), redirect_stdout(StringIO()) as output:
                    _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
                    before = case.current(source), dict(case.fixture.world.foreground)
                    self.assertIs(worker.restore(source.parent.id), ExitCode.OK)
                    self.assertEqual((case.fixture.world.stops, case.fixture.world.requests, case.prompts), ([], [], []))
                    self.assertEqual((case.current(source), dict(case.fixture.world.foreground)), before)
                self.assertIn(f"{source.name}: The worker is paused, but its session runs. Run `agents resume {source.id}`",
                              output.getvalue())

    def stop_and_hold(self, source: staff.StaffRow, hold: staff.Paused | staff.Exited) -> None:
        self.fixture.world.end_agent(self.pane(source))
        _ = staff.set_hold(source.id, hold)

    def check_kept_worker(self, before: staff.StaffRow, task: Mapping[str, object], output: str) -> None:
        """Prove that a move started nothing, kept the row and the task, and shows no failure."""
        state = "is paused" if isinstance(before.paused, staff.Paused) else "exited"
        self.assertIn(f"{before.id}: not started: The worker {state} and stays stopped. Run `agents resume {before.id}`", output)
        self.assertEqual((self.fixture.world.requests, self.prompts), ([], []))
        self.assertEqual((self.current(before), self.task(before)), (before, task))
        self.assertEqual(moves.read_member_move_claims(before.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertNotIn("Not moved.", self.moves_window())

    def check_resume_on_the_new_account(self, source: staff.StaffRow, account: str) -> None:
        """Resume a kept worker, and prove that its old session runs on this account with the same task."""
        code, _, errors = self.resume(source.id)
        self.assertEqual((code, len(self.fixture.world.requests)), (0, 1), errors)
        current = self.current(source)
        self.assertEqual((current.paused, current.exited), (staff.Active(), staff.Active()))
        self.assertEqual(current.current_session, source.current_session)
        self.assertEqual(current.home, staff.SessionHome(self.fixture.account_home(account)))
        self.assertEqual((self.task(current)["instance_id"], self.task(current)["status"]), (f"dispatch-{source.name}", "active"))
        self.assertEqual(sum(f"dispatch-{source.name}" in prompt for prompt in self.prompts), 1, self.prompts)

    @contextmanager
    def held_worker(self, family: staff.NativeFamily, hold: staff.Paused | staff.Exited
                    ) -> Generator[tuple[WorkerSwitchCommandTests, staff.StaffRow, str]]:
        """Give one live worker and the account that the move selects. The test sets the hold."""
        with self.subTest(family=family, hold=hold), ExitStack() as scope:
            case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
            source = case.worker(family)
            if family == "codex":
                case.set_workers_role("codex2")
            with case.connected(source):
                yield case, source, f"{family}2"

    def test_a_group_move_keeps_a_held_worker_stopped_and_its_resume_uses_the_new_account(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                case.stop_and_hold(source, hold)
                before, task = case.current(source), case.task(source)
                preview = accounts.move_workers(account, dry_run=True)
                assert isinstance(preview, accounts.GroupMoveDryRun)
                self.assertIn("would stay stopped", "\n".join(preview.lines))
                result = case.fixture.move(account)
                self.assertEqual(result.returncode, 0, result.stderr)
                case.check_kept_worker(before, task, result.stdout)
                case.check_resume_on_the_new_account(source, account)

    def test_the_move_of_one_held_worker_starts_nothing_and_its_resume_uses_the_new_account(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                case.stop_and_hold(source, hold)
                before, task = case.current(source), case.task(source)
                result = accounts.move(source.id, account)
                assert isinstance(result, accounts.MoveStarted), result
                case.check_kept_worker(before, task, result.stdout)
                case.check_resume_on_the_new_account(source, account)

    def test_a_newer_worker_claim_wins_during_the_revision_read(self) -> None:
        source = self.worker("claude")
        read_revision = cast(Callable[..., str], moves.member_move_revision)
        newer: list[moves.MemberMoveClaim] = []

        def admit_newer_move(*args: object, **options: object) -> str:
            revision = read_revision(*args, **options)
            request = moves.MemberMoveRequest("newer", revision, "claude1")
            _ = moves.queue_member_move(source.id, request)
            claim = moves.admit_member_move(source.id, request, revision, source_account="claude1")
            assert isinstance(claim, moves.MemberMoveClaim)
            newer.append(claim)
            return revision

        with self.connected(source), patch.object(moves, "member_move_revision", side_effect=admit_newer_move):
            outcome = pane_moves.move_worker(source, staff.authority_snapshot(), "claude2", "by hand", self.fixture.run_dir)
        admitted, = newer
        self.assertEqual((outcome, moves.read_member_move_claims(source.id).admitted),
                         (accounts.SessionMoveRefused(source.id, moves.MoveSuperseded(source.id).reason), admitted))

    def test_an_account_move_reads_the_hold_again_after_its_admission(self) -> None:
        admit = cast(Callable[..., object], vars(pane_moves)["_admit_worker_move"])
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))

                def admit_and_hold(*arguments: object, found: staff.StaffRow = source,
                                   state: staff.Paused | staff.Exited = hold) -> object:
                    _ = staff.set_hold(found.id, state)
                    return admit(*arguments)

                task = case.task(source)
                with patch.object(pane_moves, "_admit_worker_move", side_effect=admit_and_hold):
                    result = case.fixture.move(account)
                self.assertEqual(result.returncode, 0, result.stderr)
                case.check_kept_worker(replace(source, paused=case.current(source).paused, exited=case.current(source).exited),
                                       task, result.stdout)
                case.check_resume_on_the_new_account(source, account)

    def test_an_account_move_stops_the_live_session_of_a_held_worker_and_does_not_start_it(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                case.fixture.world.locations[case.pane(source)]["agent_status"] = "working"
                _ = staff.set_hold(source.id, hold)
                before, task = case.current(source), case.task(source)
                result = case.fixture.move(account)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(case.pane(source), case.fixture.world.foreground)
                case.check_kept_worker(before, task, result.stdout)
                case.check_resume_on_the_new_account(source, account)

    def test_an_account_move_keeps_a_held_parked_worker_stopped(self) -> None:
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                instance = f"dispatch-{source.name}"
                launch = progress_history.ParkedWorkerLaunch(str(source.current_session), "claude", "opus", "high", "", "", "")
                self.assertTrue(progress_history.record_worker_park(case.fixture.run_dir, source.id, instance, instance, launch=launch))
                case.stop_and_hold(source, hold)
                before, task = case.current(source), case.task(source)
                result = case.fixture.move(account)
                self.assertEqual(result.returncode, 0, result.stderr)
                case.check_kept_worker(before, task, result.stdout)
                _ = write_config_fixture(case.fixture.root / "conf/send.conf")
                with (patch.object(send, "STATE", case.fixture.root / "message"),
                      patch.object(review_hold, "request_kept_delivery")):
                    case.queue_result(source, instance)
                    code, output, errors = case.resume(source.id)
                self.assertEqual((code, len(case.fixture.world.requests)), (0, 1), output + errors)
                self.assertEqual(case.current(source).home, staff.SessionHome(case.fixture.account_home(account)))

    def test_a_retry_of_an_incomplete_move_starts_no_held_worker_and_closes_its_claim(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                world, old = case.fixture.world, case.transcript(source)
                with patch.object(world, "prompt", side_effect=OSError("Fixture prompt.")):
                    self.assertEqual(case.fixture.move(account).returncode, 1)
                moved = case.transcript(case.current(source))
                if moved != old:
                    # The real account homes share one transcript. The fixture starts a new file in the new home.
                    _ = moved.write_text(old.read_text() + moved.read_text())
                self.assertIsInstance(moves.read_member_move_claims(source.id).admitted, moves.MemberMoveClaim)
                case.stop_and_hold(source, hold)
                world.requests.clear()
                before, task = case.current(source), case.task(source)
                result = case.fixture.move(account)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((world.requests, case.prompts, case.current(source), case.task(source)), ([], [], before, task))
                self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
                case.check_resume_on_the_new_account(source, account)

    def test_a_failed_move_does_not_start_a_worker_that_was_held_before_the_way_back(self) -> None:
        recover = cast(Callable[..., object], vars(pane_moves)["_recover_claim_source"])
        # The fixture reads each old launch as a Claude launch, so only a Claude worker can go back.
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))

                def hold_and_recover(needed: object, found: staff.StaffRow = source,
                                     state: staff.Paused | staff.Exited = hold) -> object:
                    _ = staff.set_hold(found.id, state)
                    return recover(needed)

                refused = worker_panes.StartRefused(worker_panes.StartRefusal.PANE_NOT_AT_SHELL, "Fixture start.")
                with (patch.object(pane_moves, "_recover_claim_source", side_effect=hold_and_recover),
                      patch.object(worker_panes, "start_or_resume", return_value=refused) as start):
                    result = case.fixture.move(account)
                start.assert_called_once()
                self.assertEqual(result.returncode, 2, result.stderr)
                current = case.current(source)
                self.assertTrue(staff.is_paused_or_exited(current))
                self.assertEqual((current.current_session, case.task(source)["status"]), (source.current_session, "active"))
                self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE, result.stderr)

    def test_a_hand_move_reads_the_hold_again_on_the_locked_row_of_a_claude_worker(self) -> None:
        batch = stop_resume.move_sessions
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))

                def hold_and_move(*arguments: object, found: staff.StaffRow = source,
                                  state: staff.Paused | staff.Exited = hold, **options: object) -> object:
                    _ = staff.set_hold(found.id, state)
                    return cast(Callable[..., object], batch)(*arguments, **options)

                task = case.task(source)
                with (patch.object(stop_resume, "move_sessions", side_effect=hold_and_move),
                      patch.object(stop_resume, "_resume_move", side_effect=AssertionError("The move started a held worker."))):
                    result = accounts.move(source.id, account)
                assert isinstance(result, accounts.MoveStarted), result
                case.check_kept_worker(replace(source, paused=case.current(source).paused, exited=case.current(source).exited),
                                       task, result.stdout)
                case.check_resume_on_the_new_account(source, account)

    def test_a_retry_of_a_pending_hand_move_starts_no_held_worker(self) -> None:
        retry = cast(Callable[[str, str], int], vars(stop_resume)["_pending_move_command"])
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))
                with patch.object(stop_resume, "_resume_move", side_effect=OSError("Fixture start.")) as start:
                    self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStartFailed)
                    self.assertEqual(len(moves.pending_move_requests()), 1)
                    _ = staff.set_hold(source.id, hold)
                    before, task = case.current(source), case.task(source)
                    start.reset_mock()
                    with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
                        code = retry("retry", "")
                    self.assertEqual(code, 0, errors.getvalue())
                    start.assert_not_called()
                case.check_kept_worker(before, task, output.getvalue())
                self.assertEqual(tuple(moves.pending_move_requests()), ())
                case.check_resume_on_the_new_account(source, account)

    def test_a_detached_move_saves_the_account_of_a_worker_that_was_held_before_its_lock(self) -> None:
        for hold in HOLDS:
            for live in (True, False):
                with self.held_worker("claude", hold) as (case, source, account):
                    if not live:
                        case.fixture.world.end_agent(case.pane(source))
                    _ = staff.set_hold(source.id, hold)
                    before, task = case.current(source), case.task(source)
                    log = case.fixture.root / "batch.log"
                    code = stop_resume.main(["batch", "--target", account, "--log", str(log), "--user-command",
                                             "--staff-member", source.id, "--", source.id])
                    self.assertEqual(code, 0, log.read_text())
                    self.assertNotIn(case.pane(source), case.fixture.world.foreground)
                    result = cast(dict[str, object], json.loads(log.read_text().splitlines()[-1]))
                    self.assertEqual((result["result"], result["session_id"]), ("WorkerKeptStopped", source.id))
                    case.check_kept_worker(before, task, f"{source.id}: not started: {result['reason']}")
                    self.assertEqual(moves.read_move_progress(), ())
                    case.check_resume_on_the_new_account(source, account)

    def test_a_detached_move_of_a_held_worker_fails_when_its_account_is_not_saved(self) -> None:
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                case.stop_and_hold(source, hold)
                log = case.fixture.root / "batch.log"
                refused = accounts.SessionMoveRefused(source.id, "Fixture refusal.")
                with patch.object(pane_moves, "move_worker", return_value=refused):
                    code = stop_resume.main(["batch", "--target", account, "--log", str(log), "--user-command",
                                             "--staff-member", source.id, "--", source.id])
                self.assertEqual(code, 1, log.read_text())
                self.assertIn("Fixture refusal.", log.read_text())
                self.assertEqual([type(row.state) for move in moves.read_move_progress() for row in move.members], [moves.MemberMoveFailed])

    def test_a_detached_move_shows_a_held_worker_with_an_unconfirmed_last_step_as_moved(self) -> None:
        for reason in accounts.UnconfirmedMove:
            with self.held_worker("claude", HOLDS[0]) as (case, source, account):
                case.stop_and_hold(source, HOLDS[0])
                log = case.fixture.root / "batch.log"
                with patch.object(pane_moves, "move_worker", return_value=accounts.SessionMoveRefused(source.id, reason)):
                    code = stop_resume.main(["batch", "--target", account, "--log", str(log), "--user-command",
                                             "--staff-member", source.id, "--", source.id])
                self.assertEqual(code, 1, log.read_text())
                self.assertIn(reason, log.read_text())
                state, = (row.state for move in moves.read_move_progress() for row in move.members)
                assert isinstance(state, moves.MemberMoved), state
                self.assertEqual(state.target, account)

    def test_a_held_worker_with_an_unconfirmed_last_step_is_not_shown_as_running(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, account):
            case.stop_and_hold(source, HOLDS[0])
            with patch.object(pane_moves, "finish_worker_authority_claim", return_value=False):
                self.assertEqual(case.fixture.move(account).returncode, 1)
            shown, = moves.read_move_progress()
            case.check_shown_as_moved(shown)
            result = stop_results.WorkerKeptStopped(source.id, "Unrelated wording", account)
            self.assertEqual(accounts.worker_stopped_state(result), "paused")
            with patch.object(staff, "initial_snapshot", side_effect=OSError("unavailable")):
                self.assertEqual(accounts.worker_stopped_state(result), "")

    def move_open_switch(self, source: staff.StaffRow, family: staff.NativeFamily, at: str,
                         hold: staff.Paused | staff.Exited, *, retry: bool = True) -> moves.MoveProgress:
        account = f"{family}2"
        if family == "codex":
            self.set_workers_role(account)
        ready = accounts.PickReason(account, accounts.NoWindow(), accounts.NoWindow(), "ready")
        with patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity(account, (ready,))):
            self.stop_switch(source, family, at, account=account)
        world = self.fixture.world
        before = len(world.requests), len(world.stops), dict(world.foreground)
        saved, = moves.profile_submissions()
        with moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview):
            self.assertEqual(self.fixture.move(account).returncode, 1)
        held = staff.set_hold(source.id, hold)
        if retry:
            shown = self.press_retry(source)
        else:
            self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
            shown = moves.read_move_progress()[0]
        current = self.current(source)
        self.assertEqual((current.paused, current.exited), (held.paused, held.exited))
        self.assertEqual((len(world.requests), len(world.stops), world.foreground), before)
        return shown

    def test_retry_names_the_fenced_codex_account(self) -> None:
        with self.held_worker("codex", HOLDS[0]) as (case, source, _):
            shown = case.move_open_switch(source, "claude", "after the fence", HOLDS[0])
            state = shown.members[0].state
            assert isinstance(state, moves.MemberRetainedOnAccount), state
            self.assertEqual(state.account, "codex1")

    def test_first_move_counts_a_live_switch_on_the_target(self) -> None:
        for account in ("codex2", "codex1"):
            with self.held_worker("codex", HOLDS[0]) as (case, source, target):
                _ = staff.set_hold(source.id, HOLDS[0])
                result = stop_results.WorkerKeptStopped(source.id, "Open switch.", target, account)
                with patch.object(accounts, "_check_and_move_worker", return_value=accounts.PaneWorkerMove(source, result, ())):
                    self.assertIsInstance(accounts.move(source.id, target), accounts.MoveStarted)
                shown, = moves.read_move_progress()
                if account == target:
                    self.assertIsInstance(shown.members[0].state, moves.MemberAlreadyOnTarget)
                    self.assertIn('data-move-stage="running">1</b> running', case.moves_window())
                else:
                    self.assertIsInstance(shown.members[0].state, moves.MemberRetainedOnAccount)
                    self.assertIn("<strong>Not moved.</strong> Runs on codex1.", case.moves_window())

    def test_move_counts_a_live_switch_on_the_target(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, _):
            shown = case.move_open_switch(source, "codex", "prompt", HOLDS[0], retry=False)
            state = shown.members[0].state
            assert isinstance(state, moves.MemberMoved), state
            self.assertEqual(state.target, "codex2")
            self.assertFalse(state.kept_stopped)

    def test_move_keeps_the_failure_for_a_live_switch_elsewhere(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, _):
            shown = case.move_open_switch(source, "codex", "after the fence", HOLDS[0], retry=False)
            self.assertIsInstance(shown.members[0].state, moves.MemberMoveFailed)

    def test_retry_fails_when_the_live_target_was_not_saved(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            result = stop_results.WorkerKeptStopped(source.id, "Open switch.", stop_results.NoAccountSaved(), "claude2")
            now = datetime.now(timezone.utc)
            state = accounts.retry_without_start_state(result, "claude2", now)
            self.assertIsInstance(state, moves.MemberRetainedOnAccount)
            row = moves.MoveMemberProgress(moves.MoveMember(source.id, source.name), state, moves.MoveMemberKind.STAFF)
            progress = moves.MoveProgress("a" * 32, "workers", "claude2", "", moves.MoveInitiator.HAND, now, (row,))
            moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), now))
            for account, stage in (("claude2", "running"), ("claude3", "elsewhere")):
                reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc),
                                                 live_claude_accounts=frozenset({(str(source.current_session), account)}))
                with patch.object(worker_panes, "observe_parents") as observe:
                    history, actions = accounts_page.checked_move_history(moves.read_move_progress(), reading)
                observe.assert_not_called()
                self.assertIn((progress.batch_id, source.id), actions)
                board = accounts_page.moves_board(history, reading.checked_at, timezone.utc, actions)
                self.assertIn(f"<strong>Not moved.</strong> Runs on {account}.", board)
                self.assertIn(f'data-move-stage="{stage}">1</b> {stage}', board)

            failed = moves.MemberMoveFailed(now, timedelta(), "Unknown account.", "claude2")
            for unsaved in (False, True):
                member = replace(row, state=replace(failed, account_unsaved=unsaved))
                history = (replace(progress, members=(member,)),)
                with patch.object(pane_moves, "worker_accounts", return_value={source.id: "codex1"}) as pane:
                    observed = moves.local_move_retry_observations(history, (), (progress.batch_id,))
                self.assertEqual(pane.call_count, int(unsaved))
                self.assertEqual(observed[progress.batch_id, source.id].running_account, "codex1" if unsaved else None)

                live = {(str(source.current_session), account) for account in ("claude2", "claude3")}
                observed = moves.local_move_retry_observations(history, live, (progress.batch_id,))
                self.assertEqual(observed[progress.batch_id, source.id].running_account, "claude2")

    def test_moves_window_saves_confirmed_stops_in_one_read(self) -> None:
        first = self.worker("claude")
        second = self.fixture.worker("reviewer")
        parent = self.fixture.owner
        with self.connected(first):
            now = datetime.now(timezone.utc)
            rows = tuple(moves.MoveMemberProgress(
                moves.MoveMember(worker.id, worker.name),
                moves.MemberRetainedOnAccount(now, timedelta(), "Open switch.", "claude2", account="claude1",
                                              account_unsaved=worker == first), moves.MoveMemberKind.STAFF)
                for worker in (first, second, parent))
            progress = moves.MoveProgress("a" * 32, "workers", "claude2", "", moves.MoveInitiator.HAND, now, rows)
            moves.finish_move_progress(moves.TrackedMove(progress, moves.own_claim_owner(), now))
            unclear = {parent.id: [worker_panes.UncertainWorker(first, "Changing pane.")]}
            closed = {parent.id: [worker_panes.ClosedWorker(first), worker_panes.ClosedWorker(second)]}
            with (patch.object(worker_panes, "observe_parents", side_effect=[unclear, closed]) as observe,
                  patch.object(moves, "write_text_atomic", wraps=write_text_atomic) as write):
                _ = self.moves_window()
                write.assert_not_called()
                self.assertEqual(observe.call_count, 1)
                self.assertEqual(observe.call_args.kwargs["selection"],
                                 worker_panes.SelectedWorkerRows(frozenset((first.id, second.id))))
                _ = self.moves_window()
                saved, = moves.read_move_progress()
                for row, unsaved in zip(saved.members[:2], (True, False), strict=True):
                    self.assertEqual(row.state, moves.MemberMoveFailed(now, timedelta(), "Open switch.", "claude2",
                                                                       account_unsaved=unsaved, pane_stopped=True))
                self.assertNotIn("Runs on claude1.", self.moves_window())
                reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc),
                                                 live_claude_accounts=frozenset({(str(first.current_session), "claude3")}))
                history, actions = accounts_page.checked_move_history((saved,), reading)
                board = accounts_page.moves_board(history, reading.checked_at, timezone.utc, actions)
                self.assertIn("<strong>Not moved.</strong> Runs on claude3.", board)
                identity = str(first.current_session)
                account = accounts.StatusRow("codex1", "codex", "/codex1", "", ("workers",), 60, now, 0, "no", False,
                                             now, agent_accounts.UsageReadOutcome.OK, now,
                                             sessions=({"session": identity, "state": "paused"},))
                local = accounts.LocalRoleSessions({(Path(account.folder), "workers"): {identity: "paused"}},
                                                   {}, (), (), (), False, frozenset())
                paused = replace(reading, rows=(account,), live_claude_accounts=frozenset(), local_sessions=local)
                history, actions = accounts_page.checked_move_history((saved,), paused)
                board = accounts_page.moves_board(history, paused.checked_at, timezone.utc, actions)
                self.assertIn("<strong>Not moved.</strong> Runs on codex1.", board)
                self.assertEqual(observe.call_count, 2)
                write.assert_called_once()

            attempt = replace(rows[0], member=moves.MoveMember(first.id, "Retry name"))
            retry = replace(progress, batch_id="b" * 32, retry_of=progress.batch_id, members=(attempt,),
                            initiator=moves.MoveInitiator.CONSOLE)
            moves.finish_move_progress(moves.TrackedMove(retry, moves.own_claim_owner(), now))
            with (patch.object(worker_panes, "observe_parents", return_value=closed) as observe,
                  patch.object(moves, "write_text_atomic", wraps=write_text_atomic) as write):
                _ = self.moves_window()
                write.assert_called_once()
                self.assertEqual(moves.read_tracked_move(retry.batch_id).progress.members[0].state, saved.members[0].state)
                self.assertNotIn("Runs on claude1.", self.moves_window())
                observe.assert_called_once()
                write.assert_called_once()

    def test_a_finished_switch_reports_the_live_account_of_a_paused_worker(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "finish_member_move")
            held = staff.set_hold(source.id, HOLDS[0])
            result = pane_moves.move_worker(held, staff.authority_snapshot(), "claude2", "by hand", self.fixture.root)
            assert isinstance(result, stop_results.WorkerKeptStopped), result
            self.assertIsInstance(result.saved_account, stop_results.NoAccountSaved)
            self.assertEqual(result.running_account, "codex1")
            self.assertTrue(accounts.worker_needs_move_row(source.id, "claude2", result))
            self.assertEqual(result.reason, staff.stay_stopped_reason(held, live=True))
            self.assertFalse(moves.has_open_family_switch(source.id))

    def test_retry_keeps_a_live_switch_on_the_source(self) -> None:
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, _):
                shown = case.move_open_switch(source, "codex", "after the fence", hold)
                state = shown.members[0].state
                assert isinstance(state, moves.MemberRetainedOnAccount), state
                self.assertEqual(state.account, "claude1")
                self.assertEqual(state.reason, staff.stay_stopped_reason(case.current(source), live=True))
                self.assertIn("<strong>Not moved.</strong> Runs on claude1.", case.moves_window())
                case.fixture.world.end_agent(case.pane(source))
                self.assertNotIn("Runs on claude1.", case.moves_window())

    def test_retry_counts_a_live_switch_on_the_target(self) -> None:
        families: tuple[staff.NativeFamily, ...] = ("codex", "claude")
        for family, hold in zip(families, HOLDS, strict=True):
            with self.held_worker(family, hold) as (case, source, _):
                target = "claude" if family == "codex" else "codex"
                shown = case.move_open_switch(source, target, "prompt", hold)
                state = shown.members[0].state
                assert isinstance(state, moves.MemberAlreadyOnTarget), state
                self.assertEqual(state.target, f"{target}2")
                self.assertFalse(state.kept_stopped)
                self.assertIn('data-move-stage="running">1</b> running', case.moves_window())

    def test_a_retry_that_cannot_give_a_held_worker_the_account_keeps_its_failure(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "finish_member_move")
            self.fixture.world.end_agent(self.pane(source))
            _ = staff.set_hold(source.id, HOLDS[0])
            failed = accounts.SessionMoveRefused(source.id, "Fixture refusal.")
            with patch.object(pane_moves, "move_worker", return_value=failed):
                self.assertIsInstance(accounts.move(source.id, "claude2"), accounts.MoveStartFailed)
            self.check_shown_as_not_moved(self.press_retry(source))

    def test_a_retry_of_a_held_worker_without_a_conversation_keeps_its_failure(self) -> None:
        for route in ("worker", "session"):
            with self.subTest(route), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude", open_task=False)
                with case.connected(source):
                    pane = case.pane(source)
                    case.fixture.world.end_agent(pane)
                    _ = case.fixture.world.locations.pop(pane)
                    refused = Mock(return_value=accounts.SessionMoveRefused(source.id, "Fixture refusal."))
                    with case.paused_before_its_row_lock(source, refused):
                        self.assertIsInstance(accounts.move(source.id, "claude2"), accounts.MoveStartFailed)
                    # A worker that is held at the retry uses the worker route.
                    _ = staff.set_hold(source.id, HOLDS[1] if route == "worker" else staff.Active())
                    missing = restart.NoConversationToResume("Fixture transcript.")
                    with patch.object(pane_moves, "_source_account", side_effect=missing) as read:
                        shown = case.press_retry(source) if route == "worker" else case.run_session_retry(source)
                    read.assert_called()
                    case.check_shown_as_not_moved(shown)
                    state = shown.members[0].state
                    assert isinstance(state, moves.MemberMoveFailed)
                    self.assertTrue(state.account_unsaved)

    def test_a_retry_counts_a_worker_as_running_only_if_its_session_runs(self) -> None:
        # A Codex worker always uses the worker route.
        routes: tuple[tuple[str, staff.NativeFamily], ...] = (("worker", "codex"), ("session", "claude"), ("first", "claude"))
        for route, family in routes:
            states: tuple[str, ...] = ("idle pane", "no pane")
            if route != "first":
                states += ("stopped pane on the target", "live session on the target")
            for found in states:
                with self.subTest(route=route, family=family, found=found), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    live = found == "live session on the target"
                    source, account = case.worker(family, open_task=live), f"{family}2"
                    if family == "codex":
                        case.set_workers_role(account)
                    else:
                        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.",
                                                                       datetime.now(timezone.utc).isoformat()))
                    with case.connected(source):
                        case.check_retry_of_a_worker_that_resumed(source, account, route, found)

    def check_retry_of_a_worker_that_resumed(self, source: staff.StaffRow, account: str, route: str, found: str) -> None:
        """Move a worker that resumes before the first move or Retry locks its row."""
        world, pane = self.fixture.world, self.pane(source)
        if found == "live session on the target":
            self.assertEqual(self.fixture.move(account).returncode, 0)
            for record in moves.read_move_progress():
                moves.remove_move_progress(record.batch_id)
        elif found != "idle pane":
            world.end_agent(pane)
            if found == "no pane":
                _ = world.locations.pop(pane)
        if route != "first":
            _ = staff.set_hold(source.id, HOLDS[0])
            with patch.object(pane_moves, "move_worker", return_value=accounts.SessionMoveRefused(source.id, "Fixture refusal.")):
                self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStartFailed)
            failed, = moves.read_move_progress()
            self.assertIsInstance(failed.members[0].state, moves.MemberMoveFailed)
        if found in ("idle pane", "no pane"):
            self.assertEqual(moves.member_pin(source.id, "workers" if account == "codex2" else "showrunners",
                                              test_member=False), moves.FollowMemberGroup())
            if account == "codex2":
                _ = moves.pin_member(source.id, "workers", "codex1", test_member=False, action=moves.MemberPinAction.ROLLBACK)
                self.assertEqual(moves.member_pin(source.id, "workers", test_member=False),
                                 note_file.NumberedAccountLabel("codex", 1))
        starts, move_worker, outcomes = len(world.requests), cast(Callable[..., object], pane_moves.move_worker), list[object]()

        def resume_and_move(*arguments: object, **options: object) -> object:
            _ = staff.set_hold(source.id, NO_HOLD)
            outcomes.append(move_worker(*arguments, **options))
            return outcomes[-1]

        if route == "first":
            with self.paused_before_its_row_lock(source, resume_and_move):
                self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
            self.assertEqual(moves.read_move_progress(), ())
            outcome, = outcomes
            self.check_next_assignment(source, account, found, pane, outcome)
            return

        saved = patch.object(pane_moves, "_source_account", return_value=account) if found.startswith("stopped") else nullcontext()
        with saved:
            if route == "session":
                _ = staff.set_hold(source.id, NO_HOLD)
                shown = self.run_session_retry(source, resume_and_move)
            else:
                with patch.object(pane_moves, "move_worker", side_effect=resume_and_move):
                    shown = self.press_retry(source)
        self.assertEqual(len(world.requests), starts)
        outcome, = outcomes
        state = shown.members[0].state
        assert isinstance(state, moves.MemberAlreadyOnTarget), state
        self.assertEqual(state.target, account)
        if found == "live session on the target":
            self.assertIsInstance(outcome, stop_results.ClaudeUp)
            self.assertFalse(state.kept_stopped)
            for page in (self.moves_window(), accounts_page.moves_dialog((shown,), timezone.utc)):
                self.assertIn('data-move-stage="running">1</b> running', page)
            return
        self.check_shown_as_moved(shown, idle=True)
        self.assertTrue(state.kept_stopped)
        if found == "stopped pane on the target":
            self.assertEqual(outcome, accounts.SessionMoveRefused(source.id, f"already on {account}", 0))
        else:
            self.check_next_assignment(source, account, found, pane, outcome)

    def check_next_assignment(self, source: staff.StaffRow, account: str, found: str, pane: str, outcome: object, *,
                              follows_route: bool = False) -> None:
        world = self.fixture.world
        expected = (accounts.SessionIdlePaneClosed(source.id) if found == "idle pane"
                    else accounts.SessionMoveRefused(source.id, "nothing to move", 0))
        self.assertEqual(outcome, expected)
        self.assertNotIn(pane, world.locations)
        self.assertEqual((world.requests, self.prompts), ([], []))
        self.check_assignment_account(source, account, follows_route=follows_route)

    def check_assignment_account(self, source: staff.StaffRow, account: str, *, follows_route: bool = False) -> None:
        """Assign one task without an account override and check the launch."""
        world = self.fixture.world
        codex = account == "codex2"
        pin = moves.member_pin(source.id, "workers" if codex else "showrunners", test_member=False)
        phase = {"id": "2", "title": "Workers", "instance_id": "phase-two", "status": "active", "started_at": 1}
        state = self.fixture.run_dir / "progress_history_state.json"
        saved = cast(dict[str, object], json.loads(state.read_text()))
        (self.fixture.run_dir / "history.jsonl").touch()
        saved.update(open_phases=[phase], events=[], project={}, unit="unit")
        saved["pass"] = {source.name: {**self.task(source), "phase": phase}}
        _ = state.write_text(json.dumps(saved))
        prompt = self.fixture.run_dir / "next.md"
        _ = prompt.write_text("Review the change.")

        if codex:
            with (self.fixture.root / "conf/direct.conf").open("a") as config:
                _ = config.write("# range: 1..600\nworker_settle_seconds=1\n")

        def submit(client: herdr.Herdr, opened: worker_panes.OpenWorker, action: str, line: str, *,
                   on_submission: Callable[[], object]) -> None:
            self.assertEqual(action, "prompt")
            _ = on_submission()
            client.prompt(opened.pane, line, target=str(opened.row.current_session))

        with (patch.object(herdr, "launch_prepared_agent", side_effect=world.launch),
              patch.object(worker, "_agent_command", side_effect=submit), redirect_stderr(StringIO()) as errors):
            result = worker.assign(self.fixture.owner_id, "impl", prompt, name=source.name, session_dir=self.fixture.run_dir,
                                   slot=source.name, phase="2", kind="impl", launcher_command=["assign.sh", "--to", source.name])
        self.assertIs(result, worker.DispatchSubmission.SUBMITTED, (pin, errors.getvalue()))
        (_, _, environment), = world.requests
        home = environment["CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR"]
        expected = moves.FollowMemberGroup() if codex or follows_route else note_file.NumberedAccountLabel("claude", 2)
        self.assertEqual((pin, home), (expected, str(self.fixture.account_home(account))))

    def test_an_idle_move_leaves_the_next_task_to_the_assignment(self) -> None:
        for event in ("interruption", "assignment", "task in another run"):
            with self.subTest(event=event), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude", open_task=False)
                role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.",
                                                               datetime.now(timezone.utc).isoformat()))
                with case.connected(source):
                    case.check_move_after_pin(source, event)

    def check_move_after_pin(self, source: staff.StaffRow, event: str) -> None:
        world, pane = self.fixture.world, self.pane(source)
        if event == "assignment":
            world.end_agent(pane)
            _ = world.locations.pop(pane)
        pin = cast(Callable[..., bool], moves.pin_member)

        second_run = self.fixture.root / "second-run"

        def during_pin(*args: object, **options: object) -> bool:
            if event == "task in another run":
                if self.fixture.run_dir != second_run:
                    second_run.mkdir()
                    self.fixture.run_dir = second_run
                    self.fixture.dispatch(source)
                return pin(*args, **options)
            saved = pin(*args, **options)
            if event == "interruption":
                raise InterruptedError("Interrupted after the pin.")
            self.check_assignment_account(source, "claude2")
            return saved

        def move() -> accounts.SessionMoveOutcome:
            return pane_moves.move_worker(self.current(source), staff.authority_snapshot(), "claude2", "by hand",
                                          self.fixture.run_dir)

        with patch.object(moves, "pin_member", side_effect=during_pin):
            outcome = move()
        if event == "interruption":
            self.assertEqual(outcome, accounts.SessionMoveRefused(source.id, "Interrupted after the pin."))
            self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
            self.check_next_assignment(source, "claude2", "idle pane", pane, move())
        elif event == "task in another run":
            self.assertIsInstance(outcome, stop_results.ClaudeUp, outcome)
            self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("claude2")))
            self.assertEqual([prompt.count(f"Continue pass dispatch-{source.name} ") for prompt in self.prompts], [1])
        else:
            self.assertIsInstance(outcome, stop_results.ClaudeUp, outcome)
            self.assertEqual((len(world.requests), len(self.prompts)), (1, 1))

    def test_a_detached_move_of_a_worker_that_resumed_without_work_gives_the_plain_reason(self) -> None:
        cases: tuple[tuple[Callable[[str], accounts.SessionMoveOutcome], str], ...] = (
            (lambda member: accounts.SessionMoveRefused(member, "nothing to move", 0), "nothing to move"),
            (accounts.SessionIdlePaneClosed, "idle pane closed; the next assign starts it"))
        for outcome, reason in cases:
            with self.subTest(reason), self.held_worker("claude", HOLDS[0]) as (case, source, account):
                case.stop_and_hold(source, HOLDS[0])
                old = case.save_older_failure(source)
                log = case.fixture.root / "batch.log"
                with patch.object(pane_moves, "move_worker", return_value=outcome(source.id)):
                    code = stop_resume.main(["batch", "--target", account, "--log", str(log), "--user-command",
                                             "--staff-member", source.id, "--", source.id])
                self.assertEqual(code, 0, log.read_text())
                result = cast(dict[str, object], json.loads(log.read_text().splitlines()[-1]))
                self.assertEqual((result["result"], result["reason"]), ("WorkerKeptStopped", reason))
                self.assertEqual(len(moves.read_move_progress()), 1)
                case.check_not_settled(old)

    @contextmanager
    def paused_before_its_row_lock(self, source: staff.StaffRow, during: Callable[..., object]) -> Generator[None]:
        """Pause the worker after the session move saved its record. During replaces the move of its pane."""
        run = cast(Callable[..., object], vars(stop_resume)["_run_moves"])

        def pause_and_run(*arguments: object, **options: object) -> object:
            _ = staff.set_hold(source.id, HOLDS[0])
            return run(*arguments, **options)

        with (patch.object(stop_resume, "_run_moves", side_effect=pause_and_run),
              patch.object(pane_moves, "move_worker", side_effect=during) as move):
            yield
        move.assert_called_once()

    def check_shown_as_moved(self, shown: moves.MoveProgress, *, idle: bool = False) -> None:
        """Prove that the card and the Moves window tell the move of the one stopped worker, and count no running worker."""
        for page in (self.moves_window(), accounts_page.moves_dialog((shown,), timezone.utc)):
            text = (f"had no task at the move to {shown.target}." if idle
                    else f"was paused at the move to {shown.target}.")
            self.assertIn(f">showrunner/director/writer {text}<", page)
            self.assertNotIn("</b> running", page)
            self.assertNotIn("attention", page)

    def check_shown_as_not_moved(self, shown: moves.MoveProgress) -> None:
        """Prove that the card and the Moves window tell that the one worker did not move, and count no running worker."""
        self.assertIsInstance(shown.members[0].state, moves.MemberMoveFailed)
        for page in (self.moves_window(), accounts_page.moves_dialog((shown,), timezone.utc)):
            self.assertIn("<strong>Not moved.</strong></td>", page)
            self.assertNotIn("</b> running", page)
            self.assertNotIn("writer moved.<", page)

    def run_session_retry(self, source: staff.StaffRow, during: Callable[..., object] = pane_moves.move_worker) -> moves.MoveProgress:
        """Retry the one failed move by the session route. The worker pauses before the move locks its row.

        During replaces the move of its pane."""
        failed, = moves.read_move_progress()
        with patch.object(stop_resume, "_detach") as detach:
            self.assertIsInstance(stop_resume.start_console_retry(failed.batch_id, source.id), stop_resume.ConsoleRetryStarted)
        arguments = cast(list[str], detach.call_args.args[0])
        log = self.fixture.root / "retry.log"
        with (self.paused_before_its_row_lock(source, during),
              patch.dict(os.environ, {"ACCOUNTS_RETRY_BATCH": failed.batch_id, "ACCOUNTS_MOVE_INITIATOR": moves.MoveInitiator.CONSOLE.value})):
            code = stop_resume.main([arguments[0], "--log", str(log), *arguments[1:]])
        self.assertEqual(code, 0, log.read_text())
        shown, = accounts_page.join_move_retries(moves.read_move_progress())
        self.assertEqual(shown.batch_id, failed.batch_id)
        return shown

    def shown_moves(self) -> tuple[int, list[str]]:
        """Count the cards of the Accounts page and give the text of each row in the Moves window."""
        history = moves.read_move_progress()
        now = datetime.now(timezone.utc)
        table = cast(Callable[..., str], vars(accounts_page)["_move_history"])(accounts_page.move_cards(history), timezone.utc, ())
        # The first cell of a move has its time. The table of failed members in a move has names there.
        rows = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", row)).split())
                for row in re.split(r"(?=<tr[^>]*><td[^>]*>\w{3} \d)", table)[1:]]
        return accounts_page.moves_board(history, now, timezone.utc).count('class="mv-current"'), rows

    def test_a_session_move_shows_one_row_while_it_moves_a_worker_that_paused(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, account):
            case.fixture.world.end_agent(case.pane(source))
            move_worker = pane_moves.move_worker
            seen: list[tuple[list[moves.MoveMemberState], int, list[str]]] = []

            def during(*arguments: object, **options: object) -> object:
                seen.append(([row.state for move in moves.read_move_progress() for row in move.members], *case.shown_moves()))
                return cast(Callable[..., object], move_worker)(*arguments, **options)

            with case.paused_before_its_row_lock(source, during):
                result = accounts.move(source.id, account)
            self.assertIsInstance(result, accounts.MoveStarted, result)
            (states, cards, rows), = seen
            self.assertEqual(([type(state) for state in states], cards, len(rows)), ([moves.MemberMoving], 1, 1), rows)
            self.assertIn("1 stopping", rows[0])

    def test_a_session_move_leaves_no_record_after_it_moved_a_worker_that_paused(self) -> None:
        nothing = Mock(return_value=accounts.SessionMoveRefused("", "nothing to move", 0))
        for move_worker in (cast(Callable[..., object], pane_moves.move_worker), nothing):
            with self.held_worker("claude", HOLDS[0]) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))
                with (case.paused_before_its_row_lock(source, move_worker),
                      patch.object(moves, "write_move_progress", wraps=moves.write_move_progress) as write):
                    result = accounts.move(source.id, account)
                self.assertIsInstance(result, accounts.MoveStarted, result)
                self.assertTrue(all(cast(moves.TrackedMove, call.args[0]).progress.members for call in write.call_args_list))
                self.assertEqual((moves.read_move_progress(), case.shown_moves()), ((), (0, [])))

    def test_a_session_move_shows_one_failure_of_a_worker_that_paused_and_its_retry_ends_it(self) -> None:
        for refused in (accounts.SessionMoveRefused("", "Fixture refusal.", failure_kind=moves.MoveFailureKind.NO_USAGE, stopped=True),
                        accounts.SessionMoveRefused("", "Fixture refusal.", runs_on="claude1")):
            with self.held_worker("claude", HOLDS[0]) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))
                with case.paused_before_its_row_lock(source, Mock(return_value=refused)):
                    result = accounts.move(source.id, account)
                self.assertIsInstance(result, accounts.MoveStartFailed, result)
                states = [row.state for move in moves.read_move_progress() for row in move.members]
                cards, rows = case.shown_moves()
                self.assertEqual((len(states), cards, len(rows)), (1, 1, 1), rows)
                state = states[0]
                assert isinstance(state, moves.MemberMoveFailed), state
                self.assertEqual((state.reason, state.target, state.stopped, state.failure_kind),
                                 (refused.reason, account, refused.stopped, refused.failure_kind))
                self.assertEqual(state.account if isinstance(state, moves.MemberRetainedOnAccount) else "", refused.runs_on)
                self.assertEqual(rows[0].count("1 worker needs attention"), 1, rows)
                shown = case.press_retry(source)
                case.check_shown_as_moved(shown)
                self.assertIsInstance(shown.members[0].state, moves.MemberAlreadyOnTarget)

    def test_a_session_move_shows_the_reason_when_the_move_of_a_worker_that_paused_raises(self) -> None:
        for error in (staff.StaffNotFound(staff.StaffId("missing")), OldRecorderState(Path("/fixture"))):
            with self.held_worker("claude", HOLDS[0]) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))
                with case.paused_before_its_row_lock(source, Mock(side_effect=error)), self.assertRaises(type(error)) as raised:
                    _ = accounts.move(source.id, account)
                self.assertIs(raised.exception, error)
                state, = (row.state for move in moves.read_move_progress() for row in move.members)
                assert isinstance(state, moves.MemberMoveFailed), state
                self.assertEqual((state.reason, state.target), (str(error), account))
                _, rows = case.shown_moves()
                self.assertEqual(len(rows), 1, rows)
                self.assertIn("1 not moved 1 worker needs attention", rows[0])

    def test_a_session_retry_of_a_worker_that_paused_ends_the_failed_row(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, account):
            case.fixture.world.end_agent(case.pane(source))
            with patch.object(stop_resume, "_resume_move", side_effect=OSError("Fixture start.")):
                self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStartFailed)
            shown = case.run_session_retry(source)
            self.assertEqual([type(row.state) for row in shown.members], [moves.MemberAlreadyOnTarget])
            case.check_shown_as_moved(shown)

    def test_a_session_move_of_two_workers_drops_only_the_row_of_the_one_that_paused(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, account):
            other = case.fixture.worker("tester")
            for row in (source, other):
                case.fixture.world.end_agent(case.pane(row))
            move_worker = pane_moves.move_worker
            seen: list[tuple[int, list[str]]] = []

            def during(*arguments: object, **options: object) -> object:
                seen.append(case.shown_moves())
                return cast(Callable[..., object], move_worker)(*arguments, **options)

            started = stop_results.ClaudeUp(str(other.current_session), case.pane(other), account)
            with (case.paused_before_its_row_lock(source, during),
                  patch.object(stop_resume, "_resume_move", return_value=started) as resume):
                results = stop_resume.move_sessions([source.id, other.id], account, why="", user_command=True,
                                                    staff_members=(source.id, other.id))
            resume.assert_called_once()
            self.assertEqual([type(result) for result in results], [stop_results.WorkerKeptStopped, stop_results.ClaudeUp], results)
            (cards, rows), = seen
            self.assertEqual((cards, len(rows)), (1, 1), rows)
            self.assertIn("1 stopping 1 running", rows[0])
            move, = moves.read_move_progress()
            self.assertEqual([(row.member.reference, type(row.state)) for row in move.members], [(other.id, moves.MemberMoved)])
            cards, rows = case.shown_moves()
            self.assertEqual((cards, len(rows)), (1, 1), rows)
            self.assertIn(" 1 running ", rows[0])
            self.assertNotIn("stopping", rows[0])

    def save_older_failure(self, source: staff.StaffRow) -> moves.TrackedMove:
        """Save an ended move to another account that failed for this worker and moved another worker."""
        at = datetime.now(timezone.utc) - timedelta(seconds=10)
        states: tuple[tuple[str, moves.MoveMemberState], ...] = (
            (source.id, moves.MemberRetainedOnAccount(at, timedelta(seconds=1), "Fixture refusal.", "claude3", account="claude1")),
            ("other", moves.MemberMoved(at, timedelta(seconds=1), target="claude3")))
        rows = tuple(moves.MoveMemberProgress(moves.MoveMember(reference, "fixture"), state, moves.MoveMemberKind.STAFF)
                     for reference, state in states)
        record = moves.TrackedMove(moves.MoveProgress("a" * 32, "workers", "claude3", "", moves.MoveInitiator.HAND, at, rows),
                                   moves.own_claim_owner(), at, ended=at)
        moves.write_move_progress(record)
        self.assertIn("1 worker needs attention", self.moves_window())
        return record

    def check_settled(self, failed: moves.TrackedMove, account: str, hold: staff.Paused | staff.Exited = HOLDS[0]) -> None:
        """Prove that the failed first row of a move shows as moved, and that the record stays the same."""
        row, *others = failed.progress.members
        state = row.state
        assert isinstance(state, moves.MemberMoveFailed), state
        self.assertNotIn("attention", self.moves_window())
        window = accounts_page.moves_dialog((moves.read_tracked_move(failed.progress.batch_id).progress,), timezone.utc)
        # The line is for a worker on the target of the row. The page counts a worker on another account as elsewhere.
        elsewhere = int(failed.progress.target != account)
        status = "paused" if isinstance(hold, staff.Paused) else "exited"
        line = f">{row.member.name} {'was paused' if status == 'paused' else 'had exited'} at the move to {account}.<"
        self.assertEqual((window.count(line), window.count("</b> elsewhere"), window.count("</b> running")),
                         (1 - elsewhere, elsewhere, int(bool(others))))
        moved = replace(row, state=moves.MemberMoved(state.ended, state.elapsed, target=account, later=True,
                                                   kept_stopped=True, stopped_state=status))
        self.assertEqual(moves.read_tracked_move(failed.progress.batch_id),
                         replace(failed, progress=replace(failed.progress, members=(moved, *others))))

    def test_a_good_move_of_a_held_worker_ends_its_older_failure(self) -> None:
        for way in ("hand move", "session move", "move of all workers", "move to the saved account"):
            with self.subTest(way), self.held_worker("claude", HOLDS[0]) as (case, source, account):
                if way == "move to the saved account":
                    case.stop_and_hold(source, HOLDS[0])
                    self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
                old = case.save_older_failure(source)
                if way == "session move":
                    case.fixture.world.end_agent(case.pane(source))
                    with case.paused_before_its_row_lock(source, pane_moves.move_worker):
                        self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
                else:
                    if way != "move to the saved account":
                        case.stop_and_hold(source, HOLDS[0])
                    if way == "move of all workers":
                        self.assertEqual(case.fixture.move(account).returncode, 0)
                    else:
                        self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
                self.assertEqual(len(moves.read_move_progress()), 1)
                case.check_settled(old, account)

    def check_not_settled(self, failed: moves.TrackedMove) -> None:
        """Prove that the failed row of an older move did not change."""
        self.assertEqual(moves.read_tracked_move(failed.progress.batch_id), failed)
        self.assertIn("1 worker needs attention", self.moves_window())

    def test_a_move_of_all_workers_saves_the_account_of_a_held_worker_without_work_and_pane(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.subTest(family=family, hold=hold), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker(family, open_task=False)
                with case.connected(source):
                    case.stop_and_hold(source, hold)
                    _ = case.fixture.world.locations.pop(case.pane(source))
                    old = case.save_older_failure(source)
                    result = case.fixture.move(f"{family}2")
                self.assertEqual((result.returncode, case.fixture.world.requests), (0, []), result.stderr)
                # A Codex worker uses the account of the workers role, so the move saves no account of its own.
                self.assertEqual(moves.member_pin(source.id, moves.member_group(source), test_member=False),
                                 moves.FollowMemberGroup() if family == "codex" else note_file.NumberedAccountLabel("claude", 2))
                case.check_settled(old, f"{family}2", hold)

    def test_a_group_move_finishes_the_claim_when_the_task_ends_during_admission(self) -> None:
        source = self.worker("claude")
        pin = cast(Callable[..., bool], moves.pin_member)

        def finish_task(*args: object, **options: object) -> bool:
            saved = pin(*args, **options)
            self.fixture.dispatch(source, status="completed")
            return saved

        with self.connected(source), patch.object(moves, "pin_member", side_effect=finish_task):
            result = self.fixture.move("claude2")
        self.assertEqual(result.outcomes, (accounts.SessionIdlePaneClosed(source.id),), result.stderr)
        self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_the_second_group_move_selects_the_next_account_when_the_first_task_ends(self) -> None:
        source = self.worker("claude")
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.",
                                                      datetime.now(timezone.utc).isoformat()))
        pin = cast(Callable[..., bool], moves.pin_member)
        lock = cast(Callable[[], AbstractContextManager[None]], vars(accounts)["_worker_moves_run"])
        saving, competing = Event(), Event()

        def finish_task(*args: object, **options: object) -> bool:
            saving.set()
            _ = competing.wait()
            saved = pin(*args, **options)
            self.fixture.dispatch(source, status="completed")
            return saved

        @contextmanager
        def second_lock() -> Generator[None]:
            with accounts.hold_workers_move_for_stop() as held:
                self.assertIs(held, file_lock.LockResult.BUSY)
            competing.set()
            with lock():
                yield

        with self.connected(source), ThreadPoolExecutor(1) as pool, patch.object(moves, "pin_member", side_effect=finish_task):
            first = pool.submit(copy_context().run, self.fixture.move, "claude2")
            first.add_done_callback(lambda _: saving.set())
            _ = saving.wait()
            try:
                with patch.object(accounts, "_worker_moves_run", new=second_lock):
                    second = self.fixture.move("claude1")
            finally:
                competing.set()
            self.assertEqual(first.result().outcomes, (accounts.SessionIdlePaneClosed(source.id),))
            self.assertEqual(second.returncode, 0, second.stderr)
            self.check_assignment_account(source, "claude1", follows_route=True)

    def test_role_and_profile_moves_of_an_idle_worker(self) -> None:
        for change in ("group role", "profile without pane", "profile with pane"):
            with self.subTest(change=change), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude", open_task=False)
                world, pane = case.fixture.world, case.pane(source)
                with case.connected(source):
                    if change == "group role":
                        outcome = accounts.restart_workers({source.id: ""}, "claude2", why="Role change.")[source.id]
                    else:
                        if change == "profile without pane":
                            world.end_agent(pane)
                            _ = world.locations.pop(pane)
                        outcome = accounts.move_profile_account(source, staff.authority_snapshot(), "claude2", "edit", "claude1")
                self.assertEqual(outcome, accounts.SessionIdlePaneClosed(source.id))
                self.assertEqual(moves.member_pin(source.id, "showrunners", test_member=False),
                                 note_file.NumberedAccountLabel("claude", 2) if change != "group role" else moves.FollowMemberGroup())
                self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)
                self.assertEqual((world.requests, case.prompts), ([], []))

    def test_a_move_that_closes_an_idle_pane_keeps_the_older_failure(self) -> None:
        source = self.worker("claude", open_task=False)
        with self.connected(source):
            old = self.save_older_failure(source)
            result = self.fixture.move("claude2")
        self.assertEqual(result.outcomes, (accounts.SessionIdlePaneClosed(source.id),), result.stderr)
        self.assertEqual(moves.member_pin(source.id, moves.member_group(source), test_member=False), moves.FollowMemberGroup())
        self.check_not_settled(old)

    def test_a_move_of_a_held_worker_that_runs_the_other_program_keeps_the_older_failure(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "finish_member_move")
            self.fixture.world.end_agent(self.pane(source))
            _ = staff.set_hold(source.id, HOLDS[0])
            old = self.save_older_failure(source)
            result = accounts.move(source.id, "claude2")
        assert isinstance(result, accounts.MoveStarted), result
        self.assertIn(f"{source.id}: not started: ", result.stdout)
        self.assertEqual(models_registry.member_family(self.current(source)), "codex")
        self.check_not_settled(old)

    def test_a_failed_move_of_a_held_worker_keeps_its_older_failure_until_a_good_move(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, account):
            old = case.save_older_failure(source)
            case.stop_and_hold(source, HOLDS[0])
            with patch.object(pane_moves, "move_worker", return_value=accounts.SessionMoveRefused(source.id, "Fixture refusal.")):
                self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStartFailed)
            self.assertEqual(moves.read_tracked_move(old.progress.batch_id), old)
            new, _ = moves.read_move_progress()
            self.assertEqual([type(row.state) for row in new.members], [moves.MemberMoveFailed])
            failed = moves.read_tracked_move(new.batch_id)
            self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
            for record in (old, failed):
                case.check_settled(record, account)

    def test_a_running_session_move_keeps_the_result_of_a_later_hand_move(self) -> None:
        with self.held_worker("claude", HOLDS[0]) as (case, source, account):
            other = case.fixture.worker("tester")
            for row in (source, other):
                case.stop_and_hold(row, HOLDS[0])
            run = cast(Callable[..., object], vars(stop_resume)["_run_pane_move"])
            refused = accounts.SessionMoveRefused(source.id, "Fixture refusal.")

            def run_pane_move(batch: object, session: str, member: staff.StaffId, why: str) -> object:
                if member == source.id:
                    with patch.object(pane_moves, "move_worker", return_value=refused):
                        return run(batch, session, member, why)
                # The batch has the failed row of the first worker. A hand move of that worker passes now.
                self.assertIsInstance(accounts.move(source.id, account), accounts.MoveStarted)
                with patch.object(pane_moves, "move_worker", return_value=replace(refused, session_id=other.id)):
                    return run(batch, session, member, why)

            with patch.object(stop_resume, "_run_pane_move", side_effect=run_pane_move):
                _ = stop_resume.move_sessions([source.id, other.id], account, why="", user_command=True,
                                              staff_members=(source.id, other.id))
            move, = moves.read_move_progress()
            first, second = (row.state for row in move.members)
            assert isinstance(first, moves.MemberMoved), first
            self.assertTrue(first.later)
            self.assertIsInstance(second, moves.MemberMoveFailed)

    def test_a_hand_move_with_an_old_staff_copy_ends_and_asks_for_a_new_move(self) -> None:
        batch = stop_resume.move_sessions
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                case.fixture.world.end_agent(case.pane(source))
                old = staff.authority_snapshot()
                _ = staff.set_hold(source.id, hold)
                record = staff.authority_snapshot()
                with (patch.object(staff, "local_snapshot", return_value=old),
                      patch.object(staff, "initial_snapshot", return_value=record),
                      patch.object(stop_resume, "move_sessions", side_effect=batch) as attempts):
                    result = accounts.move(source.id, account)
                attempts.assert_called_once()
                assert isinstance(result, accounts.MoveStartFailed), result
                self.assertIn("the worker changed during the move; run the move again", result.stdout + result.stderr)
                self.assertEqual((case.fixture.world.requests, case.prompts), ([], []))

    def test_a_hand_move_of_a_held_document_worker_keeps_the_session_move(self) -> None:
        for hold in HOLDS:
            with self.held_worker("claude", hold) as (case, source, account):
                case.stop_and_hold(source, hold)
                started = stop_results.ClaudeUp(str(source.current_session), case.pane(source), account)
                with (patch.object(staff.StaffRow, "is_document_worker", new_callable=PropertyMock, return_value=True),
                      patch.object(stop_resume, "_resume_move", return_value=started) as start):
                    result = accounts.move(source.id, account)
                start.assert_called_once()
                self.assertIsInstance(result, accounts.MoveStarted, result)

    def check_unreadable_hold(self, unreadable: tuple[int, ...]) -> tuple[staff.StaffRow, accounts.SessionMoveRefused]:
        """Move a live worker that is not held. These reads of its hold fail. The third read follows the stop."""
        read = cast(Callable[[object], object], vars(pane_moves)["_with_current_hold"])
        source, reads = self.worker("claude"), list[int]()

        def fail(move: object) -> object:
            reads.append(len(reads) + 1)
            if reads[-1] in unreadable:
                raise staff.StaffRefused("Fixture read.")
            return read(move)

        with self.connected(source):
            self.fixture.world.locations[self.pane(source)]["agent_status"] = "working"
            with patch.object(pane_moves, "_with_current_hold", side_effect=fail):
                result = self.fixture.move("claude2")
        outcome, = (item for item in result.outcomes if item.session_id == source.id)
        assert isinstance(outcome, accounts.SessionMoveRefused), outcome
        self.assertEqual((len(reads), len(self.fixture.world.stops)), (4, 1))
        self.assertIn("the pause and the exit of the worker are unreadable: Fixture read.", outcome.reason)
        return source, outcome

    def test_a_move_that_cannot_read_the_hold_after_the_stop_starts_the_old_session(self) -> None:
        source, outcome = self.check_unreadable_hold((3,))
        self.assertEqual((outcome.runs_on, outcome.stopped), ("claude1", False))
        self.assertEqual(len(self.fixture.world.requests), 1)
        self.assertIn(self.pane(source), self.fixture.world.foreground)
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("claude1")))
        self.assertEqual(moves.read_member_move_claims(source.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_a_move_that_cannot_read_the_hold_on_the_way_back_keeps_the_first_reason(self) -> None:
        _, outcome = self.check_unreadable_hold((3, 4))
        self.assertTrue(outcome.stopped)
        self.assertIn("source not started; ", outcome.reason)
        self.assertEqual(self.fixture.world.requests, [])

    def test_a_move_loses_no_finished_reply_of_a_held_worker(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                assert isinstance(source.parent, staff.ReportsTo)
                _ = write_config_fixture(case.fixture.root / "conf/send.conf")
                _ = write_config_fixture(case.fixture.root / "conf/machines.conf")
                case.write(source, "assistant", f"The work is complete.\nDONE dispatch-{source.name}")
                _ = staff.set_hold(source.id, hold)
                before, task = case.current(source), case.task(source)
                result = case.fixture.move(account)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(case.pane(source), case.fixture.world.foreground)
                case.check_kept_worker(before, task, result.stdout)
                with (redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors,
                      patch.object(pass_notices, "deliver") as deliver):
                    self.assertIs(worker.restore(source.parent.id), ExitCode.OK, errors.getvalue())
                self.assertEqual({call.args[1] for call in deliver.call_args_list}, {f"dispatch-{source.name}"})
                self.assertEqual((case.task(source)["status"], case.fixture.world.requests, case.prompts), ("completed", [], []))
                self.assertEqual(case.current(source), before)

    def test_a_move_loses_no_run_result_of_a_held_worker(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                _ = write_config_fixture(case.fixture.root / "conf/send.conf")
                instance = f"dispatch-{source.name}"
                with (patch.object(send, "STATE", case.fixture.root / "message"),
                      patch.object(review_hold, "request_kept_delivery") as delivery):
                    case.queue_result(source, instance)
                    _ = staff.set_hold(source.id, hold)
                    before, task = case.current(source), case.task(source)
                    result = case.fixture.move(account)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    case.check_kept_worker(before, task, result.stdout)
                    self.assertTrue(detached_runs.waiting_worker_result(before, case.fixture.run_dir, task))
                    delivery.assert_not_called()
                    case.check_resume_on_the_new_account(source, account)
                    delivery.assert_called_with(source.id)

    def test_a_role_restart_starts_no_held_worker(self) -> None:
        for family, hold in HELD_WORKERS:
            with self.held_worker(family, hold) as (case, source, account):
                case.stop_and_hold(source, hold)
                before, task = case.current(source), case.task(source)
                self.assertEqual(accounts.workers_to_restart(staff.authority_snapshot(), account, frozenset({source.id})), ())
                outcome = accounts.restart_workers({source.id: "restart"}, account, why="Fixture restart.")[source.id]
                case.check_kept_worker(before, task, accounts.move_result_line(outcome))
                case.check_resume_on_the_new_account(source, account)

    def test_an_account_move_and_a_restore_start_a_worker_that_is_not_held(self) -> None:
        for family, account in (("codex", "codex2"), ("claude", "claude2")):
            with self.subTest(family=family), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("codex" if family == "codex" else "claude")
                assert isinstance(source.parent, staff.ReportsTo)
                with case.connected(source):
                    case.fixture.world.end_agent(case.pane(source))
                    result = case.fixture.move(account)
                    self.assertEqual((result.returncode, len(case.fixture.world.requests)), (0, 1), result.stderr)
                    self.assertEqual(case.current(source).home, staff.SessionHome(case.fixture.account_home(account)))
                    case.fixture.world.end_agent(case.pane(source))
                    with (redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors,
                          patch.object(worker, "_resume_launcher", return_value=ExitCode.OK) as message):
                        self.assertIs(worker.restore(source.parent.id), ExitCode.OK, errors.getvalue())
                    message.assert_called_once()
                    self.assertEqual(len(case.fixture.world.requests), 2)
                    self.assertEqual(case.current(source).home, staff.SessionHome(case.fixture.account_home(account)))

    def test_a_run_result_does_not_start_the_old_session_of_a_parked_worker_with_an_open_change(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        run, instance = self.fixture.run_dir, f"dispatch-{source.name}"
        launch = progress_history.ParkedWorkerLaunch(str(source.current_session), "claude", "opus", "high", "", "", "")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            self.assertTrue(progress_history.record_worker_park(run, source.id, instance, instance, launch=launch))
            with worker_panes.worker_lock(source.parent.id, staff.WorkerName.parse(source.name)) as hold:
                assert isinstance(hold, worker_panes.WorkerLockHold)
                reason = detached_results.resume_result_worker(self.current(source), hold, run,
                                                            detached_results.ResultSubmissionPass(instance, instance))
            self.assertEqual(reason, f"the worker has a program change that is not finished. Run `agents resume {source.id}`")
            # The park marker stays, so the next restore still finds the parked pass.
            self.assertTrue(progress_history.parked_worker_pass(self.task(source)))
            self.assertEqual(self.fixture.world.requests, [])
            self.check_resume_changes_the_program(source, "codex")
        self.assertFalse(progress_history.parked_worker_pass(self.task(source)))

    def test_a_run_result_does_not_start_a_parked_worker_whose_switch_has_no_saved_request(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        run, instance = self.fixture.run_dir, f"dispatch-{source.name}"
        launch = progress_history.ParkedWorkerLaunch(str(source.current_session), "claude", "opus", "high", "", "", "")
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
            self.assertTrue(progress_history.record_worker_park(run, source.id, instance, instance, launch=launch))
            with worker_panes.worker_lock(source.parent.id, staff.WorkerName.parse(source.name)) as hold:
                assert isinstance(hold, worker_panes.WorkerLockHold)
                reason = worker.restore_parked_worker(self.current(source), source.parent.id, hold)
            self.assertEqual(reason, f"the worker has a program change that is not finished. Run `agents resume {source.id}`")
            self.assertTrue(progress_history.parked_worker_pass(self.task(source)))
            self.assertEqual(self.fixture.world.requests, [])
            self.check_resume_changes_the_program(source, "codex")
        self.assertFalse(progress_history.parked_worker_pass(self.task(source)))

    def queue_result(self, source: staff.StaffRow, instance: str) -> None:
        """Queue the result of a finished detached run for this pass."""
        run, identity = self.fixture.run_dir, f"{source.name}-check"
        # The fixture writes the pass directly. Add the link that begin_dispatch creates.
        progress_history.link_dispatch_state(source.id, run)
        path = run / detached_runs.DETACHED_RUNS_DIR / f"{identity}.json"
        path.parent.mkdir(exist_ok=True)
        record: detached_runs.RunRecord = {
            "run_id": identity, "status": "finished", "worker": source.name, "staff_id": source.id,
            "session_dir": str(run), "director_dir": str(run), "done_message_file": "", "command": [],
            "log": str(path.with_suffix(".log")), "label": "fixture check", "started_at": time.time(),
            "pid": 0, "exit_code": 0, "pane_dispatch_id": instance}
        _ = path.write_text(json.dumps(record))
        send.queue_run_result(source.id, identity, "Result: PASS", result_pass=send.LinkedResultPass(instance))

    def test_a_resume_does_the_scheduled_change_of_a_parked_worker_before_its_result(self) -> None:
        _ = write_config_fixture(self.fixture.root / "conf/send.conf")
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        run, instance = self.fixture.run_dir, f"dispatch-{source.name}"
        launch = progress_history.ParkedWorkerLaunch(str(source.current_session), "claude", "opus", "high", "", "", "")
        with (self.connected(source), patch.object(send, "STATE", self.fixture.root / "message"),
              patch.object(review_hold, "request_kept_delivery") as delivery):
            self.schedule_switch(source, "codex")
            self.assertTrue(progress_history.record_worker_park(run, source.id, instance, instance, launch=launch))
            self.queue_result(source, instance)
            self.assertTrue(detached_runs.waiting_worker_result(self.current(source), run, self.task(source)))
            _ = staff.resume(source.id)
            with worker_panes.worker_lock(source.parent.id, staff.WorkerName.parse(source.name)) as hold:
                assert isinstance(hold, worker_panes.WorkerLockHold)
                reason = worker.restore_parked_worker(self.current(source), source.parent.id, hold)
            self.assertEqual(reason, f"the worker has a program change that is not finished. Run `agents resume {source.id}`")
            self.assertEqual(self.fixture.world.requests, [])
            delivery.assert_not_called()
            self.check_resume_changes_the_program(source, "codex")
            self.assertEqual([family for family, _, _ in self.fixture.world.requests], ["codex"])
            # The new session gets the result that stayed in the queue.
            delivery.assert_called_with(source.id)
            current = self.current(source)
            self.assertTrue(detached_runs.waiting_worker_result(current, run, self.task(current)))
        self.assertFalse(progress_history.parked_worker_pass(self.task(source)))

    def test_no_worker_mode_keeps_a_switch_to_codex_that_did_not_save_its_model(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "export_profile_work")
            self.assertIn(f"worker.{source.id}=claude:opus:high", self.registry.read_text())
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_keeps_the_worker_stopped(source, "not resumed: no-worker mode")

    def test_no_worker_mode_permits_a_switch_to_claude_that_did_not_save_its_model(self) -> None:
        with patch.object(quota_state, "no_worker_mode", return_value=True):
            self.check_resume("claude", "export_profile_work")

    def test_a_start_hold_applies_to_the_account_of_the_switch(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "export_profile_work")
            blocked = self.start_hold("account:codex1")
            with patch.object(hold_registry, "in_force", return_value=[blocked]):
                self.check_resume_keeps_the_worker_stopped(source, blocked.refusal())
            # The worker has the claude1 account until the change ends.
            self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("claude1")))
            with patch.object(hold_registry, "in_force", return_value=[self.start_hold("account:claude1")]):
                code, _, errors = self.resume(source.name)
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.current(source).home, staff.SessionHome(self.fixture.account_home("codex1")))

    def test_a_restore_with_a_report_records_the_finished_switch(self) -> None:
        source = self.worker("claude")
        report, output = worker.RestoreReport(), StringIO()
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            with redirect_stdout(output):
                code = worker.restore(self.fixture.owner_id, report=report)
        self.assertEqual((code, report.restored, report.failures), (ExitCode.OK, {source.id}, {}))
        self.assertNotIn("is up on", output.getvalue())
        self.assertFalse(moves.has_open_family_switch(source.id))

    def test_a_resume_reports_a_switch_that_gives_the_old_session_back(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            with self.codex_refuses():
                self.check_resume_gives_the_old_session_back(source)

    def check_resume_gives_the_old_session_back(self, source: staff.StaffRow) -> None:
        code, output, errors = self.resume(source.name)
        self.assertEqual(code, int(ExitCode.UNCERTAIN), errors)
        self.assertIn(f"{source.name}: ", errors)
        self.assertIn("Fixture agent did not start.", errors)
        self.assertNotIn("restored", output)
        self.assertFalse(moves.has_open_family_switch(source.id))
        self.assertEqual(self.current(source).current_session, source.current_session)
        self.assertEqual(self.task(source)["status"], "active")

    def stop_way_back(self, source: staff.StaffRow, family: staff.NativeFamily) -> None:
        """Stop a change after its journal reserves the way back to the old session."""
        self.stop_switch(source, family, "_reserve_profile_destination")
        starts = (restart.ProfileDestinationNotStarted("Fixture agent did not start."),
                  herdr_types.HerdrFailure("fixture", "Fixture stop."))
        with patch.object(restart, "start_profile_destination", side_effect=starts) as start:
            code, _, errors = self.resume(source.name)
        self.assertEqual((code, start.call_count), (int(ExitCode.UNCERTAIN), 2), errors)
        self.assertTrue(moves.has_open_family_switch(source.id))

    def test_no_worker_mode_permits_the_way_back_to_claude(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_way_back(source, "codex")
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_gives_the_old_session_back(source)

    def test_no_worker_mode_keeps_the_way_back_to_codex_open(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            self.stop_way_back(source, "claude")
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_keeps_the_worker_stopped(source, "not resumed: no-worker mode")

    def test_no_worker_mode_permits_the_end_of_a_finished_way_back_to_claude(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            with self.codex_refuses(), patch.object(moves, "finish_member_move", return_value=False):
                self.assertEqual(self.move(source, "codex", "way-back").report.get("status"), "pending")
            self.assertTrue(moves.has_open_family_switch(source.id))
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                self.check_resume_gives_the_old_session_back(source)

    @contextmanager
    def move_process(self) -> Generator[None]:
        """Hold the saved Move as its running process does."""
        saved, = moves.profile_submissions()
        with moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview):
            yield

    def restore_during_move(self) -> tuple[ExitCode, str]:
        """Restore the workers while the process of the saved Move still runs."""
        errors = StringIO()
        with self.move_process(), redirect_stdout(StringIO()), redirect_stderr(errors):
            return worker.restore(self.fixture.owner_id), errors.getvalue()

    def test_a_restore_keeps_a_finished_worker_whose_group_still_changes(self) -> None:
        source = self.worker("claude")
        pane = self.pane(source)
        with self.connected(source):
            # A group move keeps the claim of each finished worker in the same way.
            with patch.object(moves, "finish_member_move", return_value=False):
                self.assertEqual(self.move(source, "codex", "group").report.get("status"), "pending")
            self.assertTrue(moves.has_open_family_switch(source.id))
            moved = self.current(source)
            self.fixture.world.locations[pane]["agent_status"] = "working"
            code, errors = self.restore_during_move()
            # The restore starts the worker again if its new session stopped.
            self.fixture.world.end_agent(pane)
            with patch.object(worker_panes, "start_or_resume", side_effect=OSError("Fixture stop.")) as start:
                _, stopped = self.restore_during_move()
        self.assertIs(code, ExitCode.OK, errors)
        start.assert_called_once()
        self.assertIn("Fixture stop.", stopped)
        self.assertNotIn("in progress", stopped)
        self.assertEqual(self.current(source), moved)
        self.assertTrue(moves.has_open_family_switch(source.id))

    def test_a_restore_during_the_move_names_the_command_that_finishes_it(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            code, errors = self.restore_during_move()
        self.assertIs(code, ExitCode.UNCERTAIN)
        self.assertIn(f"the profile move request is in progress. Run `agents resume {source.id}` after it ends", errors)
        self.assertTrue(moves.has_open_family_switch(source.id))

    def test_a_move_finishes_a_switch_with_no_saved_request_on_the_new_program(self) -> None:
        for first, second, account, profile in (("claude", "codex", "codex2", "codex:gpt-test:high"),
                                                ("codex", "claude", "claude2", "claude:opus:high")):
            for at in ("fence_switch_owner", "after the fence", "stop", "_reserve_profile_destination",
                       "publish_switch_owner", "prompt", "finish_member_move"):
                with self.subTest(first=first, at=at), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("codex" if first == "codex" else "claude")
                    line = progress_history.dispatch_delivery(worker_panes.worker_pass(source, case.fixture.run_dir)).line
                    with case.connected(source):
                        case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", at)
                        if account == "codex2":
                            case.set_workers_role(account)
                        result = accounts.move(source.name, account)
                    self.assertIsInstance(result, accounts.MoveStarted, result)
                    current = case.check_worker_runs(source, account, profile)
                    self.assertNotEqual(current.current_session, source.current_session)
                    self.assertEqual(case.fixture.world.stops.count(str(source.current_session)), 1)
                    # A later account change tells the worker to continue, and it does not send the handoff again.
                    self.assertEqual(sum(prompt.count(line) for prompt in case.prompts), 1, case.prompts)

    def test_a_move_clears_a_switch_with_no_saved_request_that_did_not_change_the_worker(self) -> None:
        for first, second, at, target, account, profile in (
                ("claude", "codex", "record_switch_source", "codex2", "claude1", "claude:opus:high"),
                ("claude", "codex", "record_switch_source", "claude2", "claude2", "claude:opus:high"),
                ("claude", "codex", "fence_switch_owner", "claude2", "claude2", "codex:gpt-test:high"),
                ("codex", "claude", "record_switch_source", "codex2", "codex2", "codex:gpt-test:high"),
                ("codex", "claude", "fence_switch_owner", "codex2", "codex2", "claude:opus:high")):
            with self.subTest(first=first, at=at, target=target), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("codex" if first == "codex" else "claude")
                with case.connected(source):
                    case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", at)
                    if target == "codex2":
                        case.set_workers_role(target)
                    result = accounts.move(source.name, target)
                self.assertIsInstance(result, accounts.MoveStarted if account == target else accounts.MoveStartFailed, result)
                if account != target:
                    self.assertIn("writer runs claude: the switch did not change the worker", str(result))
                current = case.check_worker_runs(source, account, profile, family=first)
                self.assertEqual(current.current_session, source.current_session)

    def test_a_move_gives_the_old_session_back_when_a_switch_with_no_saved_request_fails(self) -> None:
        for first, second, target, account, profile in (
                ("claude", "codex", "codex2", "claude1", "claude:opus:high"),
                ("codex", "claude", "claude2", "codex1", "codex:gpt-test:high")):
            for at in ("fence_switch_owner", "_reserve_profile_destination"):
                with self.subTest(first=first, at=at), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("codex" if first == "codex" else "claude")
                    with case.connected(source):
                        case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", at)
                        if target == "codex2":
                            case.set_workers_role(target)
                        with patch.object(restart, "start_profile_destination", side_effect=case.refuse_first_start()):
                            result = accounts.move(source.name, target)
                    self.assertIsInstance(result, accounts.MoveStartFailed, result)
                    self.assertIn(f"writer runs {first}: Fixture agent did not start", str(result))
                    current = case.check_worker_runs(source, account, profile)
                    self.assertEqual(current.current_session, source.current_session)

    def test_a_move_gives_the_old_session_back_when_the_model_row_names_its_program_again(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
            _ = write_registry(self.registry, {"roles": {f"worker.{source.id}": "claude:opus:high"}}, update=True)
            self.set_workers_role("codex2")
            result = accounts.move(source.name, "codex2")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertEqual(len(self.fixture.world.requests), 1)
        current = self.check_worker_runs(source, "claude1", "claude:opus:high")
        self.assertEqual(current.current_session, source.current_session)

    def test_a_move_ends_a_return_with_a_changed_effort_that_stopped_before_its_end(self) -> None:
        for first, second, model, own, other in (("claude", "codex", "claude:opus", "claude2", "codex2"),
                                                 ("codex", "claude", "codex:gpt-test", "codex2", "claude2")):
            # The user can change the effort again while the return is open. The old session still runs with "low".
            for target, effort in ((own, "low"), (other, "low"), (other, "medium")):
                with self.subTest(first=first, target=target, effort=effort), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("codex" if first == "codex" else "claude")
                    with (case.connected(source),
                          patch.object(case.fixture.world, "command_footer", return_value=("gpt-test low", "claude2 | Opus 5.5 low"))):
                        case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", "_reserve_profile_destination")
                        _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": f"{model}:low"}}, update=True)
                        with patch.object(staff, "publish_switch_owner", side_effect=OSError("Fixture stop.")):
                            stopped = accounts.move(source.name, f"{first}1")
                        self.assertIn("The account move could not finish it: Fixture stop.", str(stopped))
                        self.assertEqual(len(case.fixture.world.requests), 1)
                        _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": f"{model}:{effort}"}}, update=True)
                        if target == "codex2":
                            case.set_workers_role(target)
                        result = accounts.move(source.name, target)
                    if target == other:
                        self.assertIsInstance(result, accounts.MoveStartFailed, result)
                        self.assertIn(f"writer runs {first}: the model row names {first} again", str(result))
                    else:
                        self.assertIsInstance(result, accounts.MoveStarted, result)
                    current = case.check_worker_runs(source, target if target == own else f"{first}1", f"{model}:{effort}")
                    self.assertEqual(current.current_session, source.current_session)

    def test_a_return_that_never_started_uses_the_corrected_model_row(self) -> None:
        for first, second, model, own, other, new_row in (
                ("claude", "codex", "claude:opus", "claude2", "codex2", "codex:gpt-test:high"),
                ("codex", "claude", "codex:gpt-test", "codex2", "claude2", "claude:opus:high")):
            # In the last case the corrected start stops near its end. Then the row names the new program.
            for target, stops in ((own, False), (other, False), (other, True)):
                with self.subTest(first=first, target=target, stops=stops), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("codex" if first == "codex" else "claude")
                    with case.connected(source):
                        case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", "_reserve_profile_destination")
                        _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": f"{model}:low"}}, update=True)
                        with case.effort_refuses("low"):
                            refused = accounts.move(source.name, f"{first}1")
                            self.assertIn("The account move could not finish it: Fixture agent did not start.", str(refused))
                            _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": f"{model}:high"}}, update=True)
                            if stops:
                                with patch.object(staff, "publish_switch_owner", side_effect=OSError("Fixture stop.")):
                                    stopped = accounts.move(source.name, f"{first}1")
                                self.assertIn("The account move could not finish it: Fixture stop.", str(stopped))
                                _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": new_row}}, update=True)
                            if target == "codex2":
                                case.set_workers_role(target)
                            result = accounts.move(source.name, target)
                    self.assertIsInstance(result, accounts.MoveStarted if target == own else accounts.MoveStartFailed, result)
                    if target == other:
                        self.assertIn(f"writer runs {first}: the model row names {first} again", str(result))
                        self.assertEqual(len(case.fixture.world.requests), 1)
                    current = case.check_worker_runs(source, target if target == own else f"{first}1", f"{model}:high")
                    self.assertEqual(current.current_session, source.current_session)

    def test_a_move_reports_a_switch_with_no_saved_request_that_failed_before_the_move(self) -> None:
        for at in ("publish_switch_owner", "finish_member_move"):
            for target, account in (("codex2", "claude1"), ("claude2", "claude2")):
                with self.subTest(at=at, target=target), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("claude")
                    with case.connected(source):
                        # The old session runs again and the model row is the old one. Only the end of the rollback is open.
                        with patch.object(restart, "start_profile_destination", side_effect=case.refuse_first_start()):
                            case.leave_unsaved_switch(source, "codex", at)
                        launches = len(case.fixture.world.requests)
                        if target == "codex2":
                            case.set_workers_role(target)
                        result = accounts.move(source.name, target)
                    if target == "codex2":
                        self.assertIsInstance(result, accounts.MoveStartFailed, result)
                        self.assertIn("writer runs claude: Fixture agent did not start", str(result))
                        self.assertEqual(len(case.fixture.world.requests), launches)
                    else:
                        self.assertIsInstance(result, accounts.MoveStarted, result)
                    current = case.check_worker_runs(source, account, "claude:opus:high")
                    self.assertEqual(current.current_session, source.current_session)

    def hold_worker(self, row: staff.StaffRow, hold: staff.Paused | staff.Exited | staff.Active) -> None:
        """Set the pause or the exit of a worker. An exit also ends its session."""
        world = self.fixture.world
        if isinstance(hold, staff.Exited):
            for pane in [pane for pane in world.foreground if world.locations[pane]["label"] == row.name]:
                world.end_agent(pane)
        _ = staff.set_hold(row.id, hold)

    def check_resume_ends_an_unsaved_switch(self, hold: staff.Paused | staff.Exited | staff.Active, steps: tuple[str, ...] = (
            "fence_switch_owner", "after the fence", "stop", "_reserve_profile_destination", "publish_switch_owner", "prompt",
            "end_live_switch", "finish_member_move")) -> None:
        """Resume a worker at each step of a switch with no saved request. The refusal names this command for a held worker."""
        for first, second in (("claude", "codex"), ("codex", "claude")):
            for at in steps:
                with self.subTest(first=first, at=at), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("codex" if first == "codex" else "claude")
                    with case.connected(source):
                        case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", at)
                        case.hold_worker(source, hold)
                        refusal = stop_resume.open_move_refusal(case.current(source), case.open_request(source))
                        if not isinstance(hold, staff.Active):
                            self.assertIn(f"To finish it, run `agents resume {source.id}`.", refusal)
                        case.check_resume_changes_the_program(
                            source, "codex" if second == "codex" else "claude", source.id)
                    self.assertEqual(case.fixture.world.stops.count(str(source.current_session)), 0 if at in (
                        "fence_switch_owner", "after the fence", "stop") and isinstance(hold, staff.Exited) else 1)

    def test_a_resume_ends_the_pause_and_a_switch_with_no_saved_request(self) -> None:
        self.check_resume_ends_an_unsaved_switch(staff.Paused("now", "user", "Fixture pause."))

    def test_a_resume_ends_the_exit_and_a_switch_with_no_saved_request(self) -> None:
        self.check_resume_ends_an_unsaved_switch(staff.Exited("now", "user", "Fixture exit."))

    def test_a_resume_ends_a_switch_with_no_saved_request_of_an_active_worker(self) -> None:
        self.check_resume_ends_an_unsaved_switch(NO_HOLD, ("fence_switch_owner", "_reserve_profile_destination", "prompt"))

    def test_a_resume_starts_the_old_session_when_the_model_row_names_its_program(self) -> None:
        for family, role in (("claude", "codex1"), ("codex", "codex2")):
            # The switch did not change the worker at the first step. The user changes the row again after the other step.
            for at in ("record_switch_source", "_reserve_profile_destination"):
                for hold in (staff.Paused("now", "user", "Fixture pause."), staff.Exited("now", "user", "Fixture exit."), NO_HOLD):
                    with self.subTest(family=family, at=at, hold=hold), ExitStack() as scope:
                        case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                        source = case.worker("codex" if family == "codex" else "claude")
                        profile = "codex:gpt-test:high" if family == "codex" else "claude:opus:high"
                        with case.connected(source):
                            case.leave_unsaved_switch(source, "claude" if family == "codex" else "codex", at)
                            if at != "record_switch_source":
                                _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": profile}}, update=True)
                                case.set_workers_role(role)
                            case.hold_worker(source, hold)
                            code, output, errors = case.resume(source.id)
                        self.assertEqual(code, 0, errors)
                        self.assertIn(f"{source.name}: restored under ", output)
                        current = case.current(source)
                        self.assertEqual((current.paused, current.exited), (staff.Active(), staff.Active()))
                        self.assertEqual(current.current_session, source.current_session)
                        assert isinstance(current.home, staff.SessionHome)
                        account = f"{family}1" if at != "record_switch_source" else current.home.path.name.removeprefix(".")
                        _ = case.check_worker_runs(source, account, profile)

    def leave_finished_switch(self, source: staff.StaffRow, *, saved: bool, refused: bool = False,
                              hold: staff.Paused | staff.Exited | staff.Active = NO_HOLD) -> None:
        """Leave only the claim of a switch open, and end the session. A `refused` switch gave the old session back."""
        family = "claude" if models_registry.member_family(source) == "codex" else "codex"
        with patch.object(restart, "start_profile_destination", side_effect=self.refuse_first_start()) if refused else nullcontext():
            (self.stop_switch if saved else self.leave_unsaved_switch)(source, family, "finish_member_move")
        self.fixture.world.end_agent(self.pane(source))
        self.hold_worker(source, hold)

    def check_finished_switches(self, check: Callable[[WorkerSwitchCommandTests, staff.StaffRow], None], *, refused: bool = False) -> None:
        """Check a worker of each program with each hold, after a finished switch with and without its saved request."""
        for first in ("claude", "codex"):
            for saved in (True, False):
                for hold in (staff.Paused("now", "user", "Fixture pause."), staff.Exited("now", "user", "Fixture exit."), NO_HOLD):
                    with self.subTest(first=first, saved=saved, hold=hold), ExitStack() as scope:
                        case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                        source = case.worker(first)
                        with case.connected(source):
                            case.leave_finished_switch(source, saved=saved, refused=refused, hold=hold)
                            check(case, source)

    def check_resume_starts_one_session(self, source: staff.StaffRow, session: str, account: str, profile: str) -> None:
        """Resume the worker, and prove that only this session runs and has the task."""
        launches = len(self.fixture.world.requests)
        code, output, errors = self.resume(source.id)
        self.assertEqual(code, 0, errors)
        self.assertIn(f"{source.name}: restored under ", output)
        current = self.check_worker_runs(source, account, profile)
        self.assertEqual((current.current_session, current.paused, current.exited), (session, staff.Active(), staff.Active()))
        self.assertEqual(len(self.fixture.world.requests) - launches, 1)

    def test_a_resume_starts_the_new_session_of_a_finished_switch(self) -> None:
        def check(case: WorkerSwitchCommandTests, source: staff.StaffRow) -> None:
            account, profile = (("codex1", "codex:gpt-test:high") if models_registry.member_family(source) == "claude"
                                else ("claude2", "claude:opus:high"))
            case.check_resume_starts_one_session(source, case.current(source).current_session, account, profile)
            self.assertTrue(all(submission.result for submission in moves.profile_submissions()))

        self.check_finished_switches(check)

    def test_a_resume_starts_the_old_session_of_a_finished_way_back(self) -> None:
        def check(case: WorkerSwitchCommandTests, source: staff.StaffRow) -> None:
            account, profile = (("claude2", "claude:opus:high") if models_registry.member_family(source) == "claude"
                                else ("codex1", "codex:gpt-test:high"))
            case.check_resume_starts_one_session(source, source.current_session, account, profile)

        self.check_finished_switches(check, refused=True)

    def test_a_resume_of_a_finished_switch_starts_nothing_when_the_model_row_names_the_old_program(self) -> None:
        def check(case: WorkerSwitchCommandTests, source: staff.StaffRow) -> None:
            family, account, old, new = (("codex", "codex1", "claude:opus:high", "codex:gpt-test:high")
                                         if models_registry.member_family(source) == "claude"
                                         else ("claude", "claude2", "codex:gpt-test:high", "claude:opus:high"))
            _ = write_registry(case.registry, {"roles": {f"worker.{source.id}": old}}, update=True)
            session, launches = case.current(source).current_session, len(case.fixture.world.requests)
            code, output, errors = case.resume(source.id)
            self.assertEqual(code, int(ExitCode.REFUSED), errors)
            self.assertIn(f"{source.name}: role change blocked by active work", errors)
            self.assertNotIn("up on", output)
            self.assertFalse(moves.has_open_family_switch(source.id))
            self.assertEqual((len(case.fixture.world.requests), case.task(case.current(source))["status"]), (launches, "active"))
            # The model row selects the program. After its correction, the same resume starts the worker.
            _ = case.move(source, "codex" if family == "codex" else "claude", "correct the row")
            case.check_resume_starts_one_session(source, session, account, new)

        self.check_finished_switches(check)

    def test_a_resume_starts_the_worker_that_cleared_its_conversation_before_the_switch_saved_its_end(self) -> None:
        for first, second, account, profile in (("claude", "codex", "codex1", "codex:gpt-test:high"),
                                                ("codex", "claude", "claude2", "claude:opus:high")):
            with self.subTest(first=first), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("codex" if first == "codex" else "claude")
                with case.connected(source):
                    case.leave_unsaved_switch(source, "codex" if second == "codex" else "claude", "prompt")
                    self.assertIn(stop_resume.ProfileSwitchStep.DESTINATION_PROVED.value, case.switch_journal(source).read_text())
                    published = case.current(source)
                    transcript, cleared = case.transcript(published), staff.native_id(str(uuid4()))
                    _ = transcript.with_name(transcript.name.replace(published.current_session, cleared)).write_text(
                        transcript.read_text().replace(published.current_session, cleared))
                    current = staff.update_current_session(published.current_session, cleared)
                    # The director sent the task again to the new conversation.
                    case.write(current, "user", progress_history.dispatch_delivery(
                        worker_panes.worker_pass(current, case.fixture.run_dir)).line)
                    case.fixture.world.end_agent(case.pane(source))
                    case.check_resume_starts_one_session(source, cleared, account, profile)

    def test_a_run_result_starts_a_parked_worker_with_a_finished_switch(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        run, instance = self.fixture.run_dir, f"dispatch-{source.name}"
        with self.connected(source):
            self.leave_finished_switch(source, saved=False)
            session, launches = self.current(source).current_session, len(self.fixture.world.requests)
            launch = progress_history.ParkedWorkerLaunch(str(session), "codex", "gpt-test", "high", "", "", "")
            self.assertTrue(progress_history.record_worker_park(run, source.id, instance, instance, launch=launch))
            with worker_panes.worker_lock(source.parent.id, staff.WorkerName.parse(source.name)) as hold:
                assert isinstance(hold, worker_panes.WorkerLockHold)
                self.assertIs(worker.restore_parked_worker(self.current(source), source.parent.id, hold), True)
        self.assertEqual(self.check_worker_runs(source, "codex1", "codex:gpt-test:high").current_session, session)
        self.assertEqual(len(self.fixture.world.requests) - launches, 1)

    def test_the_start_checks_and_a_normal_restore_keep_a_held_worker_with_a_finished_switch_stopped(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        with self.connected(source):
            self.leave_finished_switch(source, saved=False, hold=staff.Paused("now", "user", "Fixture pause."))
            launches, claims = len(self.fixture.world.requests), moves.read_member_move_claims(source.id)
            with redirect_stdout(StringIO()) as printed:
                self.assertIs(worker.restore(source.parent.id), ExitCode.OK)
            self.assertIn(f"The worker is paused and stays stopped. Run `agents resume {source.id}`", printed.getvalue())
            self.assertEqual(moves.read_member_move_claims(source.id), claims)
            with patch.object(quota_state, "no_worker_mode", return_value=True):
                code, output, errors = self.resume(source.id)
        self.assertEqual(code, int(ExitCode.REFUSED))
        self.assertEqual(output, f"{source.name}: not resumed: no-worker mode\n")
        self.assertNotIn("no-worker mode", errors)
        self.assertIsInstance(self.current(source).paused, staff.Paused)
        self.assertEqual(len(self.fixture.world.requests), launches)

    def test_a_normal_restore_keeps_the_open_task_of_an_active_worker(self) -> None:
        # At the first step the model row still names the old program and the old session runs. At the second step it is stopped.
        for at, profile, stops in (("record_switch_source", "claude:opus:high", 0), ("_reserve_profile_destination", "codex:gpt-test:high", 1)):
            with self.subTest(at=at), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude")
                assert isinstance(source.parent, staff.ReportsTo)
                instance = case.task(source)["instance_id"]
                with case.connected(source), redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                    case.leave_unsaved_switch(source, "codex", at)
                    self.assertEqual(len(case.fixture.world.stops), stops)
                    self.assertIs(worker.restore(source.parent.id), ExitCode.OK, errors.getvalue())
                self.assertEqual(len(case.fixture.world.stops), stops)
                current = case.check_worker_runs(source, "claude1" if stops == 0 else "codex1", profile)
                self.assertEqual(case.task(current)["instance_id"], instance)
                self.assertEqual(current.current_session == source.current_session, stops == 0)

        # At these steps the switch must stop the old session to finish. The restore ignores it, also when that session cannot be read.
        # It cannot read the transcript of a fenced worker, so it reports that worker.
        for at, unknown, code in (("fence_switch_owner", False, ExitCode.OK), ("after the fence", False, ExitCode.UNCERTAIN),
                                  ("stop", False, ExitCode.UNCERTAIN), ("stop", True, ExitCode.UNCERTAIN)):
            with self.subTest(at=at, unknown=unknown), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.worker("claude")
                assert isinstance(source.parent, staff.ReportsTo)
                with case.connected(source), redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                    case.leave_unsaved_switch(source, "codex", at)
                    before = case.current(source), moves.read_member_move_claims(source.id), case.task(source)
                    foreground = dict(case.fixture.world.foreground)
                    with (patch.object(herdr, "read_conversation", return_value=herdr.UnknownConversation("Fixture unknown."))
                          if unknown else nullcontext()):
                        self.assertIs(worker.restore(source.parent.id), code, errors.getvalue())
                    self.assertEqual((case.current(source), moves.read_member_move_claims(source.id), case.task(source)), before)
                    self.assertEqual((case.fixture.world.stops, case.fixture.world.requests), ([], []))
                    self.assertEqual(case.fixture.world.foreground, foreground)
                    result = accounts.move(source.name, "codex1")
                self.assertIsInstance(result, accounts.MoveStarted, result)
                current = case.check_worker_runs(source, "codex1", "codex:gpt-test:high")
                self.assertEqual(case.task(current)["instance_id"], before[2]["instance_id"])

    def test_only_the_worker_lock_permits_a_restore_to_end_a_switch_with_no_saved_request(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        name = staff.WorkerName.parse(source.name)
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
            before = self.current(source), moves.read_member_move_claims(source.id)
            # The process of a switch holds this lock while it runs a step.
            with worker_panes.worker_lock(source.parent.id, name) as hold, redirect_stderr(StringIO()) as errors:
                assert isinstance(hold, worker_panes.WorkerLockHold), hold
                self.assertIsNot(worker.restore(source.parent.id), ExitCode.OK)
            self.assertIn("dispatch lock is held", errors.getvalue())
            self.assertEqual(stop_resume.prepare_worker_change(before[0], hold, close_finished=True),
                             stop_results.ResumeFailed(str(source.current_session), "the worker lock is not held"))
            self.assertEqual((self.current(source), moves.read_member_move_claims(source.id)), before)
            self.assertEqual((self.fixture.world.requests, self.prompts), ([], []))
            with redirect_stdout(StringIO()), redirect_stderr(errors):
                self.assertIs(worker.restore(source.parent.id), ExitCode.OK, errors.getvalue())
        _ = self.check_worker_runs(source, "codex1", "codex:gpt-test:high")

    def test_a_resume_of_a_switch_that_cannot_be_read_gives_the_reason_and_keeps_the_hold(self) -> None:
        for reason in ("the work file of the switch is missing", "the journal of the switch is missing"):
            for hold in (staff.Paused("now", "user", "Fixture pause."), staff.Exited("now", "user", "Fixture exit.")):
                with self.subTest(reason=reason, hold=hold), ExitStack() as scope:
                    case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                    source = case.worker("claude")
                    with case.connected(source):
                        case.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
                        journal = case.switch_journal(source)
                        (journal if "journal" in reason else journal.with_suffix(".work.json")).unlink()
                        case.hold_worker(source, hold)
                        refusal = stop_resume.open_move_refusal(case.current(source), case.open_request(source))
                        self.assertTrue(refusal.endswith(f". The switch cannot be read: {reason}."), refusal)
                        self.assertNotIn("agents", refusal)
                        case.check_resume_keeps_the_worker_stopped(source, reason, ExitCode.UNCERTAIN)

    def test_the_refusal_of_a_switch_with_no_saved_request_names_the_move_that_ends_it(self) -> None:
        source = self.worker("claude")
        assert isinstance(source.parent, staff.ReportsTo)
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
            self.set_workers_role("codex2")
            with worker_panes.worker_lock(source.parent.id, staff.WorkerName.parse(source.name)):
                running = accounts.move(source.name, "codex2")
            self.assertIn("dispatch lock is held", str(running))
            self.assertEqual(self.fixture.world.requests, [])
            with patch.object(stop_resume, "_reserve_profile_destination", side_effect=OSError("Fixture stop.")):
                result = accounts.move(source.name, "codex2")
            assert isinstance(result, accounts.MoveStartFailed), result
            command = re.search(rf"is still open\. To finish it, run `agents (move {source.id} codex2)`\. "
                                + r"The account move could not finish it: Fixture stop\.", result.stderr)
            assert command is not None, result.stderr
            self.assertEqual(shutdown.main(command[1].split()), 0)
        _ = self.check_worker_runs(source, "codex2", "codex:gpt-test:high")

    def test_a_switch_with_a_damaged_journal_stays_open_and_names_no_command(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
            self.set_workers_role("codex2")
            claims = moves.read_member_move_claims(source.id)
            journal = self.switch_journal(source)
            work = journal.with_suffix(".work.json")
            # The work file is first, because a move reads it only after a good journal.
            for path, damage, reason in ((work, "", "the work file of the switch is missing"),
                                         (work, "{", "the work file of the switch is damaged"),
                                         (work, "{}", "the work file of the switch is damaged"),
                                         (journal, "", "the journal of the switch is missing"),
                                         (journal, "{", "Expecting property name enclosed in double quotes"),
                                         (journal, "{}", "profile switch source: expected a JSON object")):
                if damage:
                    _ = path.write_text(damage)
                else:
                    path.unlink()
                for profile, target in (("codex:gpt-test:high", "codex2"), ("claude:opus:high", "claude1")):
                    with self.subTest(file=path.suffixes, damage=damage, target=target):
                        _ = write_registry(self.registry, {"roles": {f"worker.{source.id}": profile}}, update=True)
                        result = accounts.move(source.name, target)
                        assert isinstance(result, accounts.MoveStartFailed), result
                        self.assertIn(f"is still open. The switch cannot be read: {reason}", result.stderr)
                        self.assertEqual(moves.read_member_move_claims(source.id), claims)
        self.assertEqual(self.fixture.world.requests, [])

    def test_a_source_that_did_not_stop_returns_without_the_work_file(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "stop")
            self.switch_journal(source).with_suffix(".work.json").unlink()
            _ = write_registry(self.registry, {"roles": {f"worker.{source.id}": "claude:opus:high"}}, update=True)
            result = accounts.move(source.name, "claude1")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        current = self.check_worker_runs(source, "claude1", "claude:opus:high")
        self.assertEqual(current.current_session, source.current_session)
        self.assertEqual((self.fixture.world.stops, self.fixture.world.requests), ([], []))

    def test_a_switch_whose_journal_is_lost_after_the_new_session_started_stays_open(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.leave_unsaved_switch(source, "codex", "prompt")
            self.switch_journal(source).unlink()
            self.set_workers_role("codex2")
            claims, launches = moves.read_member_move_claims(source.id), len(self.fixture.world.requests)
            result = accounts.move(source.name, "codex2")
        assert isinstance(result, accounts.MoveStartFailed), result
        self.assertIn("is still open. The switch cannot be read: the journal of the switch is missing", result.stderr)
        self.assertEqual((moves.read_member_move_claims(source.id), len(self.fixture.world.requests)), (claims, launches))

    def test_the_done_of_the_new_session_counts_once(self) -> None:
        source = self.worker("claude")
        with self.connected(source), patch.object(pass_notices, "deliver") as deliver:
            _ = self.move(source, "codex", "count-once")
            moved = self.current(source)
            reply = f"The work is complete.\nDONE dispatch-{source.name}"
            self.write(moved, "assistant", reply)
            event = turn_end.WorkerEvent(str(moved.current_session), turn_end.EventKind.TURN_END, reply)
            self.assertIs(turn_end.handle(event), turn_end.TurnOutcome.DONE)
            _ = turn_end.handle(event)
        self.assertEqual(self.task(moved)["status"], "completed")
        self.assertEqual({call.args[1] for call in deliver.call_args_list}, {f"dispatch-{source.name}"})

    def test_a_done_before_the_stop_is_recorded_and_the_task_does_not_start_again(self) -> None:
        source = self.worker("claude")
        self.write(source, "assistant", f"The work is complete.\nDONE dispatch-{source.name}")
        with self.connected(source), patch.object(pass_notices, "retry_result") as notice:
            result = self.move(source, "codex", "finished")
        self.assertEqual(result.report.get("status"), "confirmed", result.report)
        self.assertEqual(self.task(source)["status"], "completed")
        notice.assert_called_once()
        self.assertIn("The worker has no open task.", self.prompts[0])
        self.assertNotIn("DONE dispatch-", self.prompts[0])

    def test_a_done_before_the_stop_is_recorded_when_the_old_session_returns(self) -> None:
        source = self.worker("claude")
        self.write(source, "assistant", f"The work is complete.\nDONE dispatch-{source.name}")
        with self.connected(source), patch.object(pass_notices, "retry_result") as notice:
            # The source stopped, and the switch ended before it read the DONE.
            with patch.object(worker_switch, "settle_finished_task", side_effect=OSError("Fixture stop.")):
                self.leave_unsaved_switch(source, "codex", "_reserve_profile_destination")
            _ = write_registry(self.registry, {"roles": {f"worker.{source.id}": "claude:opus:high"}}, update=True)
            result = accounts.move(source.name, "claude1")
        self.assertIsInstance(result, accounts.MoveStarted, result)
        self.assertEqual(self.current(source).current_session, source.current_session)
        self.assertEqual(self.task(source)["status"], "completed")
        notice.assert_called_once()
        self.assertFalse(any("Continue the saved dispatch" in prompt for prompt in self.prompts), self.prompts)

    def test_a_live_worker_with_no_open_task_gets_only_the_setting(self) -> None:
        source = self.worker("claude", open_task=False)
        with self.connected(source):
            result = self.move(source, "codex", "setting-only")
        self.assertEqual(result.exit_code, 0, result.report)
        self.assertEqual((self.fixture.world.stops, self.fixture.world.requests, self.prompts), ([], [], []))
        self.assertEqual(self.current(source).current_session, source.current_session)
        self.assertIn(f"worker.{source.id}=codex:gpt-test:high", self.registry.read_text())

    def change_start(self, row: staff.StaffRow, name: str, target: moves.ProfileMoveTarget) -> object:
        """Read when the Accounts page says that this change starts."""
        ready = accounts.PickReason(target.account or "claude1", accounts.NoWindow(), accounts.NoWindow(), "ready")
        capacity = accounts.ProfileAccountCapacity(ready.label, (ready,))
        chosen = {key: value for key, value in (("profile", target.model), ("account", target.account)) if value}
        with patch.object(accounts, "profile_account_capacity", return_value=capacity):
            reply = console.accounts_move(console.accounts_move_request({
                "action": "preview", "scope": {"group": "workers", "member": row.id}, "target": chosen, "request_id": name}))
        [member] = cast(list[dict[str, object]], reply["members"])
        self.assertTrue(member["eligible"], member)
        return member["change_start"]

    def test_the_accounts_preview_tells_only_a_change_that_waits_for_the_next_task(self) -> None:
        row = self.worker("claude", open_task=False)
        world = self.fixture.world
        program = moves.ProfileMoveTarget("codex:gpt-test:high", "", "codex1")
        effort = moves.ProfileMoveTarget("claude:opus:medium", "", "")
        account = moves.ProfileMoveTarget("", "", "claude2")

        def waits(name: str, target: moves.ProfileMoveTarget) -> bool:
            start = self.change_start(row, name, target)
            self.assertIn(start, (pane_moves.ChangeStart.NOW, pane_moves.ChangeStart.NEXT_TASK))
            return start == pane_moves.ChangeStart.NEXT_TASK

        with self.connected(row):
            self.assertTrue(waits("program", program))
            self.assertTrue(waits("account", account))
            self.assertFalse(waits("effort", effort), "The open pane takes the effort at once.")
            [pane] = [name for name, place in world.locations.items() if place["label"] == row.name]
            world.end_agent(pane)
            _ = world.locations.pop(pane)
            self.assertTrue(waits("closed-effort", effort))
            _ = self.fixture.dispatch(row, status="active")
            self.assertFalse(waits("open-task", program))

    def test_the_accounts_preview_gives_no_start_for_a_held_worker(self) -> None:
        row = self.worker("claude")
        account = moves.ProfileMoveTarget("", "", "claude2")
        for status in ("active", "completed"):
            if status == "completed":
                self.fixture.dispatch(row, status=status)
            for hold in HOLDS:
                with self.subTest(status=status, hold=hold), self.connected(row):
                    _ = staff.set_hold(row.id, hold)
                    start = self.change_start(row, f"held-{status}-{type(hold).__name__.lower()}", account)
                    self.assertEqual(start, pane_moves.ChangeStart.NOT_KNOWN)

    def test_the_accounts_preview_gives_no_start_for_a_worker_that_it_cannot_read(self) -> None:
        row = self.worker("claude", open_task=False)
        with self.connected(row), patch.object(worker_switch, "saves_setting_only", side_effect=OSError("Fixture run.")):
            start = self.change_start(row, "unread", moves.ProfileMoveTarget("codex:gpt-test:high", "", "codex1"))
        self.assertEqual(start, pane_moves.ChangeStart.NOT_KNOWN)

    def test_a_worker_without_a_conversation_takes_the_saved_account_at_its_next_task(self) -> None:
        row = self.worker("claude", open_task=False)
        with (self.connected(row), patch.object(pane_moves, "_source_account",
                                                side_effect=restart.NoConversationToResume("Fixture transcript."))):
            self.close_pane(row)
            start = self.change_start(row, "no-conversation", moves.ProfileMoveTarget("", "", "claude2"))
            self.assertEqual(start, pane_moves.ChangeStart.NEXT_TASK)
            self.save_idle_account(row, "claude2")
            self.assert_account_saved(row, "claude2")

    def test_the_accounts_preview_promises_no_next_task_during_an_open_move(self) -> None:
        row = self.worker("claude", open_task=False)
        program = moves.ProfileMoveTarget("codex:gpt-test:high", "", "codex1")
        account = moves.ProfileMoveTarget("", "", "claude2")
        request = moves.MemberMoveRequest("older-operation", "fixture-revision", "codex1", moves.ProfileFamilyMove.SWITCH)
        with self.connected(row):
            self.assertEqual(self.change_start(row, "no-claim", program), pane_moves.ChangeStart.NEXT_TASK)
            _ = moves.queue_member_move(row.id, request)
            claim = moves.admit_member_move(row.id, request, "fixture-revision", previous=moves.NoAdmittedMemberMove.NONE,
                                            source_account="claude1")
            self.assertIsInstance(claim, moves.MemberMoveClaim)
            self.assertEqual(self.change_start(row, "open-claim", program), pane_moves.ChangeStart.NOT_KNOWN)
            self.assertEqual(self.change_start(row, "open-claim-account", account), pane_moves.ChangeStart.NOT_KNOWN)

    @contextmanager
    def new_split(self) -> Generator[list[herdr.SplitPane]]:
        """Open the next worker pane as w1:p9. Give the places that the code selected."""
        world = self.fixture.world
        splits: list[herdr.SplitPane] = []

        def open_split(_client: herdr.Herdr, destination: herdr.SplitPane, directory: Path,
                       _environment: dict[str, str]) -> str:
            splits.append(destination)
            world.locations["w1:p9"] = {**world.locations[destination.of_pane], "pane_id": "w1:p9", "label": destination.label,
                                        "terminal_id": "terminal-w1:p9", "cwd": str(directory), "agent_status": "idle"}
            return "w1:p9"

        with patch.object(herdr, "open_split", side_effect=open_split):
            yield splits

    def post_account(self, row: staff.StaffRow, account: str, request: str,
                     action: dict[str, object]) -> tuple[dict[str, object], object]:
        """Post only an account for a worker, as the page does. Give the reply for the worker and the preview id."""
        ready = accounts.PickReason(account, accounts.NoWindow(), accounts.NoWindow(), "ready")
        move = {"scope": {"group": "workers", "member": row.id}, "target": {"account": account}, "request_id": request}
        with patch.object(accounts, "profile_account_capacity", return_value=accounts.ProfileAccountCapacity(account, (ready,))):
            reply = console.accounts_move(console.accounts_move_request({**move, **action}))
        [member] = cast(list[dict[str, object]], reply["members"])
        return member, reply.get("preview_id")

    def preview_account(self, row: staff.StaffRow, account: str, request: str) -> dict[str, object]:
        """Preview an account for a worker without a task. Give the submit action for that preview."""
        shown, preview_id = self.post_account(row, account, request, {"action": "preview"})
        self.assertEqual((shown["eligible"], shown["change_start"]), (True, pane_moves.ChangeStart.NEXT_TASK), shown)
        return {"action": "submit", "preview_id": preview_id}

    def submit_account(self, row: staff.StaffRow, account: str, request: str) -> dict[str, object]:
        saved, _ = self.post_account(row, account, request, self.preview_account(row, account, request))
        return saved

    def save_account(self, row: staff.StaffRow, account: str, request: str) -> None:
        saved = self.submit_account(row, account, request)
        self.assertEqual((saved["state"], saved["reason"]), ("saved", ""), saved)

    def save_idle_account(self, row: staff.StaffRow, account: str) -> None:
        """Save the account through the move itself, also for a paused worker."""
        worker = self.current(row)
        record = staff.StaffSnapshot((self.fixture.owner, worker))
        moved = pane_moves.move_worker(worker, record, account, "account move by hand", self.fixture.run_dir,
                                       operation="a" * 32, idle_account=accounts.IdleWorkerAccount.SAVE)
        self.assertEqual(moved, accounts.SessionIdlePaneClosed(row.id))

    def end_session(self, row: staff.StaffRow) -> str:
        """End the session of a worker and keep its pane. Give the pane."""
        [pane] = [name for name, place in self.fixture.world.locations.items() if place["label"] == row.name]
        self.fixture.world.end_agent(pane)
        return pane

    def close_pane(self, row: staff.StaffRow) -> None:
        _ = self.fixture.world.locations.pop(self.end_session(row))

    @contextmanager
    def after_account_pin(self, action: Callable[[], object]) -> Generator[None]:
        """Run the action once after the pin write and before the next worker lock."""
        pin = moves.pin_member
        actions = [action]

        def pin_and_act(member: staff.StaffId, group: role_map.Role, target: str, *, test_member: bool,
                        expected_revision: str) -> bool:
            pinned = pin(member, group, target, test_member=test_member, expected_revision=expected_revision)
            if actions:
                _ = actions.pop()()
            return pinned

        with patch.object(moves, "pin_member", side_effect=pin_and_act):
            yield
        self.assertEqual(actions, [], "The save did not reach its pin.")

    def assert_account_saved(self, row: staff.StaffRow, account: str) -> None:
        """The account is pinned, no claim stays and no pane opened."""
        self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
        self.assertEqual(moves.member_pin(row.id, moves.member_group(row), test_member=False),
                         note_file.NumberedAccountLabel("claude", int(account.removeprefix("claude"))))
        self.assertEqual((self.fixture.world.stops, self.fixture.world.requests, self.prompts), ([], [], []))

    def test_an_account_save_that_an_assignment_interrupts_opens_no_pane(self) -> None:
        row = self.worker("claude", open_task=False)
        with self.connected(row), self.new_split() as splits, ExitStack() as assignment:
            self.close_pane(row)

            def hold_worker() -> None:
                hold = assignment.enter_context(worker_panes.worker_lock(self.fixture.owner.id, staff.WorkerName.parse(row.name)))
                self.assertIsInstance(hold, worker_panes.WorkerLockHold)

            with self.after_account_pin(hold_worker):
                interrupted = self.submit_account(row, "claude2", "interrupted")
            assignment.close()
            self.assertIn("dispatch lock is held", str(interrupted["reason"]))
            self.assert_account_saved(row, "claude2")
            self.save_account(row, "claude2", "retry")
            self.assert_account_saved(row, "claude2")
            moved = self.fixture.move("claude2")
            self.assertEqual(moved.returncode, 0, moved.stderr)
            # The group move clears the saved account. The worker follows the route to the same account.
            self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
            self.assertEqual(moves.member_pin(row.id, moves.member_group(row), test_member=False), moves.FollowMemberGroup())
            self.assertEqual(role_map.read_role_map().workers_claude, role_map.claude_workers_route("claude2"))
            self.assertEqual((self.fixture.world.stops, self.fixture.world.requests, self.prompts), ([], [], []))
        self.assertEqual(splits, [])

    def assign_task(self, row: staff.StaffRow) -> None:
        """Open the pane of the worker and give it a task."""
        with patch.object(herdr, "launch_prepared_agent", side_effect=self.fixture.world.launch):
            opened = worker_panes.start_or_resume(self.fixture.owner.id, staff.WorkerName.parse(row.name), "impl")
        self.assertIsInstance(opened, worker_panes.OpenWorker, opened)
        self.fixture.dispatch(self.current(row))

    def test_an_account_save_of_a_worker_that_pauses_or_exits_saves_the_account_and_starts_nothing(self) -> None:
        for hold in HOLDS:
            with self.subTest(hold=hold), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                row = case.worker("claude", open_task=False)
                with case.connected(row):
                    case.close_pane(row)
                    with case.after_account_pin(partial(staff.set_hold, row.id, hold)):
                        case.save_account(row, "claude2", "held")
                    case.assert_account_saved(row, "claude2")

    def test_an_account_save_of_a_worker_that_resumes_saves_the_account_and_starts_nothing(self) -> None:
        for hold, end in product(HOLDS, (WorkerSwitchCommandTests.close_pane, WorkerSwitchCommandTests.end_session)):
            with self.subTest(hold=hold, end=end.__name__), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                row = case.worker("claude", open_task=False)
                with case.connected(row):
                    _ = end(case, row)
                    _ = staff.set_hold(row.id, hold)
                    with case.after_account_pin(partial(staff.set_hold, row.id, NO_HOLD)):
                        case.save_idle_account(row, "claude2")
                    case.assert_account_saved(row, "claude2")

    def test_an_account_save_gives_the_reason_until_the_pane_shows_the_saved_model(self) -> None:
        row = self.worker("claude", open_task=False)
        world = self.fixture.world
        with self.connected(row), ExitStack() as different_model:
            self.close_pane(row)

            def assign() -> None:
                self.assign_task(row)
                _ = different_model.enter_context(patch.object(world, "command_footer", return_value=("Opus 4.8 high",)))

            submit = self.preview_account(row, "claude2", "different-model")
            with self.after_account_pin(assign):
                pending, _ = self.post_account(row, "claude2", "different-model", submit)
            self.assertEqual(pending["state"], "pending", pending)
            self.assertIn("the live profile does not match", str(pending["reason"]))
            self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)
            different_model.close()
            proved, _ = self.post_account(row, "claude2", "different-model", submit)
        self.assertEqual((proved["state"], proved["reason"]), ("proved", ""), proved)
        self.assertEqual((world.stops, len(world.requests)), ([], 1))

    def test_an_account_save_leaves_a_worker_that_got_a_task_during_the_save(self) -> None:
        row = self.worker("claude", open_task=False)
        world = self.fixture.world
        with self.connected(row):
            self.close_pane(row)
            with self.after_account_pin(lambda: self.assign_task(row)):
                saved = self.submit_account(row, "claude2", "assigned")
        self.assertEqual((saved["state"], saved["reason"]), ("proved", ""), saved)
        self.assertEqual((world.stops, len(world.requests)), ([], 1))
        self.assertEqual(world.requests[0][2]["CLAUDE_CONFIG_DIR"], str(self.fixture.account_home("claude2")))
        self.assertEqual(self.prompts, [], "The worker already has its task.")
        self.assertEqual(self.task(row)["status"], "active")
        self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_an_account_alone_waits_for_the_next_task_of_a_worker_without_a_pane(self) -> None:
        row = self.worker("claude", open_task=False)
        world = self.fixture.world
        with self.connected(row):
            self.close_pane(row)
            for request, account in (("first", "claude2"), ("back", "claude1"), ("again", "claude2")):
                self.save_account(row, account, request)
        self.assertEqual((world.stops, world.requests, self.prompts), ([], [], []))
        with self.new_split():
            _ = worker_panes.start_or_resume(self.fixture.owner.id, staff.WorkerName.parse(row.name), "impl")
        self.assertEqual(world.requests[-1][2]["CLAUDE_CONFIG_DIR"], str(self.fixture.account_home("claude2")))
        self.assertEqual(self.current(row).current_session, row.current_session)

    def test_a_worker_with_a_closed_pane_opens_beside_its_director(self) -> None:
        source = self.worker("claude")
        world = self.fixture.world
        with self.connected(source), self.new_split() as splits:
            stop = cast(Callable[..., stop_resume.Stopped], stop_resume.stop)

            def stop_and_close(identity: str, family: str, **options: object) -> stop_resume.Stopped:
                stopped = stop(identity, family, **options)
                _ = world.locations.pop("w1:p1")
                return stopped

            with patch.object(stop_resume, "stop", side_effect=stop_and_close):
                result = self.move(source, "codex", "closed-pane")
        self.assertEqual(result.report.get("status"), "confirmed", result.report)
        self.assertEqual([split.of_pane for split in splits], ["w1:p0"])
        self.assertEqual(world.foreground["w1:p9"][1], "codex")

    def test_the_new_session_gets_the_list_of_live_runs(self) -> None:
        source = self.worker("claude")
        with (self.connected(source), patch.object(detached_runs, "resume_context_for_staff",
                                                   return_value=("Detached run gate-1 remains live.",)) as runs):
            _ = self.move(source, "codex", "live-runs")
        runs.assert_called_once_with(self.fixture.run_dir / detached_runs.DETACHED_RUNS_DIR, source.id)
        self.assertIn("Detached run gate-1 remains live.\nContinue this task.", self.prompts[0])

    def role_workers(self) -> dict[str, staff.StaffRow]:
        """Give the director a running worker on each program, one without a task and one with its own setting."""
        rows: dict[str, staff.StaffRow] = {}
        state = self.fixture.run_dir / "progress_history_state.json"
        passes: dict[str, object] = {}
        cases: tuple[tuple[str, staff.NativeFamily, str], ...] = (("free", "claude", "completed"), ("writer", "claude", "active"),
            ("coder", "codex", "active"), ("own", "claude", "active"))
        for name, family, status in cases:
            row = self.fixture.worker(name, family=family)
            self.fixture.dispatch(row, status=status)
            passes.update(cast(dict[str, dict[str, object]], json.loads(state.read_text()))["pass"])
            rows[name] = staff.set_home(row.id, staff.SessionHome(
                self.fixture.account_home("claude1" if family == "claude" else "codex1")))
        saved = cast(dict[str, object], json.loads(state.read_text()))
        _ = state.write_text(json.dumps({**saved, "pass": passes}))
        _ = write_registry(self.registry, {"roles": {
            "worker.implement": "claude:opus:high, codex:gpt-test:high", f"worker.{rows['own'].id}": "claude:opus:high"}}, update=True)
        at = datetime.now(timezone.utc).isoformat()
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture pool.", at))
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.", at))
        return rows

    def save_role(self, model: str, account: str, request: str) -> tuple[list[str], set_model.ProfileMoveResult]:
        scope, target = moves.ProfileMoveScope("impl"), moves.ProfileMoveTarget(model, "high", account)
        preview = accounts.preview_move(scope, target, request, pilot=True)
        self.assertTrue(preview["eligible"], preview)
        return ([member["member"] for member in preview.get("members", [])],
                accounts.apply_move(preview["preview_id"], request, scope=scope, target=target, pilot=True))

    def check_role_save(self, model: str, account: str, moved: str, restarted: str) -> None:
        rows = self.role_workers()
        line = progress_history.dispatch_delivery(worker_panes.worker_pass(rows[moved], self.fixture.run_dir)).line
        with (self.connected(rows[moved]), patch.object(accounts, "restart_workers", return_value={}) as restarts):
            named, result = self.save_role(model, account, "role-save")
        statuses = {member["member"]: member["status"] for member in result.report.get("members", [])}
        self.assertEqual((sorted(named), statuses.get(moved)), (sorted((moved, restarted)), "confirmed"), result.report)
        self.assertEqual(list(cast(dict[staff.StaffId, str], restarts.call_args.args[0])), [rows[restarted].id])
        current = self.current(rows[moved])
        self.assertEqual(models_registry.member_family(current), "codex" if account == "codex1" else "claude")
        passed = worker_panes.worker_pass(current, self.fixture.run_dir)
        self.assertEqual((passed["status"], passed["submitted_worker_thread"]), ("active", current.current_session))
        self.assertEqual([prompt.count(line) for prompt in self.prompts], [1])
        self.assertNotIn(f"worker.{current.id}=", self.registry.read_text())
        for name in ("free", "own"):
            self.assertEqual(self.current(rows[name]).current_session, rows[name].current_session, name)

    def test_a_role_save_selects_the_account_for_the_next_assignment(self) -> None:
        cases: tuple[tuple[staff.NativeFamily, str, str, bool], ...] = (
            ("claude", "claude1", "claude2", False), ("claude", "claude2", "claude1", False),
            ("codex", "claude1", "claude2", False), ("claude", "claude1", "claude2", True))
        for family, pin, target, active in cases:
            with self.subTest(family=family, target=target, active=active), ExitStack() as scope:
                case = set_up_fixture(scope.callback, WorkerSwitchCommandTests())
                source = case.fixture.worker("writer", family=family)
                case.fixture.dispatch(source, status="active" if active else "completed")
                source = staff.set_home(source.id, staff.SessionHome(case.fixture.account_home(f"{family}1")))
                pane = case.pane(source)
                if not active:
                    case.fixture.world.end_agent(pane)
                    _ = case.fixture.world.locations.pop(pane)
                role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture pool.",
                                                               datetime.now(timezone.utc).isoformat()))
                self.assertTrue(moves.pin_member(source.id, "showrunners", pin, test_member=False))
                choice = accounts.PickReason(target, accounts.NoWindow(), accounts.NoWindow(), "ready")
                with (case.connected(source), patch.object(accounts, "profile_account_capacity",
                                                           return_value=accounts.ProfileAccountCapacity(target, (choice,)))):
                    if family == "codex" or active:
                        # Lose the reply after the route changes. Save must finish the original request.
                        select = role_map.write_role_map

                        def interrupt(change: role_map.WorkersClaudeRouteChange) -> None:
                            select(change)
                            raise InterruptedError("Fixture interruption.")

                        with patch.object(role_map, "write_role_map", side_effect=interrupt), self.assertRaises(InterruptedError):
                            _ = case.save_role("opus", target, "idle-role")
                    if active:
                        case.end_task(source)
                        case.fixture.world.end_agent(pane)
                        _ = case.fixture.world.locations.pop(pane)
                        _ = scope.enter_context(patch.object(set_model, "_profile_account_proof",
                            return_value=set_model.SessionResult(set_model.SessionState.NO_PANE)))
                    _, result = case.save_role("opus", target, "idle-role")
                    self.assertEqual(result.exit_code, 0, result.report)
                    if active:
                        self.assertEqual([(row["owner"], row["status"]) for row in result.report.get("members", [])],
                                         [(source.id, "scheduled")])
                    self.assertEqual(role_map.read_role_map().workers_claude, role_map.claude_workers_route(target))
                    case.check_assignment_account(source, "claude2", follows_route=target == "claude2")

    def test_a_role_save_to_codex_changes_each_running_claude_worker(self) -> None:
        self.check_role_save("gpt-test", "codex1", "writer", "coder")

    def test_a_role_save_to_claude_changes_each_running_codex_worker(self) -> None:
        self.check_role_save("opus", "claude1", "coder", "writer")

    def test_a_failed_change_at_a_role_save_keeps_the_task_and_the_old_setting(self) -> None:
        rows = self.role_workers()
        source = rows["writer"]
        with self.connected(source), self.codex_refuses(), patch.object(accounts, "restart_workers", return_value={}):
            _, result = self.save_role("gpt-test", "codex1", "failed-role-save")
        statuses = {member["member"]: member["status"] for member in result.report.get("members", [])}
        self.assertEqual(statuses["writer"], "rolled back", result.report)
        current = self.current(source)
        self.assertEqual(current.current_session, source.current_session)
        self.assertEqual(self.task(current)["status"], "active")
        self.assertIn(f"worker.{source.id}=claude:opus:high", self.registry.read_text())

    def test_a_task_that_ends_before_the_change_leaves_the_worker(self) -> None:
        rows = self.role_workers()

        def select(_prepared: object) -> None:
            self.end_task(rows["writer"])

        with (patch.object(accounts, "restart_workers", return_value={}), patch.object(stop_resume, "switch_profile") as switch,
              patch.object(set_model, "_select_account_of_role", side_effect=select)):
            named, result = self.save_role("gpt-test", "codex1", "ended-task")
        self.assertIn("writer", named)
        self.assertEqual({member["member"]: member["status"] for member in result.report.get("members", [])}["writer"], "scheduled")
        switch.assert_not_called()

    def end_task(self, row: staff.StaffRow) -> None:
        state = self.fixture.run_dir / "progress_history_state.json"
        saved = cast(dict[str, dict[str, dict[str, object]]], json.loads(state.read_text()))
        saved["pass"][row.name]["status"] = "completed"
        _ = state.write_text(json.dumps(saved))

    def test_a_role_save_changes_its_workers_at_the_same_time(self) -> None:
        rows = self.role_workers()
        _ = self.registry.write_text(self.registry.read_text().replace(f"worker.{rows['own'].id}=claude:opus:high", ""))
        both = Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def switch(row: staff.StaffRow, *_values: object, **_options: object) -> stop_resume.ProfileSwitchResult:
            _ = both.wait()
            if row.id == rows["own"].id:
                raise ValueError("The record is not readable.")
            return stop_resume.ProfileSwitchConfirmed(row)

        with (patch.object(accounts, "restart_workers", return_value={}),
              patch.object(stop_resume, "switch_profile", side_effect=switch)):
            _, result = self.save_role("gpt-test", "codex1", "parallel")
        found = {member["member"]: (member["status"], member["reason"]) for member in result.report.get("members", [])}
        self.assertEqual((found["writer"][0], found["own"]), ("confirmed", ("pending", "The record is not readable.")))

    def test_a_restore_after_a_pause_changes_the_program_and_keeps_the_task(self) -> None:
        source = self.worker("claude")
        line = progress_history.dispatch_delivery(worker_panes.worker_pass(source, self.fixture.run_dir)).line
        with self.connected(source):
            self.schedule_switch(source, "codex")
            _ = staff.resume(source.id)
            self.assertEqual(worker.restore(self.fixture.owner_id), ExitCode.OK)
        moved = self.current(source)
        self.assertNotEqual(moved.current_session, source.current_session)
        self.assertIsInstance(staff.backend(moved), staff.CodexBackend)
        passed = worker_panes.worker_pass(moved, self.fixture.run_dir)
        self.assertEqual((passed["status"], passed["submitted_worker_thread"]), ("active", moved.current_session))
        self.assertEqual([prompt.count(line) for prompt in self.prompts], [1])

    def test_a_source_pane_in_use_opens_a_split(self) -> None:
        source = self.worker("claude")
        world = self.fixture.world
        busy = "w1:p1"
        with (self.connected(source), patch.object(world, "pane_activity", return_value=herdr.PaneRunning(("vim",))),
              patch.object(time, "monotonic", side_effect=(0.0, float("inf")))):
            place = world.locations[busy]
            split = worker_switch.source_split(cast(herdr.Herdr, cast(object, world)), busy, str(place["terminal_id"]))
        self.assertIs(split, worker_switch.NoSourceSplit.IN_USE)

    def test_an_incomplete_transcript_of_the_new_session_sends_no_second_task(self) -> None:
        source = self.worker("claude")
        self.write(source, "user", "Another record.")
        record = staff.authority_snapshot()
        task = worker_switch.open_task(source, self.fixture.run_dir, record)
        published = replace(source, current_session=staff.native_id("019b3a40-4250-7000-8000-000000000777"))
        with (patch.object(worker, "dispatch_receipt", return_value=worker.DispatchEvidenceUnknown("incomplete record")),
              patch.object(staff, "backend", return_value=staff.ClaudeBackend()),
              patch.object(worker_admission, "transcript_source", return_value=self.transcript(source)),
              self.assertRaisesRegex(ValueError, "cannot prove that the new session has the task")):
            _ = worker_switch.task_prompt(published, task, source)

    def test_a_failed_start_puts_the_old_session_back_on_its_task(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            with self.codex_refuses():
                result = self.move(source, "codex", "failed-start")
        self.assertEqual(result.report.get("status"), "rolled back", result.report)
        self.assertEqual(self.current(source).current_session, source.current_session)
        self.assertEqual(self.fixture.world.foreground["w1:p1"][1], "claude")
        self.assertEqual(self.task(source)["status"], "active")
        self.assertEqual(len(self.prompts), 1)
        self.assertIn(f"Continue the saved dispatch dispatch-{source.name}.", self.prompts[0])
        self.assertNotIn("Read the unchanged prompt file", self.prompts[0])

    def test_a_repeated_command_does_not_type_the_task_again(self) -> None:
        source = self.worker("codex")
        with self.connected(source):
            def unconfirmed(_pane: str, opening: herdr.OpeningPrompt, _since: datetime, _timeout: int) -> herdr.PromptNotSubmitted:
                self.prompts.append(opening.text)
                self.write(self.current(source), "user", opening.text)
                return herdr.PromptNotSubmitted("Fixture session shows no user turn.")

            with patch.object(self.fixture.world, "submit_opening_prompt", side_effect=unconfirmed):
                first = self.move(source, "claude", "repeated")
            self.assertNotEqual(first.report.get("status"), "confirmed", first.report)
            second = self.move(source, "claude", "repeated")
        self.assertEqual(second.report.get("status"), "confirmed", second.report)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.task(source)["submitted_worker_thread"], self.current(source).current_session)

    def test_a_held_worker_lock_keeps_the_worker_unchanged(self) -> None:
        source = self.worker("claude")
        config = self.fixture.root / "conf/direct.conf"
        _ = config.write_text(config.read_text().replace("worker_publish_lock_seconds=15", "worker_publish_lock_seconds=0.01"))
        ready, release = Event(), Event()

        def dispatch() -> None:
            with worker_panes.worker_lock(self.fixture.owner.id, staff.WorkerName.parse(source.name)):
                ready.set()
                self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))

        with self.connected(source), ThreadPoolExecutor(1) as pool:
            held = pool.submit(copy_context().run, dispatch)
            self.assertTrue(ready.wait(TEST_HANG_GUARD_SECS))
            try:
                result = self.move(source, "codex", "held")
            finally:
                release.set()
                held.result()
            self.assertEqual(result.report.get("status"), "pending", result.report)
            self.assertEqual((self.fixture.world.stops, self.prompts), ([], []))
            result = self.move(source, "codex", "held")
        self.assertEqual(result.report.get("status"), "confirmed", result.report)


if __name__ == "__main__":
    _ = unittest.main()
