"""Retry an admitted pane move after the member host stops."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.accounts import accounts, moves, pane_moves, role_map, test_accounts, test_moves, unit_watchdog
from scripts.agents import restart, stop_results, stop_resume
from scripts.herdr import herdr, worker_panes
from scripts.lib.groups_file_test_support import checked_groups_file
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id


class PaneMoveRecoveryTests(unittest.TestCase):
    def test_live_document_worker_move_schedules_the_document_job_stop(self) -> None:
        worker = staff.native_id(fixture_runtime_id("live-document-move"))
        parent = staff.native_id(fixture_runtime_id("live-document-move-parent"))
        binding = staff.DocumentJobBinding("a" * 64, "reviewer", 1, live_worker=True)
        row = staff.StaffRow(worker, "worker", "live-document-move", staff.ReportsTo(parent), current_session=worker,
                            ownership=staff.RecordedOwnership(1, "codex", "natedev"), job_binding=binding)
        record = staff.StaffSnapshot((row,))
        with (patch.object(stop_resume, "request_document_job_stop") as stop,
              patch.object(pane_moves, "_worker_move", side_effect=AssertionError("ordinary worker move"))):
            result = pane_moves.move_worker(row, record, "codex2", "Fixture move.", Path("/fixture/run"))
        self.assertEqual(result, accounts.SessionMoveRefused(worker, "the document job stop is scheduled", 0))
        stop.assert_called_once_with(staff.ActiveDocumentJob(binding, staff.StaffOwner(row, "codex", "natedev", 1)))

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
