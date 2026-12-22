"""Retry an admitted pane move after the member host stops."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from typing import cast
from contextvars import ContextVar
import time
from unittest.mock import patch

from scripts.accounts import accounts, moves, pane_moves, role_map, test_accounts, test_moves, unit_watchdog
from scripts.agents import restart, stop_results, stop_resume, worker_lifecycle
from scripts.direct import progress_history
from scripts.herdr import herdr, worker_panes
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_worker


class PaneMoveRecoveryTests(unittest.TestCase):
    def test_selection_orders_busy_tasks_before_other_tasks_and_uncertain_workers(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
        unknown, idle, busy = rows = tuple(fixture.worker(name, family="codex") for name in ("unknown", "idle", "busy"))
        record = staff.local_snapshot()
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
                 why: str, run: Path) -> accounts.SessionMoveOutcome:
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
