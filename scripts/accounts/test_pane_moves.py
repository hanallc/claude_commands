"""Retry an admitted pane move after the member host stops."""

from __future__ import annotations

import json
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from uuid import uuid4
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from typing import cast
from contextvars import ContextVar
import time
from unittest.mock import patch

from scripts.accounts import accounts, moves, pane_moves, role_map, test_accounts, test_moves, unit_watchdog
from scripts.agents import restart, stop_results, stop_resume, worker_lifecycle
from scripts.berth import work_name
from scripts.direct import phase_paths, progress_history
from scripts.herdr import herdr, worker_panes
from scripts.lib import atomic_file, unit_runs
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_worker


class PaneMoveRecoveryTests(unittest.TestCase):
    def test_wrong_codex_account_refuses_the_move_before_admission(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        row = fixture.worker(family="codex")
        fixture.dispatch(row)
        row = staff.by_id(row.id)
        assert row is not None
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex1", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        pin = moves.member_pin(row.id, "workers", test_member=False)
        result = pane_moves.move_worker(row, staff.snapshot(), "codex2", "Hand move.", fixture.run_dir)
        self.assertEqual(result, accounts.SessionMoveRefused(row.id,
            "codex2 is not the configured worker account codex1. To move all live workers, run accounts.py move workers codex2."))
        self.assertEqual(moves.read_member_move_claims(row.id), moves.MemberMoveClaims())
        self.assertEqual(moves.member_pin(row.id, "workers", test_member=False), pin)

    @staticmethod
    def damaged_switch(row: staff.StaffRow, target: str) -> moves.MemberMoveRequest:
        """Leave the claim and an empty journal of a change between Claude and Codex that stopped in the middle."""
        revision = moves.member_move_revision("workers", member=row.id, target=target, test_member=False)
        request = moves.MemberMoveRequest(uuid4().hex, revision, target, moves.ProfileFamilyMove.SWITCH)
        _ = moves.queue_member_move(row.id, request)
        _ = moves.admit_member_move(row.id, request, revision, source_account="codex1")
        journal = cast(Callable[[str, str], Path], vars(stop_resume)["_profile_switch_path"])(request.operation, row.id)
        journal.parent.mkdir(parents=True, exist_ok=True)
        _ = journal.write_text("{}")
        return request

    def test_an_open_switch_with_a_damaged_journal_refuses_the_move_without_a_command(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        row = fixture.worker(family="codex")
        fixture.dispatch(row)
        row = staff.by_id(row.id)
        assert row is not None
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        request = self.damaged_switch(row, "codex2")
        before = moves.read_member_move_claims(row.id)
        result = pane_moves.move_worker(row, staff.snapshot(), "codex2", "Hand move.", fixture.run_dir)
        self.assertEqual(result, accounts.SessionMoveRefused(row.id, f"{row.name}: the move to codex2 is still open."
            + " The switch cannot be read: profile switch source: expected a JSON object."))
        for held, state in ((row, ""), (replace(row, paused=staff.Paused("now", "user", "Fixture pause.")), ", and the worker is paused"),
                            (replace(row, exited=staff.Exited("now", "user", "Fixture exit.")), ", and the worker exited")):
            self.assertEqual(stop_resume.open_move_refusal(held, request), f"{row.name}: the move to codex2 is still open{state}."
                             + " The switch cannot be read: profile switch source: expected a JSON object.")
        self.assertEqual(moves.read_member_move_claims(row.id), before)
        self.assertEqual(fixture.world.launches, [])

    def test_a_group_move_names_the_worker_that_stayed(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        moved, stayed = (fixture.worker(name, family="codex") for name in ("moved", "stayed"))
        _ = staff.set_worker_role(moved.id, staff.KnownWorkerRole("impl"))
        fixture.dispatch(stayed)
        role_map.write_role_map(role_map.RoleMapChange("workers", "codex2", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        request = self.damaged_switch(stayed, "codex2")
        moves.append_move({"kind": "requested", "scope": "group", "at": "2026-11-10T22:00:00Z", "tool": "codex",
                           "subject": "workers", "move_id": "group", "cause": "by hand", "why": "Hand move.",
                           "from": "codex1", "to": "codex2", "window": "unknown"})
        result = fixture.move("codex2")
        self.assertEqual({outcome.session_id: isinstance(outcome, accounts.SessionMoveRefused) for outcome in result.outcomes},
                         {moved.id: False, stayed.id: True}, result.stderr)
        _ = write_config_fixture(fixture.root / "conf/accounts.conf", "move.status_count=20\n")
        entries = moves.read_moves()
        outcome, = (entry for entry in entries if entry["move_id"] == "group" and entry["kind"] != "requested")
        assert outcome["kind"] == "confirmed", outcome
        name = staff.snapshot().qualified_name(stayed)
        reason = stop_resume.open_move_refusal(stayed, request)
        self.assertEqual(outcome.get("unmoved"), {name: reason})
        lines = accounts._move_status_lines(entries, timezone.utc)  # pyright: ignore[reportPrivateUsage]
        self.assertEqual([line.endswith(f"; not moved: {name} ({reason})") for line in lines if " workers: " in line], [True, True], lines)

    def test_a_group_move_does_not_name_a_worker_whose_last_step_is_unconfirmed(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        fixture.dispatch(row := fixture.worker(family="codex"))
        moves.append_move({"kind": "requested", "scope": "group", "at": "2026-11-10T22:00:00Z", "tool": "codex",
                           "subject": "workers", "move_id": "group", "cause": "by hand", "why": "Hand move.",
                           "from": "codex1", "to": "codex2", "window": "unknown"})
        for reason in accounts.UnconfirmedMove:
            with (self.subTest(reason=reason),
                  patch.object(pane_moves, "move_worker", return_value=accounts.SessionMoveRefused(row.id, reason))):
                self.assertEqual(fixture.move("codex2").returncode, 1)
                self.assertNotIn("unmoved", moves.read_moves()[-1])

    def test_retry_starts_a_stopped_worker_after_the_selection_changes(self) -> None:
        for stage in ("queued", "admitted", "launched"):
            with self.subTest(stage=stage), ExitStack() as scope:
                fixture = set_up_fixture(scope.callback, test_accounts.PaneWorkerMoveTests())
                row = fixture.worker(live=False)
                fixture.dispatch(row)
                row = staff.by_id(row.id)
                assert row is not None
                target = "claude1" if stage == "launched" else "claude2"
                _ = accounts.set_group_account("showrunners", "claude1", why="Initial selection.")
                revision = moves.member_move_revision("showrunners", member=row.id, target=target, test_member=False)
                request = moves.MemberMoveRequest(uuid4().hex, revision, target)
                _ = moves.queue_member_move(row.id, request)
                if stage != "queued":
                    _ = moves.admit_member_move(row.id, request, revision, source_account="claude3")
                _ = accounts.set_group_account("showrunners", "claude3", why="New selection.")
                result = pane_moves.move_worker(row, staff.snapshot(), target, "Retry.", fixture.run_dir)
                self.assertIsInstance(result, stop_results.ClaudeUp, result)
                self.assertEqual(len(fixture.world.launches), 1)
                self.assertIs(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove.NONE)

    def test_pane_move_leaves_native_continuation_to_its_owner(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        row = fixture.worker()
        fixture.dispatch(row)
        row = staff.by_id(row.id)
        assert row is not None
        _ = accounts.set_group_account("showrunners", "claude1", why="Initial selection.")
        revision = moves.member_move_revision("showrunners", member=row.id, target="claude1", test_member=False)
        request = moves.MemberMoveRequest(uuid4().hex, revision, "claude1", moves.NativeGroupMove(row.id, row.current_session))
        _ = moves.queue_member_move(row.id, request)
        _ = moves.admit_member_move(row.id, request, revision, source_account="claude3")
        for target, prompts in (("claude1", 0), ("claude2", 1)):
            with self.subTest(target=target):
                result = pane_moves.move_worker(row, staff.snapshot(), target, "Hand move.", fixture.run_dir)
                self.assertIsInstance(result, stop_results.ClaudeUp, result)
                self.assertEqual(sum(command[:2] == ("agent", "prompt") for command in fixture.world.commands), prompts)

    def test_a_move_after_an_earlier_phase_keeps_the_conversation(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        row = fixture.worker()
        fixture.dispatch(row)
        row = staff.by_id(row.id)
        assert row is not None
        path = fixture.run_dir / unit_runs.STATE_FILE
        state = cast(dict[str, object], json.loads(path.read_text()))
        passes = cast(dict[str, dict[str, object]], state["pass"])
        passes[row.name]["phase"] = {"id": "earlier"}
        state["open_phases"] = [{"id": "later", "title": "Later", "instance_id": "later-phase",
                                 "started_at": 2, "status": "active"}]
        atomic_file.write_text_atomic(path, json.dumps(state))
        atomic_file.write_text_atomic(fixture.run_dir / "history.jsonl", json.dumps({
            "event_type": "pass_started", "worker_id": row.id, "phase_id": "earlier"}) + "\n")
        directory = phase_paths.phase_directory(fixture.run_dir, "later")
        directory.mkdir(parents=True)
        atomic_file.write_text_atomic(directory / work_name.WORK_NAME_FILE,
                                      work_name.legacy_work_name(fixture.owner.current_session, "later"))
        self.assertIs(worker_panes.last_pass(row, fixture.run_dir, "later"), worker_panes.LastPass.OTHER_WORK)
        result = pane_moves.move_worker(row, staff.snapshot(), "claude2", "Hand move.", fixture.run_dir)
        self.assertIsInstance(result, stop_results.ClaudeUp, result)
        moved = staff.by_id(row.id)
        assert moved is not None
        self.assertEqual(moved.current_session, row.current_session)
        arguments = fixture.world.requests[-1][1]
        self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)

    def test_selection_keeps_a_closed_worker_with_an_admitted_move(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        admitted, empty = rows = tuple(
            fixture_worker(name, fixture.owner.id, backend=staff.CodexBackend(fixture.root / ".codex1"))
            for name in ("admitted", "empty"))
        revision = moves.member_move_revision("workers", member=admitted.id, target="codex2", test_member=False)
        request = moves.MemberMoveRequest(uuid4().hex, revision, "codex2")
        _ = moves.queue_member_move(admitted.id, request)
        _ = moves.admit_member_move(admitted.id, request, revision, source_account="codex1")
        self.assertEqual(pane_moves.select_workers(rows, staff.snapshot()),
                         accounts.WorkerMoveSelection((admitted,), (empty,)))

    def test_selection_orders_busy_tasks_before_other_tasks_and_uncertain_workers(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        unknown, idle, busy = rows = tuple(fixture.worker(name, family="codex") for name in ("unknown", "idle", "busy"))
        record = staff.snapshot()
        states = [worker_panes.UncertainWorker(unknown, "missing evidence"), worker_panes.ClosedWorker(idle),
                  worker_panes.OpenWorker(busy, "w1:p3", "terminal", herdr.AgentStatus.WORKING)]
        task = progress_history.ActiveDispatch("task", ("assign.sh",))
        with (patch.object(worker_panes, "observe_parents", return_value={fixture.owner.id: states}),
              patch.object(worker_panes.PassRuns, "dispatches", side_effect=[
                  (progress_history.NoActiveDispatch(),), (task,), (task,)])):
            self.assertEqual(pane_moves.select_workers(rows, record).selected, (busy, idle, unknown))

    def test_parallel_moves_include_a_closed_worker_that_gets_a_task(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        first = fixture.worker("first", family="codex")
        second = fixture.worker("second", family="codex")
        late = fixture_worker("late", fixture.owner.id, backend=staff.CodexBackend(fixture.root / ".codex1"))
        together = Barrier(2, timeout=10)
        marker = ContextVar("move_marker", default=False)
        _ = marker.set(True)
        deadline = time.monotonic() + 60

        def move(row: staff.StaffRow, record: staff.StaffSnapshot, target: str,
                 why: str, run: Path, **_options: object) -> accounts.SessionMoveOutcome:
            del record, target, why, run
            if row.id in (first.id, second.id):
                self.assertTrue(marker.get())
                self.assertEqual(worker_lifecycle.effective_deadline(), deadline)
                _ = together.wait()
            if row.id == first.id:
                fixture.dispatch(late)
                raise RuntimeError("first worker failed")
            return accounts.SessionMoveRefused(row.id, "fixture", 0)

        with (worker_lifecycle.operation_deadline(deadline=deadline),
              patch.object(pane_moves, "move_worker", side_effect=move) as visit):
            result = fixture.move("codex2")
        self.assertCountEqual([cast(staff.StaffRow, call.args[0]).id for call in visit.call_args_list], [first.id, second.id, late.id])
        self.assertEqual(result.returncode, 1)
        self.assertIn("first worker failed", result.stderr)
        self.assertIn(accounts.SessionMoveRefused(second.id, "fixture", 0), result.outcomes)

    def test_failed_test_destination_recovers_on_the_current_test_account(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True))
        worker = fixture.worker("i1716-fixture-legacy-pane")
        fixture.dispatch(worker)
        worker = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
        record = staff.snapshot()
        start = worker_panes.start_or_resume
        attempts: list[str] = []

        def fail_destination(parent: staff.StaffId, name: staff.WorkerName, role: staff.WorkerRole, *,
                             account: worker_panes.DestinationWorkerAccount, lock: worker_panes.WorkerLockHold,
                             policy: worker_panes.LaunchPolicy) -> worker_panes.WorkerStart:
            attempts.append(account.label)
            if len(attempts) == 1:
                return worker_panes.StartRefused(worker_panes.StartRefusal.ACCOUNT_UNAVAILABLE, "fixture destination failure")
            return start(parent, name, role, account=account, lock=lock, policy=policy)

        with patch.object(role_map, "is_role_map_host", return_value=True):
            path = checked_groups_file(role_map.groups_file())
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text('{"showrunners":"claude1","test":{"claude":"claude2"}}')
            with patch.object(worker_panes, "start_or_resume", side_effect=fail_destination):
                result = pane_moves.move_worker(worker, record, "claude2", "Fixture move.", fixture.run_dir)
            self.assertEqual(moves.test_member_account("showrunners").label, "claude2")
        assert isinstance(result, accounts.SessionMoveRefused), result
        self.assertIn("source resumed on claude2", result.reason)
        self.assertEqual(attempts, ["claude2", "claude2"])
        self.assertEqual(fixture.world.requests[-1][2]["CLAUDE_CONFIG_DIR"], str(fixture.account_home("claude2")))

    def test_next_pane_move_completes_the_claim_after_host_loss(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests(test_roles=True))
        _ = write_config_fixture(fixture.root / "conf/accounts.conf", "move.admitted_claim_lease_seconds=30\n")
        worker = fixture.worker("i1716-gomez-2-pane-host-loss")
        fixture.dispatch(worker)
        worker = staff.set_home(worker.id, staff.SessionHome(fixture.account_home("claude1")))
        test_moves.WorkerGroupAdmissionTests.record_pane_receipts(fixture, worker, "claude2")
        role_map.write_role_map(role_map.RoleMapChange("showrunners", "claude1", "Fixture selection.",
                                                     datetime.now(timezone.utc).isoformat()))
        watchdog = unit_watchdog._restart  # pyright: ignore[reportPrivateUsage]

        def move() -> accounts.SessionMoveOutcome:
            record = staff.snapshot()
            row = record.by_id(worker.id)
            assert row is not None
            return pane_moves.move_worker(row, record, "claude2", "Fixture move.", fixture.run_dir)

        def lose_host(row: staff.StaffRow, client: herdr.Herdr, *, deadline: float) -> bool:
            self.assertTrue(fixture.stop_worker(row, client, deadline=deadline))
            raise SystemExit("Fixture member host stopped.")

        with patch.object(role_map, "is_role_map_host", return_value=True):
            path = checked_groups_file(role_map.groups_file())
            _ = path.write_text('{"showrunners":"claude1","test":{"claude":"claude2"}}')
            with (patch.object(restart, "stop_row", side_effect=lose_host),
                  self.assertRaisesRegex(SystemExit, "Fixture member host stopped")):
                _ = move()
            claim = moves.read_member_move_claims(worker.id).admitted
            assert isinstance(claim, moves.MemberMoveClaim), claim
            self.assertIs(claim.request.driver, moves.PaneWorkerMove.PANE)
            self.assertEqual(fixture.world.stops, [worker.current_session])

            with (patch.object(stop_resume, "resume") as resume,
                  patch.object(stop_resume, "move_sessions") as move_sessions):
                self.assertEqual(watchdog("claude2", worker.current_session, worker.id),
                                 unit_watchdog.RecoveryPending())
            resume.assert_not_called()
            move_sessions.assert_not_called()
            self.assertEqual(moves.read_member_move_claims(worker.id).admitted, claim)
            self.assertEqual(fixture.world.launches, [])

            result = move()

        assert isinstance(result, stop_results.ClaudeUp), result
        self.assertEqual(result.account, "claude2")
        self.assertIs(moves.read_member_move_claims(worker.id).admitted, moves.NoAdmittedMemberMove.NONE)
        entries = [entry for entry in moves.read_moves() if entry["subject"] == worker.id]
        self.assertEqual([(entry["kind"], entry["move_id"]) for entry in entries],
                         [("requested", claim.request.operation), ("confirmed", claim.request.operation)])
        self.assertEqual(fixture.world.stops, [worker.current_session])
        self.assertEqual(len(fixture.world.launches), 1)


if __name__ == "__main__":
    _ = unittest.main()
