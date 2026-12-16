"""List 2960: whole account moves in a made-up world, with the Dec 16 faults."""
from __future__ import annotations

import unittest

from scripts.accounts import accounts
from scripts.accounts.move_test_support import MoveWorld
from scripts.message import sessions


def dec16_world(world: MoveWorld, members: int) -> None:
    """The Dec 16 start: the units run on claude5, and claude5 reaches its weekly limit."""
    world.account("claude5", "five@example.invalid", weekly_left=0)
    world.account("claude1", "one@example.invalid", weekly_left=60)
    world.account("claude2", "two@example.invalid", weekly_left=50)
    world.groups(units="claude5", showrunners="claude2")
    for number in range(members):
        _ = world.session(f"unit{number}", "claude5")
    world.advance(60)
    world.limit("claude5")
    world.advance(30)


class MoveWorldTests(unittest.TestCase):
    def test_an_old_limit_line_does_not_move_the_units_again(self) -> None:
        # List 2951, Dec 16: an automatic move took the units off claude5 to claude1 at 13:10 +07.
        # At 13:13 +07 the watch read the old claude5 limit lines and moved the units again, to claude2.
        with MoveWorld() as world:
            dec16_world(world, 3)
            started = world.move_group("units", "claude1")
            self.assertEqual({unit.account for unit in world.sessions.values()}, {"claude1"}, started)
            world.advance(20)
            world.settle()
            world.advance(160)
            lines = world.watch()
            self.assertEqual({unit.account for unit in world.sessions.values()}, {"claude1"}, lines)
            self.assertEqual(accounts.group_label(accounts.group_accounts(), "units"), "claude1")

    def test_a_session_that_just_started_on_the_target_is_live(self) -> None:
        # List 2954 part A, Dec 16: a record that Claude has just written has no updatedAt.
        # The registry read refused it, so a moved session did not show as live on its target.
        with MoveWorld() as world:
            dec16_world(world, 15)
            _ = world.move_group("units", "claude1")
            live = {record["sessionId"] for record in sessions.live_sessions()}
            self.assertEqual(live, set(world.sessions))
            board = world.moves_list()
            self.assertIn("15 of 15 moved", board)
            self.assertNotIn("data-stop-move", board)

    def test_a_group_move_of_47_sessions_ends_with_all_moved(self) -> None:
        # Dec 16 13:10 +07: the automatic move of the 47 units off claude5.
        with MoveWorld() as world:
            dec16_world(world, 47)
            _ = world.move_group("units", "claude1")
            world.settle()
            self.assertEqual({unit.account for unit in world.sessions.values()}, {"claude1"})
            board = world.moves_list()
            self.assertIn("47 of 47 moved", board)
            self.assertNotIn("data-stop-move", board)

    def test_a_member_that_does_not_stop_ends_the_move_as_failed(self) -> None:
        # List 2954: the Moves list must show an ended move with its failed member and no Stop move button.
        with MoveWorld() as world:
            dec16_world(world, 15)
            next(iter(world.sessions.values())).stops = False
            _ = world.move_group("units", "claude1")
            world.settle()
            board = world.moves_list()
            self.assertIn("14 of 15 moved", board)
            self.assertNotIn("data-stop-move", board)


if __name__ == "__main__":
    _ = unittest.main()
