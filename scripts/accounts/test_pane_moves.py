"""Retry an admitted pane move after the member host stops."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from scripts.accounts import accounts, moves, pane_moves, role_map, test_accounts, test_moves, unit_watchdog
from scripts.agents import restart, stop_results, stop_resume
from scripts.herdr import herdr
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.production import staff


class PaneMoveRecoveryTests(unittest.TestCase):
    def test_next_pane_move_completes_the_claim_after_host_loss(self) -> None:
        fixture = set_up_fixture(self.addCleanup, test_accounts.PaneWorkerMoveTests())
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
