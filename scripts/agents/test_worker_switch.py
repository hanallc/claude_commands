"""Move a running worker between Claude and Codex with its open task."""
from __future__ import annotations

import json
import os
import re
import time
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from typing import cast, override
from unittest.mock import patch

from scripts.accounts import accounts, moves, role_map, test_accounts
from scripts.agents import detached_runs, member_launch, restart, set_model, shutdown, stop_results, stop_resume, worker_switch
from scripts.agents.test_set_model import OPUS_ID, SetModelTests
from scripts.direct import progress_history
from scripts.herdr import herdr, herdr_types, pane_launch, pane_reader, pass_notices, turn_end, worker_panes
from scripts.lib import models_registry
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.message import switch_queue
from scripts.production import staff, worker, worker_admission
from scripts.review_links import accounts_page, serve
from scripts.whoami import note_file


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
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.registry)})))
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

    def move(self, row: staff.StaffRow, family: staff.NativeFamily, request: str) -> set_model.ProfileMoveResult:
        scope = moves.ProfileMoveScope("worker", row.id)
        target = moves.ProfileMoveTarget("opus" if family == "claude" else "gpt-test", "high")
        if request not in self.previews:
            preview = accounts.preview_move(scope, target, request)
            self.assertTrue(preview["eligible"], preview)
            self.previews[request] = preview["preview_id"]
        return accounts.apply_move(self.previews[request], request, scope=scope, target=target)

    def check_round_trip(self, first: staff.NativeFamily, second: staff.NativeFamily) -> None:
        source = self.worker(first)
        instance = f"dispatch-{source.name}"
        line = progress_history.dispatch_delivery(worker_panes.worker_pass(source, self.fixture.run_dir)).line
        pane = next(pane for pane, place in self.fixture.world.locations.items() if place["label"] == source.name)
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

    def task(self, row: staff.StaffRow) -> dict[str, object]:
        return dict(worker_panes.worker_pass(row, self.fixture.run_dir))

    @contextmanager
    def empty_account(self, empty: str) -> Generator[None]:
        def block(label: str, _now: datetime) -> accounts.TargetCanWork | accounts.CreditsOffTarget:
            return accounts.CreditsOffTarget("Fixture quota is gone.") if label == empty else accounts.TargetCanWork()

        with patch.object(accounts, "_codex_target_credit_block", side_effect=block):
            yield

    def stop_switch(self, row: staff.StaffRow, family: staff.NativeFamily, at: str, request: str = "stopped") -> None:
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
                  else staff if name.endswith("_switch_owner") or name == "record_switch_source" else stop_resume)
        with patch.object(target, name, side_effect=fence_and_stop if at == "after the fence" else failure):
            result = self.move(row, family, request)
        self.assertEqual(result.report.get("status"), "pending", result.report)
        self.assertTrue(moves.has_open_family_switch(row.id))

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
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            self.assertEqual(self.fixture.move("codex2").returncode, 1)
            page = self.moves_window()
            self.assertIn("workers → codex2", page)
            self.assertIn("<strong>Not moved.</strong> The worker is paused.", page)
            _ = staff.set_hold(source.id, staff.Active())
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
        source = self.worker("claude", open_task=False)
        with self.connected(source):
            result = self.fixture.move("claude2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(moves.read_move_progress(), ())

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
        for case, started, moved in (
                ("before the refusal", refused.ended - timedelta(seconds=1), False),
                ("from an earlier boot", datetime.now(timezone.utc) + timedelta(days=1), False),
                ("after the refusal", refused.ended + timedelta(microseconds=1), True)):
            with self.subTest(case), patch.object(staff, "session_started_at", return_value=started):
                entry = pane_launch.launch("w1:p1", str(source.current_session), str(self.fixture.root),
                                           {"CODEX_HOME": str(home)}, ["codex"], kind="codex")
                entry["proc_start"] = "fixture-start"
                pane_launch.write(pane_launch.record_directory() / f"{self.fixture.world.session}.json", entry)
                state = moves.read_move_progress()[-1].members[0].state
                self.assertEqual(isinstance(state, moves.MemberMoved) and state.later, moved)
        # The pane record goes away when the pane of the worker closes.
        (pane_launch.record_directory() / f"{self.fixture.world.session}.json").unlink()
        with patch.object(moves, "_save_recovered_members") as save:
            state = moves.read_move_progress()[-1].members[0].state
        assert isinstance(state, moves.MemberMoved)
        self.assertTrue(state.later)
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

    def test_a_move_starts_no_program_for_an_exited_worker_with_a_stopped_switch(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            _ = staff.set_hold(source.id, staff.Exited("now", "user", "Fixture exit."))
            result = self.fixture.move("codex2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("is still open, and the worker exited. The account move could not finish it: the worker exited", result.stderr)
        self.assertNotIn("To finish it", result.stderr)
        self.assertEqual(self.fixture.world.requests, [])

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

    def test_an_account_move_refuses_a_running_or_paused_switch(self) -> None:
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
            paused = self.fixture.move("codex2")
        self.assertIn("<strong>Not moved.</strong> The worker is paused.", self.moves_window())
        for result, command, reason in ((running, "set-model worker", "the profile move request is in progress"),
                                        (paused, "", "the worker is paused")):
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"To finish it, run `agents {command}" if command else "is still open, and the worker is paused.", result.stderr)
            self.assertNotIn("agents resume", result.stderr)
            self.assertIn(f"The account move could not finish it: {reason}", result.stderr)
        self.assertEqual((moves.read_member_move_claims(source.id), len(self.fixture.world.requests)), (claims, launches))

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
                        self.assertIn(f"is still open. The account move could not finish it: {reason}", result.stderr)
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
        self.assertIn("is still open. The account move could not finish it: the journal of the switch is missing", result.stderr)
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

    def test_a_worker_with_a_closed_pane_opens_beside_its_director(self) -> None:
        source = self.worker("claude")
        world = self.fixture.world
        splits: list[herdr.SplitPane] = []

        def open_split(_client: herdr.Herdr, destination: herdr.SplitPane, directory: Path,
                       _environment: dict[str, str]) -> str:
            splits.append(destination)
            world.locations["w1:p9"] = {**world.locations[destination.of_pane], "pane_id": "w1:p9", "label": destination.label,
                                        "terminal_id": "terminal-w1:p9", "cwd": str(directory), "agent_status": "idle"}
            return "w1:p9"

        with self.connected(source), patch.object(herdr, "open_split", side_effect=open_split):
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
        with self.connected(source), patch.dict(os.environ, {"USER_ZONE": "UTC"}):
            _ = staff.pause(source.id, "fixture")
            result = self.move(source, "codex", "paused")
            self.assertEqual((result.exit_code, result.report.get("status")), (0, "scheduled"), result.report)
            self.assertEqual((self.prompts, self.fixture.world.stops), ([], []))
            pane = next(pane for pane, place in self.fixture.world.locations.items() if place["label"] == source.name)
            self.fixture.world.end_agent(pane)
            _ = staff.resume(source.id)
            self.assertEqual(worker.restore(self.fixture.owner_id), worker.ExitCode.OK)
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
