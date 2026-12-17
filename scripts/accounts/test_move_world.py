"""List 2960: whole account moves in a made-up world, with the Dec 16 faults."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import patch

from datetime import datetime

from scripts.accounts import accounts, moves
from scripts.accounts.move_test_support import MoveWorld
from scripts.message import sessions
from scripts.production import staff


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
    def assert_ended(self, world: MoveWorld, moved: int, members: int) -> moves.MoveProgress:
        """Assert from the move record that the batch ended with this many members moved."""
        progress, ended = world.move_record()
        self.assertIsInstance(ended, datetime)
        self.assertFalse(progress.active)
        self.assertEqual((progress.moved_count, len(progress.members)), (moved, members))
        self.assertNotIn("data-stop-move", world.moves_list())
        return progress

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
            _ = self.assert_ended(world, 15, 15)

    def test_automatic_group_moves_a_row_held_by_another_process_in_the_same_batch(self) -> None:
        code = """
import os, sys
from scripts.production import staff
os.environ["STAFF_FILE"] = input()
key = input()
sys.argv = ["scripts/maintenance/herdr_upkeep.py", "--work"]
with staff.slot_operation(key, "unit0"):
    print("held", flush=True)
    sys.stdin.readline()
print("released", flush=True)
"""
        with (subprocess.Popen([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as job,
              MoveWorld() as world):
            dec16_world(world, 2)
            first, second = world.sessions.values()
            released: list[str] = []
            publish = moves.write_move_progress
            send, receive = job.stdin, job.stdout
            assert send is not None and receive is not None
            print(staff.record_path(), first.session_id, sep="\n", file=send, flush=True)
            self.assertEqual(cast(str, receive.readline()).strip(), "held")

            def release_after_free_move(record: moves.TrackedMove) -> None:
                publish(record)
                before = record.progress
                if released or before.moved_count != 1:
                    return
                self.assertEqual((first.account, second.account), ("claude5", "claude1"))
                waiting = next(row.state for row in before.members if row.member.reference == first.session_id)
                assert isinstance(waiting, moves.MemberWaiting)
                self.assertEqual(waiting.holder, "the check of the session tabs")
                released.append(before.batch_id)
                print("release", file=send, flush=True)
                self.assertEqual(cast(str, receive.readline()).strip(), "released")

            with patch.object(moves, "write_move_progress", side_effect=release_after_free_move):
                _ = world.move_group("units", "claude1")
            progress = self.assert_ended(world, 2, 2)
            self.assertEqual(released, [progress.batch_id])
            held = next(row for row in progress.members if row.member.reference == first.session_id)
            self.assertEqual(held.waited_for, "the check of the session tabs")
            self.assertEqual((first.account, second.account), ("claude1", "claude1"))

    def test_a_group_move_of_47_sessions_ends_with_all_moved(self) -> None:
        # Dec 16 13:10 +07: the automatic move of the 47 units off claude5.
        with MoveWorld() as world:
            dec16_world(world, 47)
            _ = world.move_group("units", "claude1")
            world.settle()
            self.assertEqual({unit.account for unit in world.sessions.values()}, {"claude1"})
            _ = self.assert_ended(world, 47, 47)

    def test_a_member_that_does_not_stop_ends_the_move_as_failed(self) -> None:
        # List 2954: the move must end with its failed member, and the Moves list has no Stop move button.
        with MoveWorld() as world:
            dec16_world(world, 15)
            stuck = next(iter(world.sessions.values()))
            stuck.stops = False
            _ = world.move_group("units", "claude1")
            world.settle()
            progress = self.assert_ended(world, 14, 15)
            failed = {row.member.reference: row.state for row in progress.members
                      if not isinstance(row.state, moves.MemberMoved)}
            self.assertEqual(list(failed), [stuck.session_id])
            self.assertIsInstance(failed[stuck.session_id], moves.MemberMoveFailed)
            self.assertEqual(stuck.account, "claude5")

    def test_a_member_that_does_not_start_keeps_the_others_moved(self) -> None:
        # List 2959 isolates member failures: an error in one start ends that member only, and the others stay moved.
        with MoveWorld() as world:
            dec16_world(world, 15)
            broken = next(iter(world.sessions.values()))
            broken.starts = False
            _ = world.move_group("units", "claude1")
            world.settle()
            progress = self.assert_ended(world, 14, 15)
            failed = {row.member.reference: row.state for row in progress.members
                      if not isinstance(row.state, moves.MemberMoved)}
            self.assertEqual(list(failed), [broken.session_id])
            self.assertIsInstance(failed[broken.session_id], moves.MemberMoveFailed)
            self.assertNotIn(broken.session_id, {record["sessionId"] for record in sessions.live_sessions()})


if __name__ == "__main__":
    _ = unittest.main()
