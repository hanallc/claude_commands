"""Check landing priority, the stall clock, and the wait report with private state."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from collections.abc import Generator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import admission_service as service, head_stall, placement, step_estimator
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob
from scripts.build_queue.admission_records import GIB
from scripts.build_queue.admission_test_support import AdmissionFixture, only_admitted
from scripts.build_queue.queue_fixture import write_process
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.lib import conf
from scripts.lint import memory_admit as gate
from scripts.production import landing_waits, staff
from scripts.production.land_runs import NATEMERGE_STAFF_ID


class LandingMergeOrderTests(unittest.TestCase):
    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: AdmissionFixture
        self.config: Path
        self.merge_state: Path
        self.host_grant: wire.Admitted

    @override
    def setUp(self) -> None:
        _ = self.enterContext(self.landing_fixture())

    @contextmanager
    def landing_fixture(self, *, hold: bool = False) -> Generator[None]:
        with ExitStack() as scope:
            self.prepare_fixture(scope, hold=hold)
            yield

    def prepare_fixture(self, scope: ExitStack, *, hold: bool) -> None:
        self.fixture = scope.enter_context(AdmissionFixture())
        self.fixture.server.host = "natedev"
        self.config = self.fixture.root / "build_admission.conf"
        _ = self.config.write_text(self.config.read_text() + "\n[landing]\n"
            + "# one of: on, off\nlanding_merge_first=on\n# whole: 0..\nlanding_merge_max_passes=2\n"
            + "# whole: 1..\nhead_stall.times_tail_bytes=65536\n"
            + "# whole: 1..\nhead_stall_alert_minutes=30\n")
        if hold:
            _ = self.config.write_text(self.config.read_text()
                + f"# one of: on, off\n{gate.LANDING_WAIT_KEY}=on\n")
        self.merge_state = self.fixture.root / "merge-state"
        scope.enter_context(patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.merge_state), "VERIFY_PROC_ROOT": str(self.fixture.proc.path),
        }))
        members = staff.StaffSnapshot((
            staff.StaffRow(NATEMERGE_STAFF_ID, "producer", "natemerge", staff.StaffRoot(),
                           current_session=staff.StaffId("merge-session")),
            staff.StaffRow(staff.StaffId("gate"), "worker", "gate", staff.ReportsTo(NATEMERGE_STAFF_ID),
                           current_session=staff.StaffId("gate-session")),
            staff.StaffRow(staff.StaffId("trial"), "producer", "natemerge", staff.StaffRoot(),
                           current_session=staff.StaffId("trial-session")),
        ))
        _ = scope.enter_context(patch.object(staff, "local_snapshot", return_value=members))
        self.host_grant = self.fixture.occupy_host()
        self.fixture.free(0)

    def land_record(self, pid: int, *, start: str = "10", session: str = "gate-session") -> None:
        directory = self.merge_state / "lands"
        directory.mkdir(parents=True, exist_ok=True)
        _ = self.fixture.fixture_owner(pid, "10")
        write_process(self.fixture.proc.path, pid, start="10")
        _ = (self.fixture.proc.path / str(pid) / "environ").write_bytes(f"CODEX_THREAD_ID={session}\0".encode())
        _ = (directory / f"{pid}.json").write_text(json.dumps({"pid": pid, "start": start, "commits": ["abc"]}))

    def request(self, pid: int, *, step: str = "nextest", parent: int = 1,
                session: str = "gate-session", need: int = 8 * GIB,
                repository: str = "fixture") -> wire.AdmitRequest:
        owner = self.fixture.fixture_owner(pid, str(pid))
        write_process(self.fixture.proc.path, pid, start=str(pid), parent=parent)
        request = self.fixture.request(owner=owner, step=step, need=need)
        assert isinstance(request.profile, records.StepProfile)
        job = StepJob("test-all") if step == "gate" else GATE_JOB_NOT_RECORDED
        return replace(request, profile=replace(request.profile, repo=repository),
                       identity=replace(request.identity, session_id=session, unit="fixture-unit", job=job))

    def submit(self, pid: int, *, step: str = "nextest", parent: int = 1,
               session: str = "gate-session", need: int = 8 * GIB,
               repository: str = "fixture", reported_landing: bool = False) -> wire.AdmitRequest:
        request = self.request(pid, step=step, parent=parent, session=session, need=need, repository=repository)
        if reported_landing:
            request = replace(request, identity=replace(request.identity, job=StepJob("test-landing"),
                                                       what="test landing"))
            cmdline = self.fixture.proc.path / str(pid) / "cmdline"
            _ = cmdline.write_bytes(b"python3\0gate.py\0--tests-only\0")
        if step == "gate":
            write_process(self.fixture.proc.path, os.getpid(), start="500", parent=pid)
            replies = self.fixture.connect(request).replies()
        else:
            replies = self.fixture.server.handle_request(request)
        self.assertIsInstance(replies[0], wire.Wait)
        return request

    def test_landing_requires_the_socket_peer_to_descend_from_the_owner(self) -> None:
        self.land_record(10)
        request = self.request(101, step="gate", parent=10)
        write_process(self.fixture.proc.path, os.getpid(), start="500", parent=10)
        replies = self.fixture.connect(request).replies()
        self.assertIsInstance(replies[0], wire.Wait)
        self.assertIsInstance(self.fixture.server.waiters[request.episode].landing, service.OrdinaryTest)

    def test_waiting_gate_loses_priority_when_the_land_record_disappears(self) -> None:
        with self.subTest(hold=False):
            self.check_missing_land(hold=False)
        with self.subTest(hold=True), self.landing_fixture(hold=True):
            self.check_missing_land(hold=True)

    def check_missing_land(self, *, hold: bool) -> None:
        self.land_record(10)
        ordinary = self.submit(100, repository="claude_commands")
        landing = self.submit(101, step="gate", parent=10, reported_landing=hold)
        if hold:
            reply = self.fixture.server.waiters[ordinary.episode].last_reply
            assert isinstance(reply, wire.Wait)
            self.assertEqual(reply.text, records.LANDING_WAIT_TEXT)
        (self.merge_state / "lands" / "10.json").unlink()
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertIn("episode-100", self.fixture.caller_reservations())
        self.assertNotIn("episode-101", self.fixture.caller_reservations())
        if hold:
            waiting = self.fixture.server.waiters[landing.episode]
            self.assertIsInstance(waiting.landing, service.OrdinaryTest)
            self.assertEqual(waiting.row.get("job"), StepJob("test-all"))
            self.assertNotIn("what", waiting.row)

    def test_oversized_landing_spends_no_pass_and_does_not_start_alone(self) -> None:
        self.land_record(10)
        _ = self.submit(100)
        _ = self.submit(101, step="gate", parent=10, need=61 * GIB)
        scenery, = self.fixture.server.reservations.values()
        assert isinstance(scenery.run, wire.RunIdentity)
        self.fixture.end_run(scenery.run)
        self.fixture.free(60 * GIB)
        self.fixture.release(self.host_grant)
        _ = self.fixture.run_pass()
        self.assertIn("episode-100", self.fixture.caller_reservations())
        self.assertNotIn("episode-101", self.fixture.caller_reservations())
        self.assertEqual(self.fixture.server.landing_first_places, {})
        self.assertEqual(self.fixture.server.landing_pass_counts, {})
        events = step_estimator.anonymous_history_rows(self.fixture.state_dir / "queue_times.jsonl")
        self.assertFalse(any(event["kind"] == "landing_pass" for event in events))

    def test_promotion_keeps_the_head_continuation_claim(self) -> None:
        self.fixture.free(60 * GIB)
        run = self.fixture.run_owner()
        first = only_admitted(self.fixture.server.handle_request(self.fixture.request(run=run, need=4 * GIB)))
        self.fixture.free(0)
        unit = replace(self.request(100), run=run)
        self.assertIsInstance(self.fixture.server.handle_request(unit)[0], wire.Wait)
        self.fixture.release(first)
        claim = self.fixture.server.slots[first.reservation]
        assert isinstance(claim, records.ContinuationSlot)
        self.assertEqual((claim.owner, claim.slot.bytes), ("100-100", 4 * GIB))
        self.fixture.clock.advance(0.25)
        self.land_record(10)
        landing = self.submit(101, step="gate", parent=10, need=4 * GIB)
        with self.fixture.loop_turn():
            self.fixture.allow_next_start()
            self.fixture.free(9 * GIB)
            self.fixture.server.slots[first.reservation] = claim
            result = self.fixture.run_pass()

        inputs, policy = self.fixture.server.last_inputs, self.fixture.server.last_policy
        assert isinstance(inputs, records.QueueInputs)
        assert isinstance(policy, records.AdmissionPolicy)
        room = gate.inputs_room(inputs, policy)
        assert isinstance(room, records.MemoryRoom)
        self.assertEqual(room.signed_room, 2 * GIB)
        self.assertNotIn(landing.episode, self.fixture.caller_reservations())
        self.assertEqual(self.fixture.queue_pids(), [100, 101])
        self.assertEqual(self.fixture.server.slots[first.reservation], claim)
        self.assertEqual(result.policy.returned_claims, frozenset())
        self.assertEqual(self.fixture.server.landing_pass_counts, {})

        with self.fixture.loop_turn():
            self.fixture.free(11 * GIB)
            result = self.fixture.run_pass()
        self.assertIn(landing.episode, self.fixture.caller_reservations())
        self.assertEqual(self.fixture.queue_pids(), [101, 100])
        self.assertEqual(self.fixture.server.slots[first.reservation], claim)
        self.assertEqual(result.policy.returned_claims, frozenset())

    def test_landing_at_head_keeps_normal_admission_for_shared_cargo_folder(self) -> None:
        self.check_landing_at_memory_head(include_token_waiter=False)

    def test_token_waiter_ahead_keeps_normal_admission_for_shared_cargo_folder(self) -> None:
        self.check_landing_at_memory_head(include_token_waiter=True)

    def check_landing_at_memory_head(self, *, include_token_waiter: bool) -> None:
        expected_order = [100, 101, 102]
        if include_token_waiter:
            self.fixture.free(60 * GIB)
            token_waiter = self.request(99)
            token_grant = only_admitted(self.fixture.server.handle_request(token_waiter))
            self.fixture.free(0)
            self.assertEqual(self.fixture.server.handle_request(
                wire.TokenWaitRequest("return-for-token", token_grant.reservation)), [wire.Ok()])
            self.fixture.allow_next_start()
            request = replace(token_waiter, episode="needs-token")
            self.assertIsInstance(self.fixture.server.handle_request(request)[0], wire.Wait)
            self.assertIsInstance(
                gate.waiter_state(self.fixture.server.waiters[request.episode].row), records.TokenWaitingWaiter)
            expected_order.insert(0, token_waiter.owner.pid)

        self.land_record(10)
        landing = self.submit(100, step="gate", parent=10)
        continuations = (self.submit(101, need=4 * GIB), self.submit(102, need=4 * GIB))
        folder = placement.CargoFolder(self.fixture.root / "shared-target")
        folders: dict[str, placement.CargoFolder] = {}
        now = self.fixture.clock.now()
        for request in continuations:
            owner = records.run_owner(request.owner.pid, request.owner.start_time)
            run = self.fixture.run_owner()
            slot = records.BetweenStepsSlot(LiveBuildRun(run.pid, run.start_time, now),
                f"previous-{owner}", 4 * GIB, now + 60, records.HoldPredatesStepFacts())
            self.fixture.server.slots[slot.reservation] = records.ContinuationSlot(slot, owner)
            folders[owner] = folder
        self.fixture.free(60 * GIB)

        def place_continuations(inputs: records.QueueInputs, _ordered: list[tuple[Path, records.RankedWaiter]],
                                _configuration: gate.UsableAdmissionConfiguration,
                                _keys: service.PlacementEvidenceKeys,
                                _cloud_grants: Mapping[str, list[service.WaitingAdmission]]
                                ) -> tuple[records.QueueInputs, set[str]]:
            return replace(inputs, cargo_folders=folders), set()

        with patch.object(self.fixture.server, "_placement_pass", new=place_continuations):
            result = self.fixture.run_pass()

        self.assertEqual(set(self.fixture.caller_reservations()), {landing.episode, continuations[0].episode})
        self.assertEqual(self.fixture.queue_pids(), expected_order)
        self.assertTrue(result.rows[expected_order.index(continuations[0].owner.pid)].decision.reused_slot)
        self.assertEqual(self.fixture.server.landing_pass_counts, {})

    def test_reconnect_preserves_the_pass_limit_for_the_same_arrival(self) -> None:
        unit = self.request(100)
        peer = self.fixture.connect(unit)
        self.assertIsInstance(peer.replies()[0], wire.Wait)
        for land, pid in ((10, 101), (11, 102)):
            self.land_record(land)
            _ = self.submit(pid, step="gate", parent=land)
            self.fixture.free(60 * GIB)
            _ = self.fixture.run_pass()
            gate_reservation = self.fixture.caller_reservations()[f"episode-{pid}"]
            self.assertNotIn(unit.episode, self.fixture.caller_reservations())
            self.fixture.free(0)
            _ = self.fixture.server.handle_request(wire.ReleaseRequest(
                f"release-{pid}", gate_reservation.reservation_id, 0))
            self.fixture.allow_next_start()
        peer.close()
        self.fixture.server.run_once(0)
        self.fixture.restart()
        reconnected = self.fixture.connect(replace(unit, episode="reconnected"))
        self.assertIsInstance(reconnected.replies()[0], wire.Wait)
        self.land_record(12)
        _ = self.submit(103, step="gate", parent=12)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertIn("reconnected", self.fixture.caller_reservations())
        self.assertNotIn("episode-103", self.fixture.caller_reservations())
        self.fixture.free(0)
        self.fixture.end_fixture_owner(100)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.server.landing_pass_counts, {})

    def test_report_discloses_older_sessions_are_not_counted(self) -> None:
        self.assertIn("The report excludes older sessions for unmarked landing tests.", gate.landing_wait_report(
            self.fixture.state_dir, self.fixture.clock.now()).splitlines())

    def test_landing_gate_passes_the_unit_step(self) -> None:
        self.land_record(10)
        _ = self.submit(100)
        _ = self.submit(101, step="gate", parent=10)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [101, 100])
        grant = self.fixture.server.reservations["episode-101"]
        self.assertNotIn("episode-100", self.fixture.server.reservations)
        _ = self.fixture.server.handle_request(wire.ReleaseRequest("gate-finished", grant.reservation_id, 0))
        events = step_estimator.anonymous_history_rows(self.fixture.state_dir / "queue_times.jsonl")
        self.assertEqual([(event["kind"], event["landing_merge"]) for event in events if event.get("pid") == 101],
                         [("admitted", True), ("ended", True)])

    def test_trial_requires_a_land_ancestor(self) -> None:
        self.land_record(10)
        _ = self.submit(100)
        _ = self.submit(101, step="gate")
        _ = self.submit(102, step="gate", parent=10)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [102, 100, 101])

    def test_land_record_requires_the_process_start_time(self) -> None:
        self.land_record(10, start="9")
        self.land_record(11)
        _ = self.submit(100)
        _ = self.submit(101, step="gate", parent=10)
        _ = self.submit(102, step="gate", parent=11)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [102, 100, 101])

    def test_landing_gate_requires_the_natemerge_staff_chain(self) -> None:
        self.land_record(10, session="trial-session")
        self.land_record(11)
        _ = self.submit(100)
        _ = self.submit(101, step="gate", parent=10)
        _ = self.submit(102, step="gate", parent=11)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [102, 100, 101])

    def test_one_request_per_land_record_gets_first_place(self) -> None:
        self.land_record(10)
        unit = self.submit(100)
        _ = self.submit(101, step="gate", parent=10)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [101, 100])
        self.fixture.free(0)
        self.fixture.end_fixture_owner(101)
        self.fixture.restart()
        self.fixture.allow_next_start()
        self.assertIsInstance(self.fixture.server.handle_request(unit)[0], wire.Wait)
        _ = self.submit(102, step="gate", parent=10)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [100, 102])
        self.assertIn(unit.episode, self.fixture.caller_reservations())

    def test_pass_limit_protects_the_waiter_after_two_different_lands(self) -> None:
        with self.subTest(hold=False):
            self.check_pass_limit()
        with self.subTest(hold=True), self.landing_fixture(hold=True):
            self.check_pass_limit(repository="claude_commands")
        with self.subTest(hold=True, starts_alone=True), self.landing_fixture(hold=True):
            self.check_pass_limit(repository="claude_commands", starts_alone=True)
        with self.subTest(hold=True, two_continuations=True), self.landing_fixture(hold=True):
            self.check_one_pass_left_for_two_continuations()

    def check_one_pass_left_for_two_continuations(self) -> None:
        _ = self.config.write_text(self.config.read_text().replace("landing_merge_max_passes=2",
                                                                  "landing_merge_max_passes=1"))
        ordinary = self.submit(100, repository="claude_commands")
        self.land_record(10)
        first = self.submit(101, step="gate", parent=10)
        self.land_record(11)
        second = self.submit(102, step="gate", parent=11)
        with self.fixture.loop_turn():
            for request in (first, second):
                owner = records.run_owner(request.owner.pid, request.owner.start_time)
                run = self.fixture.run_owner()
                now = self.fixture.clock.now()
                slot = records.BetweenStepsSlot(LiveBuildRun(run.pid, run.start_time, now),
                    f"previous-{owner}", 8 * GIB, now + 60, records.HoldPredatesStepFacts())
                self.fixture.server.slots[slot.reservation] = records.ContinuationSlot(slot, owner)
            self.fixture.free(60 * GIB)
            _ = self.fixture.run_pass()
            self.assertEqual(set(self.fixture.caller_reservations()), {first.episode})
            self.assertEqual([count.count for count in self.fixture.server.landing_pass_counts.values()], [1])
            self.fixture.allow_next_start()
            _ = self.fixture.run_pass()
            self.assertIn(ordinary.episode, self.fixture.caller_reservations())

    def check_pass_limit(self, *, repository: str = "fixture", starts_alone: bool = False) -> None:
        _ = self.submit(100, repository=repository)
        for land, gate_pid in ((10, 101), (11, 102)):
            if starts_alone:
                self.fixture.hold_starts()
            self.land_record(land)
            _ = self.submit(gate_pid, step="gate", parent=land, need=(61 if starts_alone else 8) * GIB)
            if starts_alone and land == 10:
                scenery, = self.fixture.server.reservations.values()
                assert isinstance(scenery.run, wire.RunIdentity)
                self.fixture.end_run(scenery.run)
                self.fixture.release(self.host_grant)
            self.fixture.free(60 * GIB)
            result = self.fixture.run_pass()
            if starts_alone:
                granted, = (row for row in result.rows if isinstance(row.admission, gate.ProposedAdmission))
                self.assertEqual(granted.owner, f"{gate_pid}-{gate_pid}")
                self.assertIsInstance(granted.decision.room.basis, records.StartsAlone)
            else:
                self.assertEqual(self.fixture.queue_pids(), [gate_pid, 100])
            self.fixture.free(0)
            if starts_alone:
                self.fixture.hold_starts()
            self.fixture.end_fixture_owner(gate_pid)
            self.fixture.allow_next_start()
        self.land_record(12)
        _ = self.submit(103, step="gate", parent=12)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [100, 103])
        self.assertIn("episode-100", self.fixture.caller_reservations())

    def test_live_switch_returns_to_the_normal_order(self) -> None:
        self.land_record(10)
        _ = self.submit(90)
        _ = self.submit(91, step="gate", parent=10)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [91, 90])
        self.fixture.free(0)
        self.fixture.end_fixture_owner(91)
        self.fixture.end_fixture_owner(90)
        self.fixture.allow_next_start()
        self.land_record(11)
        _ = self.submit(100)
        _ = self.submit(101, step="gate", parent=11)
        _ = self.config.write_text(self.config.read_text().replace("landing_merge_first=on", "landing_merge_first=off"))
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.assertEqual(self.fixture.queue_pids(), [100, 101])
        self.assertIn("episode-100", self.fixture.caller_reservations())

    def test_pass_restarts_the_quiet_clock(self) -> None:
        _ = self.submit(100)
        self.fixture.clock.advance(3600)
        _ = self.fixture.run_pass()
        paths = head_stall.StallPaths(self.fixture.state_dir, self.fixture.root / "head-stall.json")
        now = self.fixture.clock.now()
        self.assertIsInstance(head_stall.current_stall(paths, now), head_stall.HeadStall)
        times = self.fixture.state_dir / "queue_times.jsonl"
        last_positive_start = head_stall.last_admission(times, conf.read(self.config))
        self.land_record(10)
        _ = self.submit(101, step="gate", parent=10, need=0)
        self.assertIsInstance(head_stall.current_stall(paths, now), head_stall.HeadStall)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        self.fixture.free(0)
        self.fixture.end_fixture_owner(101)
        _ = self.fixture.run_pass()
        self.assertEqual(head_stall.last_admission(times, conf.read(self.config)), last_positive_start)
        events = tuple(step_estimator.anonymous_history_rows(times))
        self.assertEqual([event.get("need") for event in events
                          if event["kind"] == "admitted" and event.get("pid") == 101], [0])
        self.assertEqual([(event.get("pid"), event.get("passed_at")) for event in events
                          if event["kind"] == "landing_pass"], [(100, now)])
        self.assertEqual(self.fixture.queue_pids(), [100])
        self.assertEqual(head_stall.current_stall(paths, now), head_stall.NoStall())
        self.fixture.clock.advance(1800)
        _ = self.fixture.run_pass()
        self.assertIsInstance(head_stall.current_stall(paths, now + 1800), head_stall.HeadStall)

    def test_wait_report_splits_marked_landing_history_and_unit_steps(self) -> None:
        now = self.fixture.clock.now()
        for pid, step, wait, mark in (
                (100, "gate", 12, {"landing_merge": True}),
                (101, "gate", 16, {"landing_merge": True}),
                (102, "gate", 30, {}),
                (103, "gate", 10, {"landing_merge": False}),
                (104, "nextest", 20, {"landing_merge": False}),
                (105, "nextest", 4000, {"landing_merge": False})):
            gate.append_queue_time(self.fixture.state_dir, {
                "kind": "admitted", "event_id": f"admitted:{pid}", "pid": pid, "start_time": str(pid),
                "step": step, "repo": "fixture", "folder": str(self.fixture.root), "unit": "fixture-unit",
                "session_id": "gate-session", "session_name": "", "since": now - wait, "admitted_at": now,
                "reservation_id": str(pid), "need": GIB, "need_source": "measured",
                "is_head": True, "wait_seconds": wait, **mark,
            }, now)
        cutoff = now - 60
        for since in (str(cutoff), datetime.fromtimestamp(cutoff, UTC).isoformat()):
            with self.subTest(since=since), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(landing_waits.main(["--since", since]), 0)
                self.assertEqual(output.getvalue().splitlines(), [
                    "Group\tCount\tMedian (s)\tMax (s)",
                    "Landing tests\t2\t14.0\t16.0",
                    "Landing tests before (by session)\t1\t30.0\t30.0",
                    "Unit steps\t2\t15.0\t20.0",
                    "The report excludes older sessions for unmarked landing tests.",
                ])
