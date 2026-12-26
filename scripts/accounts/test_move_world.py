"""List 2960: whole account moves in a made-up world, with the Dec 16 faults."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, ExitStack, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock
from typing import cast
from unittest.mock import Mock, patch
from uuid import uuid4

from datetime import datetime

from scripts.accounts import accounts, move_faults, moves, refusal_watch
from scripts.accounts.move_test_support import MoveWorld
from scripts.agents import inventory, pane_record, shutdown_record, stop_resume
from scripts.herdr import pane_launch
from scripts.message import sessions
from scripts.lib import unit_runs
from scripts.lib.fork_test_support import ForkChildren
from scripts.production import staff, worker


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

    def test_move_reuses_early_reads_and_reports_only_the_pass_still_active_at_exit(self) -> None:
        with MoveWorld() as world:
            dec16_world(world, 2)
            first, second = world.sessions.values()
            home = world.home / ".codex"
            (home / "sessions").mkdir(parents=True)
            runs = world.home / "runs"
            states: dict[str, Path] = {}
            transcripts: dict[str, Path] = {}
            for unit in (first, second):
                identity = staff.StaffId(str(uuid4()))
                world.workers.append(staff.StaffRow(identity, "worker", "impl", staff.ReportsTo(staff.StaffId(unit.session_id)),
                                                    current_session=identity, home=staff.SessionHome(home)))
                run = runs / unit.name
                run.mkdir(parents=True)
                dispatch = f"pass-{unit.name}"
                states[unit.name] = run / unit_runs.STATE_FILE
                _ = states[unit.name].write_text(json.dumps({"owner_staff_id": unit.session_id, "pass": {"impl": {
                    "instance_id": dispatch, "kind": "impl", "worker_id": identity, "status": "active",
                    "launcher_command": ["assign.sh", "impl"]}}}))
                transcripts[unit.name] = home / "sessions" / f"rollout-{identity}.jsonl"
                _ = transcripts[unit.name].write_text(json.dumps({"type": "event_msg", "payload": {
                    "type": "user_message", "message": f"End your final reply with DONE {dispatch}."}}) + "\n")

            ready = Event()
            readers: list[worker.MoveWorkerReads] = []
            running: list[bool] = []
            prepare = worker.MoveWorkerReads.prepare

            def finish_pass(reader: worker.MoveWorkerReads, parents: Iterable[staff.StaffId], record: staff.StaffSnapshot) -> None:
                prepare(reader, parents, record)
                readers.append(reader)
                running.append(first.running and second.running)
                path = states[first.name]
                _ = path.write_text(path.read_text().replace('"active"', '"completed"'))
                with transcripts[first.name].open("a") as stream:
                    _ = stream.write(json.dumps({"type": "event_msg", "payload": {
                        "type": "agent_message", "message": f"DONE pass-{first.name}"}}) + "\n")
                ready.set()

            def stop_after_read(pid: int, number: int) -> None:
                self.assertTrue(ready.wait(60), "The move did not complete the early reads.")
                world.signal(pid, number)

            unchanged = states[second.name].read_text()
            with (patch.dict(os.environ, {"ROSTER_RUN_ROOT": str(runs), "CODEX_HOME": str(home)}),
                  patch.object(worker.MoveWorkerReads, "prepare", new=finish_pass),
                  patch.object(stop_resume, "_signal_process", new=stop_after_read),
                  patch.object(json, "loads", wraps=json.loads) as parse):
                result = world.move_group("units", "claude1")
            self.assertEqual(running, [True], result)
            reader, = readers
            self.assertTrue(reader.finished)
            self.assertEqual(set(reader.receipts), {(transcripts[name], f"pass-{name}") for name in transcripts})
            self.assertTrue(all(isinstance(receipt, worker.DispatchSubmitted) for _, receipt in reader.receipts.values()))
            self.assertEqual(sum(item.args == (unchanged,) for item in parse.call_args_list), 1)
            self.assertNotIn(f"pass-{first.name}", world.openings[first.session_id])
            self.assertIn(f"busy dispatch pass-{second.name}", world.openings[second.session_id])
            _ = self.assert_ended(world, 2, 2)

    def scheduled_move(self, world: MoveWorld) -> None:
        batch = uuid4().hex
        startup = moves.HandMoveWait("units", "claude1", moves.MoveInitiator.AUTOMATIC, batch)
        with ExitStack() as scope:
            selection = accounts.set_group_account("units", "claude1", why="weekly limit", origin=accounts.AutoOrigin(),
                                                   move_id=batch, hand_wait=startup, keep_claim=scope)
            with patch.object(stop_resume, "_run_moves", side_effect=AssertionError("expected scheduled admission")):
                _ = accounts.move_sessions(tuple(world.sessions), "claude1", why="weekly limit", cause="auto",
                                           intent=moves.SelectedGroupMove("units", selection.move_id, batch))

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
                self.scheduled_move(world)
            progress = self.assert_ended(world, 2, 2)
            self.assertEqual(released, [progress.batch_id])
            held = next(row for row in progress.members if row.member.reference == first.session_id)
            self.assertEqual(held.waited_for, "the check of the session tabs")
            self.assertEqual((first.account, second.account), ("claude1", "claude1"))

    def assert_repeated_fault(self, world: MoveWorld, sender: Mock, names: tuple[str, ...], cause: str) -> None:
        sender.assert_called_once()
        fault, key = cast(tuple[move_faults.MoveFault, str], sender.call_args.args)
        self.assertEqual((fault.group, fault.sessions, fault.cause), ("units", names, cause))
        self.assertEqual(fault.action, "")
        world.advance(120)
        lines = world.watch()
        self.assertGreater(sender.call_count, 1, lines)
        self.assertEqual({call.args[1] for call in sender.call_args_list}, {key})

    def test_several_live_processes_send_one_move_fault(self) -> None:
        with MoveWorld() as world, patch.object(move_faults, "send", return_value=True) as sender:
            dec16_world(world, 2)
            first, second = world.sessions.values()
            live = [inventory.ListedSession(first.session_id, pid, "fixture", first.name, "unit",
                                            Path.home() / ".claude5", "", "", "") for pid in (first.pid, 998072)]
            with patch.object(inventory, "listing", return_value=live):
                self.scheduled_move(world)
                _ = self.assert_ended(world, 1, 2)
                self.assertEqual(second.account, "claude1")
                self.assert_repeated_fault(world, sender, (first.name,), "session has several live processes")

    def test_unreadable_move_records_send_one_move_fault_for_all_members(self) -> None:
        with MoveWorld() as world, patch.object(move_faults, "send", return_value=True) as sender:
            dec16_world(world, 2)
            with patch.object(pane_record, "read_strict", side_effect=ValueError("record unreadable")):
                self.scheduled_move(world)
                _ = self.assert_ended(world, 0, 2)
                sender.assert_called_once()
                scheduled = sender.call_args
                rows = tuple(replace(row, id=staff.StaffId(str(uuid4()))) for row in staff.snapshot().rows)
                sender.reset_mock()
                with (patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(rows)),
                      patch.object(accounts, "check_group_admission", side_effect=TimeoutError("check failed")),
                      redirect_stderr(io.StringIO()) as errors):
                    _ = accounts.move_sessions(tuple(row.id for row in rows), "claude1", why="weekly limit",
                                               staff_members=rows, intent=moves.SelectedGroupMove("units", uuid4().hex))
                self.assertIn("shutdown: could not report pending moves: check failed", errors.getvalue())
                self.assertEqual(sender.call_args, scheduled)
                self.assert_repeated_fault(world, sender, ("unit0", "unit1"), "record unreadable")

    def test_an_unreadable_pane_record_omits_a_member_another_move_owns(self) -> None:
        with MoveWorld() as world, patch.object(move_faults, "send", return_value=True) as sender:
            dec16_world(world, 2)
            first, second = world.sessions.values()
            claim = moves.LatestMoveRequest(uuid4().hex, "claude2", owner=moves.own_claim_owner())
            moves.write_latest_request(first.session_id, claim, name=first.name)
            moves.write_latest_request(second.session_id, replace(claim, request_id=uuid4().hex, owner=None), name=second.name)
            self.assertTrue(moves.move_holds_session(first.session_id))
            self.assertFalse(moves.move_holds_session(second.session_id))
            with patch.object(pane_record, "read_strict", side_effect=ValueError("record unreadable")):
                self.scheduled_move(world)
                sender.assert_called_once()
                self.assertEqual(cast(move_faults.MoveFault, sender.call_args.args[0]).sessions, (second.name,))
                sender.reset_mock()
                request = stop_resume.DetachedHandMoveRequest(claim.request_id, frozenset(), deadline=60)
                results = stop_resume.move_sessions([first.session_id], "claude2", why="move", request=request, user_command=True)
                self.assertEqual(results, [stop_resume.StopFailed(first.session_id, "record unreadable")])
            sender.assert_called_once()
            self.assertEqual(cast(move_faults.MoveFault, sender.call_args.args[0]).sessions, (first.name,))

    def test_a_replaced_selection_sends_no_move_fault_for_an_unreadable_record(self) -> None:
        with MoveWorld() as world, patch.object(move_faults, "send", return_value=True) as sender:
            dec16_world(world, 2)
            with patch.object(pane_record, "read_strict", side_effect=ValueError("record unreadable")):
                _ = accounts.move_sessions(tuple(world.sessions), "claude1", why="weekly limit", cause="auto",
                                           intent=moves.SelectedGroupMove("units", uuid4().hex, uuid4().hex))
            sender.assert_not_called()

    def test_closed_admission_alerts_only_the_member_that_failed_after_its_claim(self) -> None:
        with MoveWorld() as world, patch.object(move_faults, "send", return_value=True) as sender:
            dec16_world(world, 2)
            before, after = world.sessions.values()
            members = {row.session_id: stop_resume.ResolvedMoveMember(pane_launch.NativeLaunchReference(row.session_id), row.name)
                       for row in world.sessions.values()}
            intent = moves.SelectedGroupMove("units", uuid4().hex, uuid4().hex)
            batch = stop_resume.MoveBatch(members, intent, stop_resume.NewMoveRequest(), "claude1")
            batch.failed_before_claim[before.session_id] = before.session_id
            batch.results[before.session_id] = stop_resume.StopFailed(before.session_id, "record unreadable")
            batch.native_sessions[after.session_id] = after.session_id
            batch.results[after.session_id] = stop_resume.StopFailed(after.session_id, "stop failed")
            moves.write_latest_request(after.session_id, moves.LatestMoveRequest(batch.request_id, batch.target), name=after.name)
            with self.assertRaises(moves.GroupAdmissionClosed):
                accounts.check_group_admission(intent, batch.request_id)
            stop_resume._alert_pending_moves(batch, {})  # pyright: ignore[reportPrivateUsage]
            sender.assert_called_once()
            self.assertEqual(cast(move_faults.MoveFault, sender.call_args.args[0]).sessions, (after.name,))

    def test_scheduled_failures_before_and_after_a_wait_each_reach_the_move_faults_duty_once(self) -> None:
        with MoveWorld() as world, ExitStack() as holder:
            dec16_world(world, 2)
            first, second = world.sessions.values()
            _ = holder.enter_context(staff.slot_operation(second.session_id, second.name))
            errors = io.StringIO()
            delivered: dict[str, tuple[str, ...]] = {}

            def send(fault: move_faults.MoveFault, key: str) -> bool:
                self.assertNotIn(key, delivered)
                delivered[key] = fault.sessions
                return True

            def release(_deadline: float) -> bool:
                self.assertEqual(len(delivered), 1, errors.getvalue())
                self.assertEqual(next(iter(delivered.values())), (first.name,))
                holder.close()
                return True

            with (redirect_stderr(errors), patch.object(stop_resume, "_record_launches", side_effect=OSError("fixture failure")),
                  patch.object(move_faults, "send", side_effect=send) as sender,
                  patch.object(stop_resume, "_await_row_operation", side_effect=release) as pause):
                self.scheduled_move(world)
            pause.assert_called_once()
            _ = self.assert_ended(world, 0, 2)
            self.assertEqual(sender.call_count, 2)
            self.assertEqual(list(delivered.values()), [(first.name,), (second.name,)])

    def test_a_failed_alert_does_not_end_the_wait_and_the_final_alert_retries_it(self) -> None:
        for fault in (OSError("fixture alert error"), False):
            with self.subTest(fault=fault), MoveWorld() as world, ExitStack() as holder:
                dec16_world(world, 2)
                first, second = world.sessions.values()
                _ = holder.enter_context(staff.slot_operation(second.session_id, second.name))

                def release(_deadline: float) -> bool:
                    holder.close()
                    return True

                with (patch.object(stop_resume, "_record_launches", side_effect=[OSError("fixture failure"), None]),
                      patch.object(move_faults, "send", side_effect=[fault, True]) as sender,
                      patch.object(stop_resume, "_await_row_operation", side_effect=release) as pause):
                    self.scheduled_move(world)
                pause.assert_called_once()
                _ = self.assert_ended(world, 1, 2)
                self.assertEqual((first.account, second.account), ("claude5", "claude1"))
                self.assertEqual(sender.call_count, 2)
                self.assertEqual(sender.call_args_list[0], sender.call_args_list[1])
                self.assertEqual(cast(move_faults.MoveFault, sender.call_args.args[0]).sessions, (first.name,))

    def killed_move(self, world: MoveWorld, starts: int) -> None:
        """Run the scheduled move in a child process that dies before its next start, with no cleanup."""
        resume = cast(Mock, stop_resume._resume_move)  # pyright: ignore[reportPrivateUsage]
        start = cast(Callable[..., object], resume.side_effect)
        done = 0
        # The mover starts its members in several threads.
        turn = Lock()

        def start_or_die(*arguments: object, **options: object) -> object:
            nonlocal done
            with turn:
                if done == starts:
                    os._exit(9)
                done += 1
                return start(*arguments, **options)

        def move() -> int:
            # A real mover is a new process: it reads its own claim owner, not the one that the test process kept.
            stop_resume._own_claim_owner.cache_clear()  # pyright: ignore[reportPrivateUsage]
            resume.side_effect = start_or_die
            self.scheduled_move(world)
            return 0

        with ForkChildren() as children:
            ended = children.start(move).result()
        self.assertEqual(ended.returncode, 9, ended.stderr)
        world.read_processes("claude1")

    def test_a_session_that_stays_down_after_the_move_program_dies_reaches_the_move_faults_duty(self) -> None:
        for starts in (0, 1):
            with self.subTest(starts=starts), MoveWorld() as world:
                dec16_world(world, 3)
                with patch.object(move_faults, "send", return_value=True) as sender:
                    self.killed_move(world, starts)
                    sender.assert_not_called()
                    down = tuple(sorted(session.name for session in world.sessions.values() if not session.running))
                    self.assertTrue(down)
                    # A session can wait for its stop signal at that moment, and then it still runs.
                    self.assertEqual(len(world.on("claude1")), starts)
                    world.advance(60)
                    world.settle()
                    lines = world.watch()
                    self.assertEqual(sender.call_count, 1, lines)
                    fault, key = cast(tuple[move_faults.MoveFault, str], sender.call_args.args)
                    self.assertEqual((fault.group, fault.accounts_to_leave, fault.next_account, fault.sessions),
                                     ("units", ("claude5",), "claude1", down))
                    self.assertIn("stop_resume.py retry", fault.action)
                    # The next pass uses the same key, so the repeat window holds the message back.
                    _ = world.watch()
                    self.assertEqual(sender.call_args.args, (fault, key))
                    calls = sender.call_count
                    # The command of the alert starts the sessions, and the fault ends.
                    with redirect_stdout(io.StringIO()):
                        _ = stop_resume.main(["retry"])
                    self.assertTrue(all(session.running for session in world.sessions.values()))
                    world.settle()
                    _ = world.watch()
                    self.assertEqual(sender.call_count, calls)

    def test_a_session_that_may_stay_down_sends_no_alert_after_the_move_program_dies(self) -> None:
        with MoveWorld() as world, patch.object(move_faults, "send", return_value=True) as sender:
            dec16_world(world, 2)
            self.killed_move(world, 0)
            progress, _ = world.move_record()
            rows = staff.initial_snapshot().rows

            def staff_rows(change: Callable[[staff.StaffRow], staff.StaffRow]) -> AbstractContextManager[object]:
                return patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(tuple(map(change, rows))))

            quiet: dict[str, AbstractContextManager[object]] = {
                "paused": staff_rows(lambda row: replace(row, paused=staff.Paused("now", "user", "Fixture pause."))),
                "exited": staff_rows(lambda row: replace(row, exited=staff.Exited("now", "user", "Fixture exit."))),
                "worker with no task": staff_rows(lambda row: replace(row, kind="worker")),
                "test session": staff_rows(lambda row: replace(row, kind="test_unit")),
                "stopped by the user": patch.object(moves, "group_stop_request", return_value=moves.GroupStopRequest(
                    "claude5", "", progress.started, None)),
                "newer move request": patch.object(moves, "read_latest_request", return_value=moves.LatestMoveRequest(
                    str(uuid4()), "claude2")),
                "row held": patch.object(staff, "row_activity", return_value=staff.RowBusy()),
                "restart": patch.multiple(shutdown_record, active=Mock(return_value=True),
                                          read=Mock(return_value=[str(row.id) for row in rows])),
            }
            for name, condition in quiet.items():
                with self.subTest(name), condition:
                    self.assertEqual(refusal_watch.send_ended_move_faults(), [])
            sender.assert_not_called()
            self.assertEqual(len(refusal_watch.send_ended_move_faults()), 1)
            sender.assert_called_once()
            # An error in one row is a line of the pass, and the other row still gets its alert.
            # The move saves its request for the second session at an unknown time, so each session gets one here.
            with (patch.object(moves, "read_latest_request",
                               return_value=moves.LatestMoveRequest(progress.batch_id, "claude1")),
                  patch.object(sessions, "session_liveness",
                               side_effect=[staff.StaffRefused("fixture error"), sessions.SessionNotLive()])):
                lines = refusal_watch.send_ended_move_faults()
            self.assertIn("fixture error", lines[0])
            self.assertIn("alert 82 sent", lines[1])
            self.assertEqual(len(cast(move_faults.MoveFault, sender.call_args.args[0]).sessions), 1)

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
