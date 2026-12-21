"""Tests for the Codex worker stop: which workers stop, what ends, and who gets a report."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, nullcontext, redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock
from typing import cast, override
from unittest import mock

from scripts.accounts import accounts
from scripts.agents import detached_runs, remote, restart, shutdown_record
from scripts.direct import progress_history
from scripts.herdr import herdr, herdr_types, pane_launch, turn_end, worker_panes
from scripts.lib import atomic_file, unit_runs
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import broadcast, codex_hard_stop, session_staff, showrunners, staff, worker, worker_capacity
from scripts.production import test_worker as worker_fixture
from scripts.production.codex_hard_stop_test_support import isolated_hard_stop
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_session, fixture_worker
from scripts.whoami import quota_alert, quota_state

HEADING = "Codex workers have no capacity. This is the stop report for your Codex workers."
FAULT_HEADING = "Codex worker stop is incomplete. A Codex worker that still runs can spend credits."
DEAD_PANE = worker_panes.CloseEndedPane.STOPPED_AWAITING_DONE


def setUpModule() -> None:
    _ = unittest.enterModuleContext(isolated_hard_stop())


class WorkerCapacityTests(StaffTestCase):
    faults_to: str = ""
    private_model_config: bool = True

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        unset = staff.native_id(fixture_runtime_id("unset"))
        row = staff.StaffRow(unset, "worker", "unset", staff.StaffRoot(), current_session=unset)
        self.parent: staff.StaffRow = row
        self.codex: staff.StaffRow = row
        self.claude: staff.StaffRow = row
        self.run_dir: Path = Path()
        # The sweep reads `first` once. Each later observation of one worker comes from `later`, in order.
        self.first: list[worker_panes.WorkerPane] = []
        self.later: list[worker_panes.WorkerPane] = []
        self.sent: list[tuple[str, str, str]] = []
        self.lock: worker_panes.Kept | object = object()
        self.close: mock.MagicMock = mock.MagicMock()
        self.stop_row: mock.MagicMock = mock.MagicMock()
        self.active: mock.MagicMock = mock.MagicMock()
        self.cancel: mock.MagicMock = mock.MagicMock()
        self.live_runs: mock.MagicMock = mock.MagicMock()

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "shutdown.conf",
                                 "worker.stop_attempts=2\nworker.stop_parallel=4\n")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})))
        runner = fixture_member("showrunner", name="capacity-runner")
        holder = fixture_member("producer", name="fault-reader")
        self.faults_to = f"staff:{holder.id}"
        _ = staff.move_duty(staff.Duty.SHOWRUNNER_FAULTS, holder.id)
        self.parent = fixture_member(
            "unit", name="capacity-unit", parent=runner.id, worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        self.codex = fixture_worker("implementer", self.parent.id, backend=staff.CodexBackend(self.root / "codex"))
        self.claude = fixture_worker("review2", self.parent.id)
        self.run_dir = self.root / "run"
        self.sent = []
        self.lock = object()
        accepted_keys: set[str] = set()

        def record_send(session: str, sender: str, text: str, *options: str) -> str:
            del options
            self.sent.append((session, sender, text))
            return ""

        def record_account_send(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            key = argv[argv.index("--key") + 1]
            if key in accepted_keys:
                return subprocess.CompletedProcess(argv, 0, "SKIPPED: the earlier copy has durable acceptance\n", "")
            accepted_keys.add(key)
            values = tuple(argv[argv.index(flag) + 1] for flag in ("--to", "--from", "--text"))
            self.sent.append((values[0], values[1], values[2]))
            return subprocess.CompletedProcess(argv, 0, "SENT: fixture delivered\n", "")

        @contextmanager
        def lock(parent: staff.StaffId, name: staff.WorkerName, *, blocking: bool = False,
                 deadline: float = 0) -> Generator[object]:
            del blocking
            self.assertEqual((parent, name.value), (self.parent.id, "implementer"))
            self.assertGreater(deadline, 0)
            yield self.lock

        def observe_parents(parents: Sequence[staff.StaffRow], record: staff.StaffSnapshot) -> dict[staff.StaffId, list[worker_panes.WorkerPane]]:
            del parents, record
            return {self.parent.id: list(self.first)}

        def observe(parent: staff.StaffId, record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
            del parent, record
            return [self.later.pop(0)]

        _ = self.enterContext(mock.patch.object(session_staff, "pane_parents", return_value=[self.parent]))
        _ = self.enterContext(mock.patch.object(worker_panes, "observe_parents", side_effect=observe_parents))
        _ = self.enterContext(mock.patch.object(worker_panes, "observe", side_effect=observe))
        _ = self.enterContext(mock.patch.object(worker_panes, "parent_run_index", return_value={}))
        _ = self.enterContext(mock.patch.object(worker_panes, "worker_run", return_value=self.run_dir))
        _ = self.enterContext(mock.patch.object(worker_panes, "worker_lock", side_effect=lock))
        self.close = self.enterContext(mock.patch.object(worker_panes, "close", return_value=worker_panes.Closed()))
        self.stop_row = self.enterContext(mock.patch.object(restart, "stop_row", return_value=True))
        self.active = self.enterContext(mock.patch.object(
            progress_history, "active_dispatch", return_value=progress_history.NoActiveDispatch()))
        self.cancel = self.enterContext(mock.patch.object(progress_history, "cancel_worker_passes", return_value=1))
        self.live_runs = self.enterContext(mock.patch.object(detached_runs, "live_runs_for_staff", return_value=[]))
        _ = self.enterContext(mock.patch.object(broadcast, "send", side_effect=record_send))
        _ = self.enterContext(mock.patch.object(worker_capacity, "run_message_command", side_effect=record_account_send))
        _ = self.enterContext(mock.patch.object(herdr, "shared_session", return_value="fixture-session"))
        _ = self.enterContext(mock.patch.object(herdr, "Herdr"))
        _ = self.enterContext(mock.patch.object(quota_state, "no_worker_mode", return_value=True))
        _ = self.enterContext(mock.patch.object(showrunners, "load_settings", return_value=showrunners.ShowrunnerSettings(
            threshold_percent=1, stall_minutes=5, faults_to=staff.Duty.SHOWRUNNER_FAULTS, always=staff.Duty.QUOTA_NOTICES)))

    def stop(self, first: Sequence[worker_panes.WorkerPane], *later: worker_panes.WorkerPane, repeat: bool = False) -> int:
        self.first = list(first)
        self.later = list(later)
        return worker_capacity.stop(repeat=repeat)

    def open_worker(self, row: staff.StaffRow | None = None, status: herdr.AgentStatus = herdr.AgentStatus.WORKING) -> worker_panes.OpenWorker:
        return worker_panes.OpenWorker(row or self.codex, "p1", "t1", status)

    def second_parent(self) -> tuple[staff.StaffRow, staff.StaffRow]:
        director = self.parent.parent
        assert isinstance(director, staff.ReportsTo)
        parent = fixture_member("unit", name="other-capacity-unit", parent=director.id)
        row = fixture_worker("reader", parent.id, backend=staff.CodexBackend(self.root / "codex"))
        _ = self.enterContext(mock.patch.object(session_staff, "pane_parents", return_value=[self.parent, parent]))
        _ = self.enterContext(mock.patch.object(worker_panes, "observe_parents", return_value={
            self.parent.id: [self.open_worker()], parent.id: [self.open_worker(row)],
        }))
        return parent, row

    def test_all_worker_stops_overlap_across_parents(self) -> None:
        parent, row = self.second_parent()
        backend = staff.CodexBackend(self.root / "codex")
        local_peer = fixture_worker("implementer2", self.parent.id, backend=backend)
        other_peer = fixture_worker("reader2", parent.id, backend=backend)
        observed = {
            self.parent.id: [self.open_worker(), self.open_worker(local_peer)],
            parent.id: [self.open_worker(row), self.open_worker(other_peer)],
        }
        entered = Barrier(sum(map(len, observed.values())))
        starts: list[float] = []
        finishes: list[float] = []
        delay = 0.25

        def stop_worker(_parent: staff.StaffRow, selected: staff.StaffRow, _client: herdr.Herdr, *,
                        sweep: worker_capacity.StopSweep) -> worker_capacity.WorkerStopped:
            self.assertTrue(sweep.active())
            starts.append(time.monotonic())
            _ = entered.wait(timeout=2)
            _ = Event().wait(delay)
            finishes.append(time.monotonic())
            return worker_capacity.WorkerStopped(selected.name, "stopped", 1)

        start = time.monotonic()
        with (mock.patch.object(worker_panes, "observe_parents", return_value=observed),
              mock.patch.object(worker_capacity, "stop_worker", side_effect=stop_worker)):
            self.assertEqual(worker_capacity.stop(), 0)
        self.assertLess(max(starts), min(finishes))
        self.assertLess(time.monotonic() - start, 1.8 * delay)
        self.assertCountEqual([(recipient, text.splitlines()[1]) for recipient, _, text in self.sent], [
            (str(self.parent.id), f"Stopped: {self.codex.name}, {local_peer.name}."),
            (str(parent.id), f"Stopped: {row.name}, {other_peer.name}."),
        ])

    def test_no_more_stops_run_at_one_time_than_the_config_allows(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "shutdown.conf", "worker.stop_parallel=2\n")
        rows = [fixture_worker(f"implementer{index}", self.parent.id, backend=staff.CodexBackend(self.root / "codex"))
                for index in range(5)]
        guard = Lock()
        running = 0
        most = 0

        def stop_worker(_parent: staff.StaffRow, selected: staff.StaffRow, _client: herdr.Herdr, *,
                        sweep: worker_capacity.StopSweep) -> worker_capacity.WorkerStopped:
            nonlocal running, most
            del sweep
            with guard:
                running += 1
                most = max(most, running)
            _ = Event().wait(0.05)
            with guard:
                running -= 1
            return worker_capacity.WorkerStopped(selected.name, "stopped", 0)

        with (mock.patch.object(worker_panes, "observe_parents", return_value={
                  self.parent.id: [self.open_worker(row) for row in rows]}),
              mock.patch.object(worker_capacity, "stop_worker", side_effect=stop_worker)):
            self.assertEqual(worker_capacity.stop(), 0)
        self.assertEqual(most, 2)
        self.assertIn(f"Stopped: {', '.join(row.name for row in rows)}.", self.sent[0][2])

    def test_a_repeat_stop_sends_only_changed_reports_and_fails_only_on_new_faults(self) -> None:
        opened = self.open_worker()
        reason = "the stop did not prove that the worker stopped"
        report = (str(self.parent.id), worker_capacity.SENDER, "\n".join([
            HEADING, f"Not proved stopped: implementer: {reason}. Send it no work."]))
        fault = (self.faults_to, worker_capacity.SENDER, "\n".join([
            FAULT_HEADING, f"capacity-unit: implementer: not proved stopped: {reason}"]))
        self.assertEqual(self.stop([opened], opened, opened, opened), 1)
        self.assertEqual(self.sent, [report, fault])
        self.assertEqual(self.stop([opened], opened, opened, opened, repeat=True), 0)
        self.assertEqual(self.sent, [report, fault])
        stopped = worker_panes.StoppedWorker(self.codex, "p1", "t1")
        self.assertEqual(self.stop([opened], opened, stopped, repeat=True), 0)
        self.assertEqual(self.sent[2:], [(str(self.parent.id), worker_capacity.SENDER, "\n".join([
            HEADING, "Stopped: implementer.",
            "Passes ended as canceled: implementer. Continue that work yourself from the worktree."]))])
        self.sent.clear()
        self.assertEqual(self.stop([opened], opened, opened, opened), 1)
        self.assertEqual(self.sent, [report, fault])

    def test_mode_ends_after_one_stop_while_the_other_waits_for_its_lock(self) -> None:
        _ = self.second_parent()
        mode_ended = Event()

        @contextmanager
        def lock(parent: staff.StaffId, _name: staff.WorkerName, *, deadline: float) -> Generator[object]:
            self.assertGreater(deadline, 0)
            if parent != self.parent.id:
                self.assertTrue(mode_ended.wait(timeout=2))
            yield self.lock

        def observe(_parent: staff.StaffId, _record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
            if mode_ended.is_set():
                return [worker_panes.ClosedWorker(self.codex)]
            return [self.open_worker()]

        def stop_row(*_args: object, **_kwargs: object) -> bool:
            mode_ended.set()
            return True

        self.stop_row.side_effect = stop_row
        with (mock.patch.object(quota_state, "no_worker_mode", side_effect=lambda: not mode_ended.is_set()),
              mock.patch.object(worker_panes, "worker_lock", side_effect=lock),
              mock.patch.object(worker_panes, "observe", side_effect=observe),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(worker_capacity.stop(), 0)
        self.assertEqual([call.args[0] for call in self.stop_row.call_args_list], [self.codex])
        self.cancel.assert_called_once_with(self.run_dir, self.codex.id)
        self.assertEqual(self.sent, [])
        self.assertEqual(output.getvalue(), "No-worker mode ended during the stop.\n")

    def test_an_open_codex_worker_stops_and_its_pass_ends_and_its_director_gets_one_report(self) -> None:
        stopped = worker_panes.StoppedWorker(self.codex, "p1", "t1")
        for status in (herdr.AgentStatus.WORKING, herdr.AgentStatus.IDLE):
            with self.subTest(status=status):
                self.sent.clear()
                self.stop_row.reset_mock()
                self.close.reset_mock()
                opened = self.open_worker(status=status)
                self.assertEqual(self.stop([opened, self.open_worker(self.claude)], opened, stopped), 0)
                self.assertEqual([call.args[0] for call in self.stop_row.call_args_list], [self.codex])
                self.cancel.assert_called_with(self.run_dir, self.codex.id)
                self.close.assert_called_once_with(self.parent.id, staff.WorkerName("implementer"), lock=self.lock, park=DEAD_PANE)
                self.assertEqual(self.sent, [(str(self.parent.id), worker_capacity.SENDER, "\n".join([
                    HEADING, "Stopped: implementer.",
                    "Passes ended as canceled: implementer. Continue that work yourself from the worktree."]))])

    def test_no_worker_mode_stops_a_continuing_worker_and_cancels_its_pass(self) -> None:
        member = replace(self.codex, kind="test_worker", name="i1716-fixture-worker")
        opened = self.open_worker(member)
        stopped = worker_panes.StoppedWorker(member, "p1", "t1")
        with (mock.patch.object(worker_panes, "worker_lock", return_value=nullcontext(self.lock)),
              mock.patch.object(accounts, "move_profile_account") as move):
            self.assertEqual(self.stop([opened], opened, stopped), 0)
        move.assert_not_called()
        self.assertEqual([call.args[0] for call in self.stop_row.call_args_list], [member])
        self.cancel.assert_called_once_with(self.run_dir, member.id)

    def test_a_stop_that_passes_its_deadline_gets_a_second_attempt(self) -> None:
        opened = self.open_worker()
        self.stop_row.return_value = False
        self.assertEqual(self.stop([opened], opened, opened, worker_panes.ClosedWorker(self.codex)), 0)
        self.assertEqual(self.stop_row.call_count, 2)
        self.close.assert_not_called()
        self.assertIn("Stopped: implementer.", self.sent[0][2])

    def test_a_dead_worker_pane_that_waits_only_for_its_done_closes_unless_a_detached_run_is_live(self) -> None:
        stopped = worker_panes.StoppedWorker(self.codex, "p1", "t1")
        waiting = worker.CompletionRecovery.WAITING_ON_REPLY
        run = f"run-7: result {self.run_dir / detached_runs.DETACHED_RUNS_DIR / 'run-7.json'}; log /logs/run-7.log"
        canceled = "Passes ended as canceled: implementer. Continue that work yourself from the worktree."
        with mock.patch.object(turn_end, "recover_stopped_in_run", return_value=waiting):
            self.assertEqual(self.stop([stopped], stopped), 0)
            self.close.assert_called_once_with(self.parent.id, staff.WorkerName("implementer"), lock=self.lock, park=DEAD_PANE)
            self.assertEqual(self.sent, [(str(self.parent.id), worker_capacity.SENDER, "\n".join([HEADING, canceled]))])
            self.sent.clear()
            self.close.reset_mock()
            self.live_runs.return_value = [{"run_id": "run-7", "log": "/logs/run-7.log"}]
            self.assertEqual(self.stop([stopped], stopped), 1)
        self.close.assert_not_called()
        line = f"Pane stays open: implementer: {waiting.value}; it closes when its detached run ends"
        self.assertEqual(self.sent, [
            (str(self.parent.id), worker_capacity.SENDER, "\n".join([
                HEADING, canceled, f"Detached run of implementer continues: {run}.", line + "."])),
            (self.faults_to, worker_capacity.SENDER, "\n".join([FAULT_HEADING, f"capacity-unit: {line}"]))])

    def test_account_cleanup_cancels_only_that_accounts_pass_without_signals(self) -> None:
        home = self.root / "codex"
        other = fixture_worker("other", self.parent.id, backend=staff.CodexBackend(Path.home() / ".codex2"))
        stopped = worker_panes.StoppedWorker(self.codex, "p1", "t1")
        same_home = fixture_worker("same-home", self.parent.id, backend=staff.CodexBackend(home))
        recorded_pass = progress_history.ActiveDispatch("stopped-pass", ("fixture",))
        assert isinstance(self.parent.parent, staff.ReportsTo)
        new_director = fixture_member("unit", name="new-director", parent=self.parent.parent.id)
        cases = ("none", "home", "pass", "unknown backend", "unrelated unknown pane", "unknown pane without launch",
                 "owned pane unknown", "killed pane recovers", "session", "restarted killed session", "director changed",
                 "new pass in killed session", "unknown pane in another tab", "new process in killed session")
        for change in cases:
            with self.subTest(change=change):
                self.first = [stopped, self.open_worker(other), self.open_worker(same_home), self.open_worker(self.claude)]
                self.later = [stopped]
                self.sent.clear()
                self.close.reset_mock()
                self.cancel.reset_mock()
                killed_pane_recovers = change == "killed pane recovers"
                self.live_runs.return_value = ([{"run_id": "run-7", "log": "/logs/run-7.log"}]
                                               if killed_pane_recovers else [])
                fixture_session(self.codex.current_session, staff.CodexBackend(home))
                new_session = staff.native_id(fixture_runtime_id("cleanup-moved-session"))
                token = f"cleanup-{change}"
                stop_notice = (str(self.parent.id), worker_capacity.SENDER,
                               f"{HEADING}\nStopped: implementer.\nKilled Codex session: {self.codex.current_session}.")
                self.active.return_value = recorded_pass
                transcript = home / "sessions" / f"{self.codex.current_session}.jsonl"
                selected: worker_panes.WorkerPane = stopped
                inventory_case = change in ("unrelated unknown pane", "unknown pane without launch", "unknown pane in another tab")
                if inventory_case:
                    self.active.return_value = progress_history.NoActiveDispatch()
                    selected = worker_panes.ClosedWorker(self.codex)
                if change == "owned pane unknown" or killed_pane_recovers:
                    selected = worker_panes.ProcessUnknownWorker(self.codex, "p1", "t1", "the worker's process is unknown")

                @contextmanager
                def lock(*args: object, **kwargs: object) -> Generator[object]:
                    del args, kwargs
                    if change == "home":
                        fixture_session(self.codex.current_session, staff.CodexBackend(self.root / "new-home"))
                    if change in ("pass", "new pass in killed session"):
                        self.active.return_value = progress_history.ActiveDispatch("new-pass", ("fixture",))
                    if change in ("session", "restarted killed session"):
                        fixture_session(new_session, staff.CodexBackend(home))
                        _ = staff.update_current_session(self.codex.current_session, new_session)
                    yield self.lock

                client = herdr.Herdr("fixture-session")
                owner_pane: dict[str, object] = {"pane_id": "parent", "tab_id": "tab", "terminal_id": "parent-terminal"}
                tab = "other-tab" if change == "unknown pane in another tab" else "tab"
                unknown_pane: dict[str, object] = {"pane_id": "unknown", "tab_id": tab, "terminal_id": "another-terminal"}
                scan = herdr.RowPaneScan({self.parent.id: [owner_pane]},
                                         [herdr.UnknownPane("unknown", tab, "pane evidence is incomplete; absence is unproved")])
                launch = {"unknown": {"staff_id": same_home.id}} if change == "unrelated unknown pane" else {}
                if change == "new process in killed session":
                    selected = self.open_worker()
                selected_observation = mock.Mock(return_value=selected)
                with (mock.patch.dict(os.environ, {codex_hard_stop.CLEANUP_HOME_ENV: str(home),
                                                  codex_hard_stop.CLEANUP_REQUEST_ENV: token, "CODEX_HOME": str(home)}),
                      mock.patch.object(quota_alert, "STATE", self.root / "quota.json"),
                      mock.patch.object(quota_state, "no_worker_mode", return_value=False),
                      mock.patch.object(client, "panes", return_value=[owner_pane, unknown_pane]),
                      mock.patch.object(client, "scan_row_panes", return_value=scan),
                      mock.patch.object(pane_launch, "read_valid_entries", return_value=launch),
                      mock.patch.object(worker_capacity, "_observe_account_worker", selected_observation)
                      if not inventory_case else nullcontext(),
                      mock.patch.object(worker_panes, "worker_lock", side_effect=lock),
                      mock.patch.object(codex_hard_stop, "stop_live", side_effect=AssertionError("cleanup cannot kill"))):
                    target = codex_hard_stop.WorkerCleanupTarget(worker=self.codex.id, session=self.codex.current_session,
                        run=str(self.run_dir), director=self.parent.id, worker_name=self.codex.name)
                    if inventory_case or killed_pane_recovers or change in (
                            "restarted killed session", "new pass in killed session", "director changed",
                            "new process in killed session"):
                        target["killed"] = True
                    if not inventory_case:
                        target["open_pass"] = recorded_pass.instance_id
                    with quota_alert.state_file() as state:
                        state["weekly_zero_stop_cleanups"] = {token: quota_alert.WeeklyZeroStopCleanup(
                            home=str(home), workers=[target], awaiting_exit=[], leader_signalled=True)}
                    if change == "director changed":
                        _ = staff.move(self.codex.id, staff.ReportsTo(new_director.id))
                    if change == "unknown backend":
                        transcript.unlink()
                        self.assertNotIn(self.codex.id, staff.local_snapshot().backends)
                        self.assertEqual(worker_capacity.main(["stop"]), 1)
                        with quota_alert.state_file() as state:
                            self.assertIsNone(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                        self.cancel.assert_not_called()
                        self.close.assert_not_called()
                        self.assertIn("the worker's current backend is unknown", self.sent[0][2])
                        self.sent.clear()
                        fixture_session(self.codex.current_session, staff.CodexBackend(home))
                    if change == "owned pane unknown" or killed_pane_recovers:
                        self.assertEqual(worker_capacity.main(["stop"]), 1)
                        with quota_alert.state_file() as state:
                            self.assertIsNone(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                        self.cancel.assert_not_called()
                        self.close.assert_not_called()
                        if killed_pane_recovers:
                            self.assertEqual(self.sent[0], stop_notice)
                        notice_offset = int(killed_pane_recovers)
                        self.assertIn("pane p1", self.sent[notice_offset][2])
                        self.assertIn("the worker's process is unknown", self.sent[notice_offset + 1][2])
                        if not killed_pane_recovers:
                            self.sent.clear()
                        selected_observation.return_value = stopped
                    if change == "unknown pane in another tab":
                        # List 2953, Dec 16: an unread pane of another session is not tied to the worker.
                        self.assertEqual(worker_capacity.main(["stop"]), 0)
                        with quota_alert.state_file() as state:
                            self.assertTrue(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                        self.cancel.assert_not_called()
                        self.assertEqual(self.sent, [stop_notice])
                        continue
                    if inventory_case:
                        self.assertEqual(worker_capacity.main(["stop"]), 1)
                        self.assertEqual(worker_capacity.main(["stop"]), 1)
                        with quota_alert.state_file() as state:
                            self.assertIsNone(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                        self.cancel.assert_not_called()
                        self.close.assert_not_called()
                        # List 2953: an unread pane in the director's tab keeps the stop unproved, and no alert names it.
                        self.assertEqual(self.sent, [stop_notice, (self.faults_to, worker_capacity.SENDER, "\n".join([
                            FAULT_HEADING, "capacity-unit: implementer: not proved stopped: "
                            + "pane evidence is incomplete; absence is unproved"]))])
                        continue
                    if change == "new process in killed session":
                        self.assertEqual(worker_capacity.main(["stop"]), 1)
                        with quota_alert.state_file() as state:
                            self.assertIsNone(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                        self.cancel.assert_not_called()
                        self.close.assert_not_called()
                        self.assertEqual(self.sent[0], stop_notice)
                        self.assertIn("worker process remains live", self.sent[1][2])
                        continue
                    self.assertEqual(worker_capacity.main(["stop"]), 0)
                    with quota_alert.state_file() as state:
                        self.assertTrue(state.get("weekly_zero_stop_cleanups", {})[token].get("completed"))
                    self.assertEqual(worker_capacity.main(["stop"]), 0)
                self.stop_row.assert_not_called()
                if change in ("none", "unknown backend", "owned pane unknown"):
                    self.cancel.assert_called_once_with(self.run_dir, self.codex.id)
                    self.close.assert_called_once_with(self.parent.id, staff.WorkerName("implementer"), lock=self.lock, park=DEAD_PANE)
                    self.assertEqual(self.sent, [(str(self.parent.id), worker_capacity.SENDER, "\n".join([
                        HEADING, "Passes ended as canceled: implementer. Continue that work yourself from the worktree."]))])
                elif killed_pane_recovers:
                    self.cancel.assert_called_once_with(self.run_dir, self.codex.id)
                    self.assertEqual(len(self.sent), 4)
                    result = self.run_dir / detached_runs.DETACHED_RUNS_DIR / "run-7.json"
                    self.assertEqual(self.sent[-1], (str(self.parent.id), worker_capacity.SENDER, "\n".join([
                        HEADING, "Stopped: implementer.",
                        "Passes ended as canceled: implementer. Continue that work yourself from the worktree.",
                        f"Detached run of implementer continues: run-7: result {result}; log /logs/run-7.log.",
                        f"Killed Codex session: {self.codex.current_session}.", "Canceled pass ID stopped-pass."])))
                elif change in ("restarted killed session", "new pass in killed session", "director changed"):
                    self.cancel.assert_not_called()
                    self.close.assert_not_called()
                    self.assertEqual(self.sent, [stop_notice])
                else:
                    self.cancel.assert_not_called()
                    self.close.assert_not_called()
                    self.assertEqual(self.sent, [])
                if change in ("session", "restarted killed session"):
                    _ = staff.update_current_session(new_session, self.codex.current_session)
                if change == "director changed":
                    _ = staff.move(self.codex.id, staff.ReportsTo(self.parent.id))

    def test_a_stopped_codex_worker_leaves_the_restart_record_while_its_pane_stays(self) -> None:
        self.assertNotEqual(shutdown_record.record_path(), Path.home() / ".local/state/shutdown/restart.json")
        shutdown_record.save([str(self.parent.id), str(self.codex.id)])
        opened = self.open_worker()
        self.assertEqual(self.stop([opened], opened, worker_panes.ClosedWorker(self.codex)), 0)
        self.close.assert_not_called()
        self.assertEqual(shutdown_record.read(), [str(self.parent.id)])

    def test_a_claude_worker_and_an_idle_closed_codex_worker_get_no_stop_and_no_report(self) -> None:
        atomic_file.write_text_atomic(self.run_dir / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": self.parent.id}))
        _ = staff.set_run(self.parent.id, staff.OpenRun(self.run_dir))
        self.assertEqual(self.stop([self.open_worker(self.claude), worker_panes.ClosedWorker(self.codex)]), 0)
        self.active.assert_called_once_with(self.codex.id, self.run_dir, record=mock.ANY, read=mock.ANY)
        self.stop_row.assert_not_called()
        self.cancel.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_a_closed_codex_worker_with_an_open_pass_gets_its_pass_canceled(self) -> None:
        closed = worker_panes.ClosedWorker(self.codex)
        self.active.return_value = progress_history.ActiveDispatch("instance", ("launcher",))
        self.assertEqual(self.stop([closed], closed), 0)
        self.stop_row.assert_not_called()
        self.cancel.assert_called_once_with(self.run_dir, self.codex.id)
        self.assertEqual(self.sent, [(str(self.parent.id), worker_capacity.SENDER, "\n".join([
            HEADING, "Passes ended as canceled: implementer. Continue that work yourself from the worktree."]))])

    def test_unreadable_runs_of_one_parent_fault_only_the_closed_workers_of_that_parent(self) -> None:
        parent, row = self.second_parent()
        pass_runs = worker_panes.PassRuns

        def read(record: staff.StaffSnapshot, *, scanned: dict[str, list[str]] | None = None) -> worker_panes.PassRuns:
            if record.by_id(self.codex.id) is not None:
                raise ValueError("run state is unreadable")
            return pass_runs(record, scanned=scanned)

        with (mock.patch.object(worker_panes, "observe_parents", return_value={
                  self.parent.id: [worker_panes.ClosedWorker(self.codex)], parent.id: [worker_panes.ClosedWorker(row)]}),
              mock.patch.object(worker_panes, "PassRuns", side_effect=read)):
            self.assertEqual(self.stop([]), 1)
        self.stop_row.assert_not_called()
        self.assertEqual(self.sent, [
            (str(self.parent.id), worker_capacity.SENDER, "\n".join([
                HEADING, "Not proved stopped: implementer: run state is unreadable. Send it no work."])),
            (self.faults_to, worker_capacity.SENDER, "\n".join([
                FAULT_HEADING, "capacity-unit: implementer: not proved stopped: run state is unreadable"]))])

    def test_a_closed_codex_worker_with_an_older_open_pass_gets_its_pass_canceled(self) -> None:
        older = self.root / "older-run"
        atomic_file.write_text_atomic(older / unit_runs.STATE_FILE, json.dumps({
            "owner_staff_id": self.parent.id,
            "pass": {self.codex.name: {"worker_id": self.codex.id, "instance_id": "older", "status": "active"}},
        }))

        def active(_identity: staff.StaffId, run: Path, **_options: object
                   ) -> progress_history.ActiveDispatch | progress_history.NoActiveDispatch:
            return (progress_history.ActiveDispatch("older", ("launcher",)) if run == older
                    else progress_history.NoActiveDispatch())

        def cancel(run: Path, _identity: staff.StaffId) -> int:
            return int(run == older)

        self.active.side_effect = active
        self.cancel.side_effect = cancel
        closed = worker_panes.ClosedWorker(self.codex)
        with mock.patch.object(worker_panes, "parent_run_index", return_value={self.parent.current_session: [str(older)]}):
            self.assertEqual(self.stop([closed], closed), 0)
        self.cancel.assert_any_call(older, self.codex.id)
        self.stop_row.assert_not_called()
        self.assertEqual(self.sent, [(str(self.parent.id), worker_capacity.SENDER, "\n".join([
            HEADING, "Passes ended as canceled: implementer. Continue that work yourself from the worktree."]))])

    def test_the_report_names_live_commands_from_each_run_with_a_canceled_pass(self) -> None:
        older = self.root / "older-run"
        untouched = self.root / "untouched-run"
        primary_commands = self.run_dir / detached_runs.DETACHED_RUNS_DIR
        older_commands = older / detached_runs.DETACHED_RUNS_DIR
        self.cancel.side_effect = [1, 1, 0]
        self.live_runs.side_effect = [
            [{"run_id": "primary-command", "log": "/logs/primary-command.log"}],
            [{"run_id": "older-command", "log": "/logs/older-command.log"}],
        ]
        opened = self.open_worker()
        with mock.patch.object(worker_panes, "worker_pass_runs", return_value=(self.run_dir, older, untouched)):
            self.assertEqual(self.stop([opened], opened, worker_panes.ClosedWorker(self.codex)), 0)
        self.assertEqual(self.sent, [(str(self.parent.id), worker_capacity.SENDER, "\n".join([
            HEADING, "Stopped: implementer.",
            "Passes ended as canceled: implementer. Continue that work yourself from the worktree.",
            f"Detached run of implementer continues: primary-command: result {primary_commands / 'primary-command.json'}; "
            + "log /logs/primary-command.log.",
            f"Detached run of implementer continues: older-command: result {older_commands / 'older-command.json'}; "
            + "log /logs/older-command.log.",
        ]))])
        self.assertEqual(self.live_runs.call_args_list, [
            mock.call(primary_commands, frozenset({self.codex.id})),
            mock.call(older_commands, frozenset({self.codex.id})),
        ])

    def test_a_worker_not_proved_stopped_keeps_its_pass_and_faults_go_to_the_fault_reader(self) -> None:
        opened = self.open_worker()
        unknown = worker_panes.ProcessUnknownWorker(self.codex, "p1", "t1", "process unreadable")
        cases: tuple[tuple[tuple[worker_panes.WorkerPane, ...], worker_panes.Kept | object, str], ...] = (
            ((opened, opened, opened), object(), "the stop did not prove that the worker stopped"),
            ((opened, unknown), object(), "process unreadable"),
            ((), worker_panes.Kept("dispatch lock is held"), "dispatch lock is held"),
        )
        for later, lock, reason in cases:
            with self.subTest(reason=reason):
                self.sent.clear()
                self.lock = lock
                self.assertEqual(self.stop([opened], *later), 1)
                self.cancel.assert_not_called()
                self.close.assert_not_called()
                self.assertEqual(self.sent, [
                    (str(self.parent.id), worker_capacity.SENDER, "\n".join([
                        HEADING, f"Not proved stopped: implementer: {reason}. Send it no work."])),
                    (self.faults_to, worker_capacity.SENDER, "\n".join([
                        FAULT_HEADING, f"capacity-unit: implementer: not proved stopped: {reason}"]))])

    def test_a_failed_stop_of_one_worker_does_not_end_the_sweep(self) -> None:
        other = fixture_worker("reader", self.parent.id, backend=staff.CodexBackend(self.root / "codex"))
        opened, stopped = self.open_worker(), worker_panes.StoppedWorker(other, "p2", "t2")
        seen: list[str] = []

        @contextmanager
        def lock(parent: staff.StaffId, name: staff.WorkerName, *, blocking: bool = False,
                 deadline: float = 0) -> Generator[object]:
            del parent, blocking, deadline
            seen.append(name.value)
            if name.value == "implementer":
                raise herdr_types.HerdrFailure("pane read failed", "unreadable")
            yield self.lock

        with mock.patch.object(worker_panes, "worker_lock", side_effect=lock):
            self.assertEqual(self.stop([opened, self.open_worker(other)], self.open_worker(other), stopped), 1)
        self.assertCountEqual(seen, ["implementer", "reader"])
        self.assertEqual([call.args[0] for call in self.stop_row.call_args_list], [other])
        self.assertIn("Stopped: reader.", self.sent[0][2])
        self.assertIn("Not proved stopped: implementer: pane read failed. Send it no work.", self.sent[0][2])
        self.assertEqual(self.sent[1][0], self.faults_to)

    def test_an_unreadable_pass_state_is_a_fault_and_a_live_detached_run_is_named(self) -> None:
        opened = self.open_worker()
        self.cancel.side_effect = SystemExit("unit state is unreadable")
        self.live_runs.return_value = [{"run_id": "run-7", "log": "/logs/run-7.log"}]
        self.assertEqual(self.stop([opened], opened, worker_panes.ClosedWorker(self.codex)), 1)
        self.live_runs.assert_called_once_with(self.run_dir / detached_runs.DETACHED_RUNS_DIR, frozenset({self.codex.id}))
        self.assertEqual(self.sent, [
            (str(self.parent.id), worker_capacity.SENDER, "\n".join([
                HEADING, "Stopped: implementer.", "Pass stays open: implementer: unit state is unreadable.",
                f"Detached run of implementer continues: run-7: result {self.run_dir / detached_runs.DETACHED_RUNS_DIR / 'run-7.json'}; "
                + "log /logs/run-7.log."])),
            (self.faults_to, worker_capacity.SENDER, "\n".join([
                FAULT_HEADING, "capacity-unit: implementer: pass not canceled: unit state is unreadable"]))])

    def test_a_stopped_pane_that_does_not_close_is_in_the_report_and_the_fault_lines(self) -> None:
        opened, stopped = self.open_worker(), worker_panes.StoppedWorker(self.codex, "p1", "t1")
        run = f"run-7: result {self.run_dir / detached_runs.DETACHED_RUNS_DIR / 'run-7.json'}; log /logs/run-7.log"
        cases: tuple[tuple[object, bool, str], ...] = (
            (worker_panes.Kept("a detached run is live"), True,
             "Pane stays open: implementer: a detached run is live; it closes when its detached run ends"),
            (worker_panes.Kept("a launcher is live"), False, "Pane stays open: implementer: a launcher is live"),
            (worker_panes.UncertainWorker(self.codex, "pane close is incomplete"), False,
             "Pane close is uncertain: implementer: pane close is incomplete"),
            (herdr_types.HerdrFailure("pane read failed", "unreadable"), False,
             "Pane close is uncertain: implementer: pane read failed"),
        )
        for closed, held, line in cases:
            with self.subTest(line=line):
                self.sent.clear()
                self.close.reset_mock(side_effect=True, return_value=True)
                if isinstance(closed, Exception):
                    self.close.side_effect = closed
                else:
                    self.close.return_value = closed
                self.live_runs.return_value = [{"run_id": "run-7", "log": "/logs/run-7.log"}] if held else []
                self.assertEqual(self.stop([opened], opened, stopped), 1)
                self.close.assert_called_once_with(self.parent.id, staff.WorkerName("implementer"), lock=self.lock, park=DEAD_PANE)
                self.assertEqual(self.sent, [
                    (str(self.parent.id), worker_capacity.SENDER, "\n".join([
                        HEADING, "Stopped: implementer.",
                        "Passes ended as canceled: implementer. Continue that work yourself from the worktree.",
                        *([f"Detached run of implementer continues: {run}."] if held else []), line + "."])),
                    (self.faults_to, worker_capacity.SENDER, "\n".join([FAULT_HEADING, f"capacity-unit: {line}"]))])

    def test_report_delivery_failure_does_not_keep_account_cleanup_open(self) -> None:
        opened = self.open_worker()
        closed = worker_panes.ClosedWorker(self.codex)
        stopped = worker_panes.StoppedWorker(self.codex, "p1", "t1")
        for check, responses in (
            ("no-worker mode", ()),
            ("failed", ((3, "FAILED: no such session"), (0, "SENT: delivered"))),
            ("sent", ((0, "SENT: delivered"),)),
            ("queued", ((1, "QUEUED: durable acceptance. recipient offline"),)),
            ("malformed", ((0, "SENT: delivered"),)),
            ("live detached run", ((3, "FAILED: no such session"), (0, "SENT: delivered"))),
            ("report write fails", ((0, "SENT: delivered"),)),
            ("pane closes on retry", ((0, "SENT: delivered"), (0, "SENT: delivered"))),
            ("quota lock fails", ((0, "SENT: delivered"),)),
            ("saved notice and shorter file notice", ((0, "SENT: delivered"),)),
        ):
            with self.subTest(check=check):
                if check == "no-worker mode":
                    with mock.patch.object(broadcast, "send", return_value="no such session"):
                        self.assertEqual(self.stop([opened], opened, closed), 1)
                    continue
                self.cancel.reset_mock()
                home = self.root / "codex"
                token = "cleanup-" + check
                digest = hashlib.sha256(token.encode()).hexdigest()
                report_path = self.root / "quota-stop-reports" / f"{digest}.json"
                self.active.return_value = progress_history.ActiveDispatch("stopped-pass", ("fixture",))
                target = codex_hard_stop.WorkerCleanupTarget(worker=self.codex.id, session=self.codex.current_session,
                    run=str(self.run_dir), open_pass="stopped-pass", director=self.parent.id, worker_name=self.codex.name)
                shorter_notice = check == "saved notice and shorter file notice"
                write_fails = check == "report write fails" or shorter_notice
                pane_retry = check == "pane closes on retry"
                lock_fails = check == "quota lock fails"
                has_detached_run = write_fails or pane_retry or check == "live detached run"
                killed = has_detached_run or lock_fails or check == "malformed"
                if killed:
                    target["killed"] = True
                self.live_runs.return_value = ([{"run_id": "run-7", "log": "/logs/run-7.log"}]
                                               if has_detached_run else [])
                pending = iter(responses)

                if check == "malformed":
                    report_path.parent.mkdir(exist_ok=True)
                    _ = report_path.write_text("{broken report")

                def observe(*_args: object) -> worker_panes.ClosedWorker | worker_panes.StoppedWorker:
                    if check == "malformed":
                        self.assertEqual(report_path.read_text(), "{broken report")
                    return stopped if pane_retry else closed

                def send_command(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    code, output = next(pending)
                    return subprocess.CompletedProcess(argv, code, output, "")

                def start_report(_what: str, script: str, arguments: Callable[[], list[str]],
                                 **_options: object) -> bool:
                    self.assertEqual(script, "production/worker_capacity.py")
                    self.assertEqual(arguments(), ["retry-report", digest])
                    self.assertEqual(worker_capacity.main(arguments()), 0)
                    return True

                quota_lock = self.root / ".quota.json.lock"

                def cancel_and_fail_quota_lock(_run: Path, _worker: staff.StaffId) -> int:
                    quota_lock.unlink()
                    quota_lock.mkdir()
                    return 1

                with (mock.patch.dict(os.environ, {codex_hard_stop.CLEANUP_HOME_ENV: str(home),
                                                  codex_hard_stop.CLEANUP_REQUEST_ENV: token}),
                      mock.patch.object(quota_alert, "STATE", self.root / "quota.json"),
                      mock.patch.object(worker_capacity, "_observe_account_worker", side_effect=observe) as observed,
                      mock.patch.object(worker_capacity, "run_message_command", side_effect=send_command) as send):
                    with quota_alert.state_file() as state:
                        state["weekly_zero_stop_cleanups"] = {token: quota_alert.WeeklyZeroStopCleanup(
                            home=str(home), workers=[target], awaiting_exit=[], leader_signalled=True)}
                    if pane_retry:
                        self.close.reset_mock()
                        self.close.side_effect = (worker_panes.Kept("a detached run is live"), worker_panes.Closed())
                    if lock_fails:
                        self.cancel.side_effect = cancel_and_fail_quota_lock
                    try:
                        with (mock.patch.object(worker_capacity.AccountCleanupReport, "save", side_effect=OSError("fixture write failed"))
                              if write_fails or pane_retry else nullcontext()):
                            self.assertEqual(worker_capacity.main(["stop"]), int(pane_retry or lock_fails))
                        if lock_fails:
                            self.assertEqual(worker_capacity.main(["retry-report", digest]), 1)
                            send.assert_not_called()
                    finally:
                        if lock_fails:
                            self.cancel.side_effect = None
                            if quota_lock.is_dir():
                                quota_lock.rmdir()
                    if write_fails or pane_retry:
                        send.assert_not_called()
                    if shorter_notice:
                        with quota_alert.state_file() as state:
                            saved = state.get("weekly_zero_stop_reports", {})[digest]
                            key, = saved
                        text = f"{HEADING}\nStopped: implementer.\nKilled Codex session: {self.codex.current_session}."
                        worker_capacity.AccountCleanupReport((
                            worker_capacity.CleanupNotice(str(self.parent.id), text, key),)).save(report_path)
                        quota_lock.unlink()
                        quota_lock.mkdir()
                        try:
                            self.assertEqual(worker_capacity.main(["retry-report", digest]), 1)
                            send.assert_not_called()
                        finally:
                            quota_lock.rmdir()
                    if pane_retry:
                        with quota_alert.state_file() as state:
                            request = state.get("weekly_zero_stop_cleanups", {})[token]
                            self.assertIsNone(request.get("completed"))
                        self.active.return_value = progress_history.NoActiveDispatch()
                        self.live_runs.return_value = []
                        self.assertEqual(worker_capacity.main(["stop"]), 0)
                        self.assertEqual(self.close.call_count, 2)
                        self.close.side_effect = None
                    with quota_alert.state_file() as state:
                        requests = state.get("weekly_zero_stop_cleanups", {})
                        if lock_fails:
                            self.assertIsNone(requests[token].get("completed"))
                        else:
                            self.assertTrue(requests[token].get("completed"))
                        del requests[token]
                    with mock.patch.object(quota_alert, "_start_detached", side_effect=start_report) as start:
                        quota_alert._retry_weekly_zero_reports()  # pyright: ignore[reportPrivateUsage]
                        quota_alert._retry_weekly_zero_reports()  # pyright: ignore[reportPrivateUsage]
                    self.assertEqual(start.call_count, int(lock_fails or write_fails or (len(responses) == 2 and not pane_retry)))
                    if check == "malformed":
                        saved, = report_path.parent.glob(f"{digest}.invalid-*")
                        self.assertEqual(saved.read_text(), "{broken report")
                    argv = cast(list[str], send.call_args_list[0].args[0])
                    self.assertEqual(argv[argv.index("--to") + 1], str(self.parent.id))
                    self.assertEqual(argv[argv.index("--from") + 1], worker_capacity.SENDER)
                    lines = [HEADING]
                    if killed:
                        lines.append("Stopped: implementer.")
                    lines.append("Passes ended as canceled: implementer. Continue that work yourself from the worktree.")
                    if has_detached_run:
                        result = self.run_dir / detached_runs.DETACHED_RUNS_DIR / "run-7.json"
                        lines.append(f"Detached run of implementer continues: run-7: result {result}; log /logs/run-7.log.")
                    if pane_retry:
                        lines.append("Pane stays open: implementer: a detached run is live; it closes when its detached run ends.")
                    if killed:
                        lines.extend([f"Killed Codex session: {self.codex.current_session}.", "Canceled pass ID stopped-pass."])
                    self.assertEqual(argv[argv.index("--text") + 1], "\n".join(lines))
                    if pane_retry:
                        self.assertEqual(send.call_count, 2)
                        fault_argv = cast(list[str], send.call_args_list[1].args[0])
                        self.assertEqual(fault_argv[fault_argv.index("--to") + 1], self.faults_to)
                    else:
                        self.assertEqual(send.call_args_list, [send.call_args_list[0]] * len(responses))
                    self.assertIn("--once-per-key", argv)
                    self.assertEqual(observed.call_count, 2 if pane_retry else 1)
                    self.cancel.assert_called_once_with(self.run_dir, self.codex.id)

    def test_main_accepts_only_stop(self) -> None:
        self.assertEqual(worker_capacity.main([]), 2)
        self.assertEqual(worker_capacity.main(["start"]), 2)
        self.assertEqual(worker_capacity.main(["stop", "--force"]), 2)
        self.assertEqual(worker_capacity.main(["stop"]), 0)
        self.assertEqual(worker_capacity.main(["stop", "--repeat"]), 0)


class CanceledWorkerAssignmentTests(unittest.TestCase):
    def test_canceled_worker_accepts_a_new_assignment_after_its_detached_run_ends(self) -> None:
        case = set_up_fixture(self.addCleanup, worker_fixture.WorkerCommandTests("runTest"))
        case.agent.without_done = True
        status = case.run_dir / "impl_status"
        following = case.run_dir / "next-prompt.md"
        atomic_file.write_text_atomic(following, "Start the next assignment.\n")

        def assign(prompt: Path) -> tuple[int, str, str]:
            return case.command("assign", "impl", str(prompt), "--name", "impl", "--slot", "impl", "--phase", "8",
                                "--kind", "assign", "--session-dir", str(case.run_dir), "--launcher-command", '["assign.sh"]')

        with mock.patch.dict(os.environ, {progress_history.ASSIGN_STATUS_FILE_ENV: str(status)}):
            self.assertEqual(assign(case.prompt), (0, "submitted\n", ""))
            pane, _ = case.agent.submitted[-1]
            row = case.agent.row(pane)
            instance = str(worker_panes.worker_pass(row, case.run_dir)["instance_id"])
            self.assertEqual(status.read_text(), "running\n")
            case.agent.append(pane, "user", "Detached run: earlier-result\nRun finished: private verification")
            path, record = case.detached_record(row, "last-run")
            record.update(status="running", pane_dispatch_id=instance)
            with subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()", "detached_runs.py", "supervise", str(path)],
                stdin=subprocess.PIPE, text=True,
            ) as supervisor:
                record["pid"] = supervisor.pid
                atomic_file.write_text_atomic(path, json.dumps(record))
                self.assertTrue(case.fixture.world.stop(row, case.fixture.world))
                self.assertEqual(progress_history.cancel_worker_passes(case.run_dir, row.id), 1)
                self.assertEqual(status.read_text(), "error\n")
                self.assertEqual(turn_end.run_finished(row.id, instance), detached_runs.CompletionReplay.RETRY)
                self.assertIn(pane, case.fixture.world.locations)
                answer = ("answer", row.name, "--text", "Report the result.")
                code, output, errors = assign(following)
                self.assertEqual((code, output), (worker.ExitCode.BUSY, ""), errors)
                self.assertEqual(case.command(*answer), (code, output, errors))
                record.update(status="finished", delivery="sent: holder received the result")
                atomic_file.write_text_atomic(path, json.dumps(record))
                assert supervisor.stdin is not None
                supervisor.stdin.close()
            self.assertEqual(turn_end.run_finished(row.id, instance), detached_runs.CompletionReplay.HANDLED)
            self.assertNotIn(pane, case.fixture.world.locations)
            code, output, errors = case.command(*answer)
            self.assertEqual((code, output), (worker.ExitCode.REFUSED, ""), errors)
            self.assertIn("no active pass. Use assign.sh for new work.", errors)
            atomic_file.write_text_atomic(status, "running\n")
            self.assertEqual(assign(following), (0, "submitted\n", ""))
            self.assertNotEqual(worker_panes.worker_pass(row, case.run_dir)["instance_id"], instance)
            # The closed pane stays closed; the next assignment goes to a new pane.
            self.assertNotEqual(case.agent.submitted[-1][0], pane)
            self.assertIn(case.agent.submitted[-1][0], case.fixture.world.locations)


if __name__ == "__main__":
    _ = unittest.main()
