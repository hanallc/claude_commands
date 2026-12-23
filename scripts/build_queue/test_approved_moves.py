"""Approved moves of one waiting run (List 408)."""
from __future__ import annotations

from dataclasses import replace
import unittest

from scripts.build_queue import admission_protocol as wire, approved_moves, placement
from scripts.build_queue.admission_test_support import AdmissionFixture

GRANT = approved_moves.GrantMoves("producer-id", ("chosen",), 100.0, 200.0, approved_moves.NoGrantCount())
NOT_REVOKED = approved_moves.NotRevoked()


def saved(grant: approved_moves.GrantMoves = GRANT, *, used: int = 0,
          revoked_at: float | approved_moves.NotRevoked = NOT_REVOKED) -> approved_moves.SavedGrant:
    return approved_moves.SavedGrant(grant, "nate: let the producer move chosen", "user", 90.0, used, revoked_at)


class GrantRefusalTests(unittest.TestCase):
    def test_a_grant_names_each_reason_and_its_period_starts_inclusive_and_ends_exclusive(self) -> None:
        counted = replace(GRANT, end=approved_moves.NoGrantEnd(), count=2)
        cases = (
            (saved(), "producer-id", "chosen", 100.0, ""),
            (saved(), "producer-id", "chosen", 199.5, ""),
            (saved(), "producer-id", "chosen", 99.9, "the grant has not started"),
            (saved(), "producer-id", "chosen", 200.0, "the grant ended"),
            (saved(), "other-id", "chosen", 150.0, "the grant names another agent"),
            (saved(), "producer-id", "other", 150.0, "the grant does not name unit other"),
            (saved(), "producer-id", "", 150.0, "the grant does not name unit with no name"),
            (saved(revoked_at=120.0), "producer-id", "chosen", 150.0, "the grant was revoked"),
            (saved(counted, used=1), "producer-id", "chosen", 500.0, ""),
            (saved(counted, used=2), "producer-id", "chosen", 500.0, "the grant has no moves left"),
        )
        for grant, agent, unit, at, reason in cases:
            with self.subTest(agent=agent, unit=unit, at=at, reason=reason):
                self.assertEqual(approved_moves.grant_refusal(grant, agent, unit, at), reason)


