"""Approved moves of one waiting run (List 408)."""
from __future__ import annotations

from dataclasses import replace
import unittest

from scripts.build_queue import admission_protocol as wire, person_actions
from scripts.build_queue.admission_test_support import AdmissionFixture

GRANT = person_actions.GrantMoves("producer-id", ("chosen",), 100.0, 200.0, person_actions.NoGrantCount())
NOT_REVOKED = person_actions.NotRevoked()


def saved(grant: person_actions.GrantMoves = GRANT, *, used: int = 0,
          revoked_at: float | person_actions.NotRevoked = NOT_REVOKED) -> person_actions.SavedGrant:
    return person_actions.SavedGrant(grant, "nate: let the producer move chosen", "user", 90.0, used, revoked_at)


class GrantRefusalTests(unittest.TestCase):
    def test_a_grant_names_each_reason_and_its_period_starts_inclusive_and_ends_exclusive(self) -> None:
        counted = replace(GRANT, end=person_actions.NoGrantEnd(), count=2)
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
                self.assertEqual(person_actions.grant_refusal(grant, agent, unit, at), reason)


class ApprovedMoveServiceTests(unittest.TestCase):
    def waiting(self, fixture: AdmissionFixture, unit: str, age: float) -> wire.AdmitRequest:
        request = fixture.request(since=fixture.clock.now() - age)
        request = replace(request, identity=replace(request.identity, unit=unit))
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

    def test_a_grant_in_force_approves_its_agents_move_until_its_end(self) -> None:
        with AdmissionFixture() as fixture:
            fixture.free(0)
            fixture.hold_starts()
            now = fixture.clock.now()
            grant = person_actions.GrantMoves("producer-id", ("chosen",), now + 10, now + 20,
                                              person_actions.NoGrantCount())
            person_actions.save_action(fixture.state_dir, person_actions.PersonAction(
                "grant-1", grant, "", "user", "", now, "nate: let the producer move chosen"))
            first = self.waiting(fixture, "other", 30)
            early = self.waiting(fixture, "chosen", 20)
            late = self.waiting(fixture, "chosen", 10)
            approval = person_actions.GrantApproval("grant-1")

            def move(request: wire.AdmitRequest) -> person_actions.MoveProgress:
                return fixture.approve_move(request.owner.pid, actor="producer-session", agent="producer-id",
                                            approval=approval, unit="chosen", words="")

            self.assertEqual([refusal.reason for refusal in move(early).refusals], ["the grant has not started"])
            fixture.clock.advance(10)
            applied = move(early).moves
            self.assertEqual([entry.words for entry in applied.values()], ["nate: let the producer move chosen"])
            fixture.clock.advance(10)
            self.assertEqual([refusal.reason for refusal in move(late).refusals],
                             ["the grant has not started", "the grant ended"])
            self.assertEqual(fixture.queue_pids(), [early.owner.pid, first.owner.pid, late.owner.pid])


if __name__ == "__main__":
    _ = unittest.main()
