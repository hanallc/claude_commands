"""Move a running worker between Claude and Codex with its open task."""
from __future__ import annotations

import json
import os
import time
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from threading import Barrier, Event
from typing import cast, override
from unittest.mock import patch

from scripts.accounts import accounts, moves, role_map, test_accounts
from scripts.agents import detached_runs, member_launch, restart, set_model, shutdown, stop_results, stop_resume, worker_switch
from scripts.agents.test_set_model import OPUS_ID, SetModelTests
from scripts.direct import progress_history
from scripts.herdr import herdr, herdr_types, pane_reader, pass_notices, turn_end, worker_panes
from scripts.lib import models_registry
from scripts.lib.conf_fixture import TEST_CONFIG_DEFAULTS
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import review_hold, send, switch_queue
from scripts.production import hold_registry, staff, worker, worker_admission
from scripts.production.worker_codes import ExitCode
from scripts.whoami import note_file, quota_state

NO_HOLD = staff.Active()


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

        def launch(name: str, destination: herdr.ProfileSwitchPaneLaunch, prepared: herdr.PreparedAgentEnvironment,
                   kind: str, arguments: list[str], opening: herdr.NoOpeningPrompt, timeout_ms: int, *, agent: str,
                   agent_name: str | herdr.AgentNameSource, configured: member_launch.ConfiguredLaunch,
                   client: herdr.Herdr | None = None) -> herdr.AgentLaunched:
            self.assertIn(client, (world, None))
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
        """Leave the change to this program open at one step."""
        targets = {"prompt": self.fixture.world, "fence_switch_owner": staff, "export_profile_work": restart}
        target = targets.get(at, stop_resume)
        with patch.object(target, at, side_effect=herdr_types.HerdrFailure("fixture", "Fixture stop.")):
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

    def test_an_account_move_starts_a_stopped_switch_on_its_own_target(self) -> None:
        source = self.worker("claude")
        with self.connected(source), self.empty_account("codex1"):
            with self.empty_account(""):
                self.stop_switch(source, "codex", "_reserve_profile_destination")
            _ = self.check_group_move(source, "codex2", 1)
        self.assertEqual(len(self.prompts), 1)
        self.assertNotIsInstance(moves.member_pin(source.id, "workers", test_member=False), note_file.NumberedAccountLabel)

    def test_a_switch_with_a_new_account_names_the_move_that_finishes_it(self) -> None:
        source = self.worker("claude")
        with self.connected(source):
            self.stop_switch(source, "codex", "_reserve_profile_destination")
            with patch.object(stop_resume, "_reserve_profile_destination", side_effect=OSError("Fixture stop.")):
                result = self.fixture.move("codex2")
            command = f"To finish it, run `agents move {source.name} codex2`."
            self.assertIn(command, result.stderr)
            self.assertIn(command, str(self.move(source, "codex", "stopped").report))
            _ = self.check_group_move(source, "codex2", 1)
        self.assertEqual(len(self.prompts), 1)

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
            _ = staff.set_hold(source.id, staff.Paused("now", "user", "Fixture pause."))
            paused = self.fixture.move("codex2")
        for result, command, reason in ((running, "set-model worker", "the profile move request is in progress"),
                                        (paused, f"resume {source.name}`", "the worker is paused")):
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"To finish it, run `agents {command}", result.stderr)
            self.assertIn(f"The account move could not finish it: {reason}", result.stderr)
        self.assertEqual((moves.read_member_move_claims(source.id), len(self.fixture.world.requests)), (claims, launches))

    def resume(self, name: str) -> tuple[int, str, str]:
        """Run `agents resume NAME`."""
        _ = (self.fixture.root / "conf/machines.conf").write_text(TEST_CONFIG_DEFAULTS["machines.conf"])
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = shutdown.main(["resume", name])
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

    def check_resume_changes_the_program(self, source: staff.StaffRow, family: staff.NativeFamily) -> None:
        line = progress_history.dispatch_delivery(worker_panes.worker_pass(self.current(source), self.fixture.run_dir)).line
        code, output, errors = self.resume(source.name)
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

    def test_a_resume_finishes_a_stopped_switch_to_codex(self) -> None:
        self.check_resume("codex", "_reserve_profile_destination")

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
        self.assertEqual((held, paused, exited), (ExitCode.OK, ExitCode.REFUSED, ExitCode.REFUSED), errors.getvalue())
        self.assertIn(f"{source.name}: not resumed: no-worker mode", output.getvalue())
        for state in ("is paused", "exited"):
            self.assertIn(f"{source.name}: The worker {state}. Run `agents resume {source.name}`", errors.getvalue())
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
                    before, errors = self.current(source), StringIO()
                    with redirect_stdout(StringIO()), redirect_stderr(errors):
                        code = worker.restore(source.parent.id, only=frozenset({source.id}))
                    self.assertIs(code, ExitCode.REFUSED, errors.getvalue())
                    self.assertIn(f"{source.name}: The worker {state}. Run `agents resume {source.name}`", errors.getvalue())
                    self.assertEqual(self.current(source), before)
        self.assertEqual((self.fixture.world.requests, self.prompts), ([], []))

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
                reason = detached_runs.resume_result_worker(self.current(source), hold, run,
                                                            detached_runs.ResultSubmissionPass(instance, instance))
            self.assertEqual(reason, f"the worker has a program change that is not finished. Run `agents resume {source.name}`")
            # The park marker stays, so the next restore still finds the parked pass.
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
            with worker_panes.worker_lock(source.parent.id, staff.WorkerName.parse(source.name)) as hold:
                assert isinstance(hold, worker_panes.WorkerLockHold)
                reason = worker.restore_parked_worker(self.current(source), source.parent.id, hold)
            self.assertEqual(reason, f"the worker has a program change that is not finished. Run `agents resume {source.name}`")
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
        self.assertIn(f"the profile move request is in progress. Run `agents resume {source.name}` after it ends", errors)
        self.assertTrue(moves.has_open_family_switch(source.id))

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
