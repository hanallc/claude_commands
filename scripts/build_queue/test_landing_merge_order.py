"""Check landing marks and the wait report with private state."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import admission_service as service, placement, step_estimator
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, StepJob
from scripts.build_queue.admission_records import GIB
from scripts.build_queue.admission_test_support import AdmissionFixture, only_admitted
from scripts.build_queue.queue_fixture import write_process
from scripts.build_queue.scope_activity import LiveBuildRun
from scripts.lint import memory_admit as gate
from scripts.production import land_runs, landing_waits, staff

MERGE_ID = staff.StaffId("00000000-0000-4000-8000-0000000000e1")


class LandingMergeOrderTests(unittest.TestCase):
    @override
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixture: AdmissionFixture
        self.merge_state: Path

    @override
    def setUp(self) -> None:
        self.fixture = self.enterContext(AdmissionFixture())
        self.fixture.server.host = "natedev"
        self.merge_state = self.fixture.root / "merge-state"
        self.enterContext(patch.dict(os.environ, {
            "GATE_STATE_DIR": str(self.merge_state), "VERIFY_PROC_ROOT": str(self.fixture.proc.path),
        }))
        members = staff.StaffSnapshot((
            staff.StaffRow(MERGE_ID, "producer", "natemerge", staff.StaffRoot(),
                           current_session=staff.StaffId("merge-session")),
            staff.StaffRow(staff.StaffId("gate"), "worker", "gate", staff.ReportsTo(MERGE_ID),
                           current_session=staff.StaffId("gate-session")),
            staff.StaffRow(staff.StaffId("trial"), "producer", "natemerge", staff.StaffRoot(),
                           current_session=staff.StaffId("trial-session")),
        ))
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=members))
        _ = self.enterContext(patch.object(land_runs, "merge_staff_id", return_value=MERGE_ID))
        _ = self.fixture.occupy_host()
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
               repository: str = "fixture") -> wire.AdmitRequest:
        request = self.request(pid, step=step, parent=parent, session=session, need=need, repository=repository)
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

    def test_waiting_gate_loses_its_mark_when_the_land_record_disappears(self) -> None:
        self.land_record(10)
        landing = self.submit(101, step="gate", parent=10)
        self.assertIsInstance(self.fixture.server.waiters[landing.episode].landing, service.LandingTest)
        (self.merge_state / "lands/10.json").unlink()
        _ = self.fixture.run_pass()
        self.assertIsInstance(self.fixture.server.waiters[landing.episode].landing, service.OrdinaryTest)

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
                                _mac_busy_refusals: Mapping[str, float],
                                _cloud_grants: Mapping[str, list[service.WaitingAdmission]], slots_used: int
                                ) -> tuple[records.QueueInputs, set[str], int]:
            return replace(inputs, cargo_folders=folders), set(), slots_used

        with patch.object(self.fixture.server, "_placement_pass", new=place_continuations):
            result = self.fixture.run_pass()

        self.assertEqual(set(self.fixture.caller_reservations()), {landing.episode, continuations[0].episode})
        self.assertEqual(self.fixture.queue_pids(), expected_order)
        self.assertTrue(result.rows[expected_order.index(continuations[0].owner.pid)].decision.reused_slot)

    def test_report_discloses_older_sessions_are_not_counted(self) -> None:
        self.assertIn("The report excludes older sessions for unmarked pre-merge tests.", gate.landing_wait_report(
            self.fixture.state_dir, self.fixture.clock.now()).splitlines())

    def test_landing_gate_marks_admission_and_end(self) -> None:
        self.land_record(10)
        landing = self.submit(101, step="gate", parent=10)
        self.fixture.free(60 * GIB)
        _ = self.fixture.run_pass()
        grant = self.fixture.server.reservations[landing.episode]
        self.assertTrue(grant.landing_merge)
        _ = self.fixture.server.handle_request(wire.ReleaseRequest("gate-finished", grant.reservation_id, 0))
        events = step_estimator.anonymous_history_rows(self.fixture.state_dir / "queue_times.jsonl")
        self.assertEqual([(event["kind"], event["landing_merge"]) for event in events if event.get("pid") == 101],
                         [("admitted", True), ("ended", True)])

    def test_trial_requires_a_land_ancestor(self) -> None:
        self.land_record(10)
        ordinary = self.submit(101, step="gate", parent=1)
        landing = self.submit(102, step="gate", parent=10)
        self.assertIsInstance(self.fixture.server.waiters[ordinary.episode].landing, service.OrdinaryTest)
        self.assertIsInstance(self.fixture.server.waiters[landing.episode].landing, service.LandingTest)

    def test_land_record_requires_the_process_start_time(self) -> None:
        self.land_record(10, start="9")
        self.land_record(11)
        ordinary = self.submit(101, step="gate", parent=10)
        landing = self.submit(102, step="gate", parent=11)
        self.assertIsInstance(self.fixture.server.waiters[ordinary.episode].landing, service.OrdinaryTest)
        self.assertIsInstance(self.fixture.server.waiters[landing.episode].landing, service.LandingTest)

    def test_landing_gate_requires_the_natemerge_staff_chain(self) -> None:
        self.land_record(10, session="trial-session")
        self.land_record(11)
        ordinary = self.submit(101, step="gate", parent=10)
        landing = self.submit(102, step="gate", parent=11)
        self.assertIsInstance(self.fixture.server.waiters[ordinary.episode].landing, service.OrdinaryTest)
        self.assertIsInstance(self.fixture.server.waiters[landing.episode].landing, service.LandingTest)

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
                    "Pre-merge tests\t2\t14.0\t16.0",
                    "Pre-merge tests before (by session)\t1\t30.0\t30.0",
                    "Unit steps\t2\t15.0\t20.0",
                    "The report excludes older sessions for unmarked pre-merge tests.",
                ])
