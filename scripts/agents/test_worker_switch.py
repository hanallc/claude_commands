"""Move a running worker between Claude and Codex with its open task."""
from __future__ import annotations

import json
import os
import time
import unittest
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Event
from typing import cast, override
from unittest.mock import patch

from scripts.accounts import accounts, moves, pane_moves, role_map, test_accounts
from scripts.agents import detached_runs, member_launch, set_model, stop_results, stop_resume, worker_switch
from scripts.agents.test_set_model import OPUS_ID, SetModelTests
from scripts.direct import progress_history
from scripts.herdr import herdr, pane_reader, pass_notices, turn_end, worker_panes
from scripts.lib import models_registry
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.message import switch_queue
from scripts.production import staff, worker, worker_admission
from scripts.review_links import console
from scripts.review_links.accounts_move_test_support import program_move, save_program_move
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
                   client: herdr.Herdr, agent_name: str | herdr.AgentNameSource,
                   configured: member_launch.ConfiguredLaunch) -> herdr.AgentLaunched:
            self.assertIs(client, world)
            prepared = replace(prepared, env={**prepared.env, "HERDR_PANE_ID": destination.pane, "HERDR_SESSION": client.session})
            started = world.launch(name, destination, prepared, kind, arguments, opening, timeout_ms, agent=agent,
                                   agent_name=agent_name, configured=configured)
            pid, _, _ = world.foreground[started.pane]
            process = world.processes[pid]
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

    def test_the_accounts_preview_gives_no_start_for_a_worker_that_it_cannot_read(self) -> None:
        row = self.worker("claude", open_task=False)
        with self.connected(row), patch.object(worker_switch, "saves_setting_only", side_effect=OSError("Fixture run.")):
            start = self.change_start(row, "unread", moves.ProfileMoveTarget("codex:gpt-test:high", "", "codex1"))
        self.assertEqual(start, pane_moves.ChangeStart.NOT_KNOWN)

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

    def close_pane(self, row: staff.StaffRow) -> None:
        world = self.fixture.world
        [pane] = [name for name, place in world.locations.items() if place["label"] == row.name]
        world.end_agent(pane)
        _ = world.locations.pop(pane)

    @contextmanager
    def after_admission(self, action: Callable[[], object]) -> Generator[None]:
        """Run the action one time, after the save has its claim and its pin and before it takes the worker lock again."""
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

            with self.after_admission(hold_worker):
                interrupted = self.submit_account(row, "claude2", "interrupted")
            assignment.close()
            self.assertIn("dispatch lock is held", str(interrupted["reason"]))
            self.assert_account_saved(row, "claude2")
            self.save_account(row, "claude2", "retry")
            self.assert_account_saved(row, "claude2")
            moved = self.fixture.move("claude2")
            self.assertEqual(moved.returncode, 0, moved.stderr)
            self.assert_account_saved(row, "claude2")
        self.assertEqual(splits, [])

    def assign_task(self, row: staff.StaffRow) -> None:
        """Open the pane of the worker and give it a task."""
        with patch.object(herdr, "launch_prepared_agent", side_effect=self.fixture.world.launch):
            opened = worker_panes.start_or_resume(self.fixture.owner.id, staff.WorkerName.parse(row.name), "impl")
        self.assertIsInstance(opened, worker_panes.OpenWorker, opened)
        self.fixture.dispatch(self.current(row))

    def test_an_account_save_gives_the_reason_until_the_pane_shows_the_saved_model(self) -> None:
        row = self.worker("claude", open_task=False)
        world = self.fixture.world
        with self.connected(row), ExitStack() as different_model:
            self.close_pane(row)

            def assign() -> None:
                self.assign_task(row)
                _ = different_model.enter_context(patch.object(world, "command_footer", return_value=("Opus 4.8 high",)))

            submit = self.preview_account(row, "claude2", "different-model")
            with self.after_admission(assign):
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
            with self.after_admission(lambda: self.assign_task(row)):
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