class ApprovedMoveServiceTests(unittest.TestCase):
    def waiting(self, fixture: AdmissionFixture, unit: str, age: float,
                kind: placement.RunKind = placement.STANDARD_RUN) -> wire.AdmitRequest:
        request = fixture.request(since=fixture.clock.now() - age)
        request = replace(request, identity=replace(request.identity, unit=unit, run_kind=kind))
        self.assertIsInstance(fixture.server.handle_request(request)[0], wire.Wait)
        return request

    def test_a_move_puts_one_run_first_and_a_sibling_of_its_unit_keeps_its_arrival_order(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            sibling = self.waiting(fixture, "chosen", 30)
            other = self.waiting(fixture, "other", 20)
            moved = self.waiting(fixture, "chosen", 10)
            progress = fixture.approve_move(moved.owner.pid, unit="chosen")
            self.assertEqual([move.unit for move in progress.moves.values()], ["chosen"])
            self.assertEqual(fixture.queue_pids(), [moved.owner.pid, sibling.owner.pid, other.owner.pid])

    def test_a_move_puts_one_run_at_the_named_place_up_down_or_last_past_the_end(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            first, second, third, fourth, fifth = (self.waiting(fixture, "chosen", age).owner.pid
                                                   for age in (50, 40, 30, 20, 10))
            _ = fixture.approve_move(fifth, unit="chosen", to_place=3)
            self.assertEqual(fixture.queue_pids(), [first, second, fifth, third, fourth])
            _ = fixture.approve_move(first, unit="chosen", to_place=4)
            self.assertEqual(fixture.queue_pids(), [second, fifth, third, first, fourth])
            _ = fixture.approve_move(second, unit="chosen", to_place=99)
            self.assertEqual(fixture.queue_pids(), [fifth, third, first, fourth, second])
            self.assertEqual([(move.from_place, move.to_place) for move in fixture.server.moves.moves.values()],
                             [(5, 3), (1, 4), (1, 5)])

    def test_a_second_move_of_one_run_replaces_its_first_and_a_move_without_words_is_refused(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            first = self.waiting(fixture, "chosen", 20)
            second = self.waiting(fixture, "chosen", 10)
            _ = fixture.approve_move(second.owner.pid, words="nate: move it first")
            self.assertEqual(fixture.queue_pids(), [second.owner.pid, first.owner.pid])
            _ = fixture.approve_move(second.owner.pid, words="nate: back to place 2", to_place=2)
            _ = fixture.approve_move(first.owner.pid, words="")
            progress = fixture.server.moves
            self.assertEqual([refusal.reason for refusal in progress.refusals], ["the move has no words of nate"])
            self.assertEqual([(move.words, move.to_place) for move in progress.moves.values()],
                             [("nate: back to place 2", 2)])
            self.assertEqual(fixture.queue_pids(), [first.owner.pid, second.owner.pid])

    def test_a_move_stays_in_the_group_of_its_run(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            first, second = (self.waiting(fixture, "merge", age, placement.MERGE_TEST_RUN).owner.pid for age in (20, 10))
            third, fourth = (self.waiting(fixture, "chosen", age).owner.pid for age in (40, 30))
            self.assertEqual(fixture.queue_pids(), [first, second, third, fourth])
            # Place 1 belongs to the merge test runs, so the other run stops at the first place behind them.
            _ = fixture.approve_move(fourth, unit="chosen", to_place=1)
            self.assertEqual(fixture.queue_pids(), [first, second, fourth, third])
            _ = fixture.approve_move(first, unit="merge", to_place=4)
            self.assertEqual(fixture.queue_pids(), [second, first, fourth, third])
            self.assertEqual([(move.from_place, move.to_place) for move in fixture.server.moves.moves.values()],
                             [(4, 3), (1, 2)])

    def test_the_tests_of_a_merge_first_order_go_to_place_1_of_the_merge_tests_one_time(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            order = placement.MergeFirst("nate: merge this first", "work")
            standard = self.waiting(fixture, "other", 40).owner.pid
            merge = self.waiting(fixture, "merge", 30, placement.MERGE_TEST_RUN).owner.pid
            ordered = self.waiting(fixture, "merge", 10, placement.MergeTestRun(order))
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [ordered.owner.pid, merge, standard])
            _ = fixture.server.handle_request(ordered)
            _ = fixture.run_pass()
            actions = [action for _, action in approved_moves.pending_actions(fixture.state_dir, 0)]
            self.assertEqual([(action.words, action.actor, action.unit) for action in actions],
                             [(order.words, order.session, "merge")])
            row = next(waiting.row for waiting in fixture.server.waiters.values() if waiting.row["pid"] == ordered.owner.pid)
            self.assertEqual(actions[0].action, approved_moves.MoveRun(
                row.get("move_id", ""), 0, approved_moves.WordsApproval(), 1))
            self.assertEqual(row.get("run_kind"), placement.MERGE_TEST_RUN)

    def test_a_move_saved_during_a_restart_uses_the_place_numbers_of_the_waiting_runs(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            requests = [self.waiting(fixture, "chosen", age) for age in (30, 20, 10)]
            first, second, third = (request.owner.pid for request in requests)
            key = fixture.server.waiters[requests[2].episode].row.get("move_id", "")
            fixture.server.close()
            approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction("move-1",
                approved_moves.MoveRun(key, 3, approved_moves.WordsApproval(), 2), "chosen", "user", "",
                fixture.clock.now(), "nate: second"))
            fixture.restart()
            _ = fixture.server.run_pass()
            self.assertEqual([move.to_place for move in fixture.server.moves.moves.values()], [2])
            for request in requests:
                _ = fixture.server.handle_request(request)
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [first, third, second])

    def test_a_run_that_lost_its_start_keeps_the_head_and_an_applied_move_clears_the_refusal(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            lost = self.waiting(fixture, "chosen", 30)
            other = self.waiting(fixture, "chosen", 20)
            moved = self.waiting(fixture, "chosen", 10)
            fixture.server.lost_move_ids.add(fixture.server.waiters[lost.episode].row.get("move_id", ""))
            refused = fixture.approve_move(lost.owner.pid, unit="chosen", to_place=3)
            self.assertEqual([refusal.reason for refusal in refused.refusals],
                             ["the run lost its start and keeps its place at the head"])
            applied = fixture.approve_move(moved.owner.pid, unit="chosen")
            self.assertEqual(applied.refusals, ())
            self.assertEqual(fixture.queue_pids(), [lost.owner.pid, moved.owner.pid, other.owner.pid])

    def test_a_grant_in_force_approves_its_agents_move_until_its_end(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            now = fixture.clock.now()
            grant = approved_moves.GrantMoves("producer-id", ("chosen",), now + 10, now + 20,
                                              approved_moves.NoGrantCount())
            approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction(
                "grant-1", grant, "", "user", "", now, "nate: let the producer move chosen"))
            first = self.waiting(fixture, "other", 30)
            early = self.waiting(fixture, "chosen", 20)
            late = self.waiting(fixture, "chosen", 10)
            approval = approved_moves.GrantApproval("grant-1")

            def move(request: wire.AdmitRequest) -> approved_moves.MoveProgress:
                return fixture.approve_move(request.owner.pid, actor="producer-session", agent="producer-id",
                                            approval=approval, unit="chosen", words="")

            self.assertEqual([refusal.reason for refusal in move(early).refusals], ["the grant has not started"])
            fixture.clock.advance(10)
            applied = move(early).moves
            self.assertEqual([entry.words for entry in applied.values()], ["nate: let the producer move chosen"])
            fixture.clock.advance(10)
            self.assertEqual([refusal.reason for refusal in move(late).refusals],
                             ["the grant ended"])
            self.assertEqual(fixture.queue_pids(), [early.owner.pid, first.owner.pid, late.owner.pid])


if __name__ == "__main__":
    _ = unittest.main()
