"""Rules 13 and 20: a new run takes the place of the waiting runs it replaces or of its failed run (List 590)."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from typing import cast
import unittest
from unittest import mock

from scripts.build_queue import admission_client, admission_state, approved_moves, pending_replacement, queue_place
from scripts.build_queue import admission_protocol as wire, admission_records as records, admission_service as service
from scripts.build_queue import admission_wire as status_wire, placement, execution_identity, queue_snapshot
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, NotVerifyCall, StepJob, VerifyCall
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue.admission_test_support import AdmissionFixture, GIB, only_admitted
from scripts.build_targets.exempt_test_support import EXEMPT_LINE, EXEMPT_NAME, exempt_staff
from scripts.build_queue.placement_test_support import (PlacementFixture, adopt_assignment, assignment_for,
    consume_permission, local_candidate, placement_request, publish_candidate)
from scripts.lib import conf
from scripts.lib.run_number import NO_RUN_NUMBER, RunNumber
from scripts.mac_test import eligibility, offload
from scripts.mac_test.claim_state import WholeMacScope
from scripts.lint import memory_admit as gate
from scripts.lint.memory_test_support import write_pressure_reading

UNIT = "queue"
JOB = "test-affected"
REPLACED = wire.Refused(status_wire.REPLACED_REASON)
WITHDRAWN = wire.Refused(status_wire.WITHDRAWN_REASON)


def place_rules(fixture: AdmissionFixture, *, max_times: int = 1, minutes: int = 30, exempt: bool = False) -> None:
    """Write this test's own rule values into the private admission configuration."""
    path = fixture.root / "build_admission.conf"
    lines = [f"# whole: 0..\nreplace_after_fail.max_times={max_times}",
             f"# whole: 1..\nreplace_after_fail.time_limit_minutes={minutes}"]
    registry = fixture.root / "build_targets.conf"
    lanes = "\nlanes.natedev.other=99\n"
    if exempt:
        lanes += f"lanes.natedev.fixture=9\n{EXEMPT_LINE}"
    _ = registry.write_text(registry.read_text() + lanes)
    _ = path.write_text(path.read_text() + "\n".join(lines) + "\n")
    fixture.restart()


def run_number(run: wire.RunIdentity) -> RunNumber:
    """The number of this test run in the form of the start message."""
    return RunNumber(f"20261225T082204-{run.pid}-96dd")


def show_number(fixture: AdmissionFixture, run: wire.RunIdentity, number: RunNumber) -> None:
    """Put the process of the run in the command scope that has this number."""
    compact = number.text.replace("-", "")
    _ = (fixture.proc.path / str(run.pid) / "cgroup").write_text(
        f"0::/builds.slice/builds-detached.slice/builds-detached-{compact}.slice/detached-other-{number.text}.scope\n")


def unit_request(fixture: AdmissionFixture, run: wire.RunIdentity, *, unit: str = UNIT, repository: str = "fixture",
                 job: str = JOB, since: float | None = None, owner: wire.Owner | None = None,
                 step: str = "nextest", episode: str = "") -> wire.AdmitRequest:
    """A step of the unit; a verify job comes as verify.sh names it, and "" is a step with no job."""
    show_number(fixture, run, run_number(run))
    request = fixture.request(run=run, since=since, owner=owner, step=step, episode=episode)
    step_job = StepJob(job.removeprefix("verify-")) if job else GATE_JOB_NOT_RECORDED
    return replace(request, identity=replace(request.identity, unit=unit, job=step_job),
                   profile=replace(request.profile, repo=repository))


def replacing(request: wire.AdmitRequest, *runs: wire.RunIdentity) -> wire.AdmitRequest:
    """The same step with --replace of these runs."""
    return replace(request, identity=replace(request.identity, replaces=tuple(run_number(run) for run in runs)))


def unit_place(fixture: AdmissionFixture, run: wire.RunIdentity) -> status_wire.UnitPlace:
    place = fixture.server.run_places[records.run_owner(run.pid, run.start_time)]
    line = place.unit_place
    assert isinstance(line, status_wire.UnitPlace)
    return line


def run_since(fixture: AdmissionFixture, run: wire.RunIdentity) -> float:
    return fixture.server.run_places[records.run_owner(run.pid, run.start_time)].since


def wait_in_line(fixture: AdmissionFixture, request: wire.AdmitRequest) -> None:
    fixture.free(0)
    fixture.hold_starts()
    reply, = fixture.server.handle_request(request)
    assert isinstance(reply, wire.Wait), reply


def first_step(fixture: AdmissionFixture, request: wire.AdmitRequest, status: int) -> wire.Admitted:
    """Grant the step and release it with this status."""
    fixture.free(60 * GIB)
    fixture.allow_next_start()
    grant = only_admitted(fixture.server.handle_request(request))
    assert fixture.server.handle_request(wire.ReleaseRequest(f"release-{grant.reservation}",
                                                             grant.reservation, status)) == [wire.Ok()]
    return grant


def failed_run(fixture: AdmissionFixture, *, status: int = 1,
               job: str = JOB) -> tuple[wire.RunIdentity, wire.AdmitRequest]:
    """A run of the unit that fails at its first step and ends."""
    run = fixture.run_owner()
    request = unit_request(fixture, run, job=job)
    _ = first_step(fixture, request, status)
    fixture.end_run(run)
    return run, request


def run_steps(fixture: AdmissionFixture, run: wire.RunIdentity, *steps: tuple[str, int]) -> float:
    """Grant and release each step of one run in order, and give the arrival time of the run.

    verify.sh sends each step of a run with one owner and one arrival time.
    """
    owner, since = fixture.proc.spawn(), fixture.clock.now()
    for step, status in steps:
        _ = first_step(fixture, unit_request(fixture, run, owner=owner, since=since, step=step, episode=step), status)
        fixture.clock.advance(1)
    return since


def held(fixture: AdmissionFixture) -> tuple[records.HeldPlace, ...]:
    return fixture.server.held_places


class WaitingRunTests(unittest.TestCase):
    """Rule 13: a new run that replaces a waiting run of its unit takes its place."""

    def test_a_new_run_that_replaces_the_waiting_run_takes_its_arrival_and_the_waiting_run_gets_the_replaced_answer(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            fixture.free(0)
            fixture.hold_starts()
            old_run = fixture.run_owner()
            old = unit_request(fixture, old_run)
            peer = fixture.connect(old)
            self.assertIsInstance(peer.replies()[0], wire.Wait)
            fixture.clock.advance(10)
            new_run = fixture.run_owner()
            new = replacing(unit_request(fixture, new_run), old_run)
            self.assertIsInstance(fixture.server.handle_request(new)[0], wire.Wait)
            self.assertEqual(peer.replies(), [REPLACED])
            self.assertEqual(run_since(fixture, new_run), old.since)
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)
            self.assertEqual(unit_place(fixture, new_run).took_place, "waiting")
            self.assertEqual(fixture.queue_pids(), [new.owner.pid])
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            step, = reply.reading.view.waiting
            self.assertEqual(step.took_place, "waiting")

    def test_a_replaced_run_with_no_open_request_gets_the_replaced_answer_at_its_next_request(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, old_run))
            fixture.clock.advance(5)
            wait_in_line(fixture, replacing(unit_request(fixture, fixture.run_owner()), old_run))
            self.assertEqual(fixture.server.handle_request(unit_request(fixture, old_run)), [REPLACED])

    def test_the_replaced_mark_stays_after_a_reload(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, old_run))
            new_run = fixture.run_owner()
            wait_in_line(fixture, replacing(unit_request(fixture, new_run), old_run))
            fixture.restart()
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)
            self.assertEqual(fixture.server.handle_request(unit_request(fixture, old_run)), [REPLACED])

    def test_another_unit_another_repository_or_the_exempt_unit_replaces_no_run(self) -> None:
        cases = {"another unit": ("other", "fixture", UNIT), "another repository": (UNIT, "other", UNIT),
                 "exempt unit": (EXEMPT_NAME, "fixture", EXEMPT_NAME)}
        for name, (unit, repository, first_unit) in cases.items():
            with self.subTest(name), exempt_staff(), AdmissionFixture() as fixture:
                place_rules(fixture, exempt=True)
                old_run = fixture.run_owner()
                old = unit_request(fixture, old_run, unit=first_unit)
                wait_in_line(fixture, old)
                fixture.clock.advance(5)
                new_run = fixture.run_owner()
                new = unit_request(fixture, new_run, unit=unit, repository=repository)
                wait_in_line(fixture, new)
                self.assertEqual(run_since(fixture, new_run), new.since)
                self.assertIn(old.episode, fixture.server.waiters)
                line = fixture.server.run_places[records.run_owner(old_run.pid, old_run.start_time)].unit_place
                self.assertNotIsInstance(getattr(line, "replaced_by", None), wire.RunIdentity)

    def test_a_running_run_is_not_replaced(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            _ = only_admitted(fixture.server.handle_request(unit_request(fixture, old_run)))
            fixture.clock.advance(5)
            new_run = fixture.run_owner()
            new = unit_request(fixture, new_run)
            wait_in_line(fixture, new)
            self.assertEqual(run_since(fixture, new_run), new.since)
            self.assertIsInstance(unit_place(fixture, old_run).replaced_by, status_wire.NotReplaced)
            self.assertEqual(unit_place(fixture, old_run).reservations, 1)

    def test_a_replaced_run_makes_no_held_place_when_it_ends(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, old_run))
            wait_in_line(fixture, replacing(unit_request(fixture, fixture.run_owner()), old_run))
            fixture.end_run(old_run)
            self.assertFalse(held(fixture))


def mac_step(fixture: PlacementFixture, run: wire.RunIdentity) -> wire.PlacementRequest:
    """A Mac step of the unit's run."""
    show_number(fixture, run, run_number(run))
    request = placement_request(fixture)
    return replace(request, run=run, identity=replace(request.identity, unit=UNIT, job=StepJob(JOB)))


def start_on_mac(fixture: PlacementFixture, request: wire.PlacementRequest,
                 ) -> tuple[placement.PlacementAssignment, placement.ProviderClaimReference]:
    """Assign the step to the Mac and start it there."""
    _ = publish_candidate(fixture, request)
    assignment = assignment_for(fixture, request)
    claim = adopt_assignment(fixture, request, assignment)
    reply, = fixture.server.handle_request(consume_permission(f"consume-{request.episode}", assignment, claim))
    assert isinstance(reply, wire.FirstAuthorization), reply
    return assignment, claim


def finish_on_mac(fixture: PlacementFixture, request: wire.PlacementRequest, assignment: placement.PlacementAssignment,
                  claim: placement.ProviderClaimReference, status: int) -> None:
    """Report the result of the Mac step."""
    _ = publish_candidate(fixture, request)
    _ = fixture.server.handle_request(wire.ExecutionReport(f"completed-{request.episode}", assignment, claim,
        execution_identity.ExecutionNotStarted(), placement.AttemptCompleted(status), placement.DispatchPathSettled()))


class FailedFirstStepTests(unittest.TestCase):
    """Rule 20: a run that fails at its only step, or at a step before its tests, keeps its place for one new run."""

    def test_a_new_run_takes_the_arrival_of_a_failed_first_step(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            failed, request = failed_run(fixture)
            kept, = held(fixture)
            self.assertEqual((kept.unit, kept.repository, kept.job, kept.since, kept.replaces, kept.ended),
                             (UNIT, "fixture", JOB, request.since, 1, "failed"))
            self.assertEqual(kept.failed_run, records.run_owner(failed.pid, failed.start_time))
            self.assertEqual(kept.ends_at, kept.failed_at + 30 * 60)
            fixture.clock.advance(60)
            new_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, new_run))
            self.assertEqual(run_since(fixture, new_run), request.since)
            self.assertEqual(unit_place(fixture, new_run).replaces, 1)
            self.assertEqual(unit_place(fixture, new_run).took_place, "failed")
            self.assertFalse(held(fixture))

    def test_a_second_failure_loses_the_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _ = failed_run(fixture)
            fixture.clock.advance(60)
            second = fixture.run_owner()
            _ = first_step(fixture, unit_request(fixture, second), 1)
            fixture.end_run(second)
            self.assertFalse(held(fixture))
            fixture.clock.advance(60)
            third = fixture.run_owner()
            request = unit_request(fixture, third)
            wait_in_line(fixture, request)
            self.assertEqual(run_since(fixture, third), request.since)

    def test_a_fail_at_a_lint_step_after_a_passed_step_keeps_the_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            since = run_steps(fixture, run, ("mend", 0), ("clippy", 1))
            self.assertEqual(unit_place(fixture, run).reservations, 2)
            fixture.end_run(run)
            kept, = held(fixture)
            self.assertEqual((kept.since, kept.replaces, kept.ended), (since, 1, "failed"))
            fixture.clock.advance(60)
            new_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, new_run))
            self.assertEqual(run_since(fixture, new_run), since)
            self.assertEqual(unit_place(fixture, new_run).took_place, "failed")
            self.assertFalse(held(fixture))

    def test_a_fail_at_a_lint_step_after_a_test_step_started_keeps_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            _ = run_steps(fixture, run, ("mend", 0), ("nextest", 0), ("clippy", 1))
            fixture.end_run(run)
            self.assertFalse(held(fixture))

    def test_a_failed_test_step_after_passed_lint_steps_keeps_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            _ = run_steps(fixture, run, ("mend", 0), ("clippy", 0), ("nextest", 101))
            fixture.end_run(run)
            self.assertFalse(held(fixture))

    def test_a_lint_grant_given_back_with_a_failed_status_and_then_passed_keeps_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            owner, since = fixture.proc.spawn(), fixture.clock.now()
            _ = first_step(fixture, unit_request(fixture, run, owner=owner, since=since, step="mend", episode="mend"), 0)
            # The caller gives the clippy grant back before its command runs, then waits again for clippy.
            for episode, status in (("given-back", 1), ("ran", 0)):
                fixture.clock.advance(1)
                _ = first_step(fixture, unit_request(fixture, run, owner=owner, since=since, step="clippy",
                                                     episode=episode), status)
            fixture.end_run(run)
            self.assertFalse(held(fixture))

    def test_a_grant_given_back_before_its_step_runs_is_not_the_result_of_the_step(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            owner, since = fixture.proc.spawn(), fixture.clock.now()
            # The local hold check fails after the grant, so the caller gives the grant back with status 0.
            _ = first_step(fixture, unit_request(fixture, run, owner=owner, since=since, episode="given-back"), 0)
            fixture.clock.advance(1)
            _ = first_step(fixture, unit_request(fixture, run, owner=owner, since=since, episode="ran"), 101)
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            fixture.end_run(run)
            kept, = held(fixture)
            self.assertEqual((kept.since, kept.ended), (since, "failed"))

    def test_a_first_step_grant_handed_off_to_the_command_is_not_a_step(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            # copies.py holds the first grant while it prepares the copy, then hands it off with status 0.
            prepared = unit_request(fixture, run, episode="prepared")
            fixture.free(60 * GIB)
            fixture.allow_next_start()
            grant = only_admitted(fixture.server.handle_request(prepared))
            self.assertEqual(fixture.server.handle_request(wire.ReleaseRequest(
                "handed-off", grant.reservation, 0, "handed_off")), [wire.Ok()])
            self.assertEqual(unit_place(fixture, run).reservations, 0)
            fixture.clock.advance(1)
            # The command sends its first step with its own owner and arrival time.
            step = unit_request(fixture, run, owner=fixture.proc.spawn(), since=fixture.clock.now(), episode="step")
            _ = first_step(fixture, step, 101)
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            fixture.end_run(run)
            kept, = held(fixture)
            self.assertEqual((kept.since, kept.ended), (prepared.since, "failed"))

    def test_a_lint_grant_handed_off_with_a_failed_status_keeps_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            fixture.free(60 * GIB)
            fixture.allow_next_start()
            grant = only_admitted(fixture.server.handle_request(unit_request(fixture, run, step="clippy",
                                                                             episode="prepared")))
            self.assertEqual(fixture.server.handle_request(wire.ReleaseRequest(
                "handed-off", grant.reservation, 1, "handed_off")), [wire.Ok()])
            fixture.clock.advance(1)
            _ = run_steps(fixture, run, ("clippy", 0), ("nextest", 0))
            fixture.end_run(run)
            self.assertFalse(held(fixture))

    def test_a_mac_step_counts_as_a_step_and_its_speculative_copy_does_not(self) -> None:
        for copy in (False, True):
            with self.subTest(copy=copy), PlacementFixture() as fixture:
                place_rules(fixture)
                run = fixture.run_owner()
                request = mac_step(fixture, run)
                if copy:
                    # The local step of the run holds its grant while its Mac copy runs.
                    parent = unit_request(fixture, run)
                    fixture.free(60 * GIB)
                    fixture.allow_next_start()
                    _ = only_admitted(fixture.connect(parent).replies())
                    request = replace(request, purpose=placement.SpeculativeCopy(parent.episode, fixture.clock.now()))
                _ = start_on_mac(fixture, request)
                self.assertEqual(unit_place(fixture, run).reservations, 1)

    def test_a_step_that_moves_from_natedev_to_the_mac_counts_once_and_its_mac_failure_keeps_the_place(self) -> None:
        with PlacementFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            request = mac_step(fixture, run)
            # natedev gives its grant back before the step runs, and the same step goes to the Mac.
            local = unit_request(fixture, run, owner=wire.Owner(request.owner.pid, request.owner.start_time),
                                 since=request.since, step=request.profile.step, episode="local")
            _ = first_step(fixture, local, 0)
            assignment, claim = start_on_mac(fixture, request)
            self.assertEqual(unit_place(fixture, run).reservations, 1)
            finish_on_mac(fixture, request, assignment, claim, 101)
            fixture.end_run(run)
            kept, = held(fixture)
            self.assertEqual((kept.since, kept.ended), (request.since, "failed"))

    def test_a_passed_mac_copy_is_the_result_of_the_step_that_the_copy_watch_stops(self) -> None:
        for copy_first in (True, False):
            with self.subTest(copy_first=copy_first), PlacementFixture() as fixture:
                place_rules(fixture)
                run = fixture.run_owner()
                parent = unit_request(fixture, run)
                fixture.free(60 * GIB)
                fixture.allow_next_start()
                grant = only_admitted(fixture.connect(parent).replies())
                copy = replace(mac_step(fixture, run),
                               purpose=placement.SpeculativeCopy(parent.episode, fixture.clock.now()))
                assignment, claim = start_on_mac(fixture, copy)
                # The copy watch stops the local step when the copy passes, so the local status is not 0.
                stop_local = wire.ReleaseRequest("release-stopped", grant.reservation, 143)
                if not copy_first:
                    self.assertEqual(fixture.server.handle_request(stop_local), [wire.Ok()])
                finish_on_mac(fixture, copy, assignment, claim, 0)
                if copy_first:
                    self.assertEqual(fixture.server.handle_request(stop_local), [wire.Ok()])
                self.assertEqual(unit_place(fixture, run).reservations, 1)
                fixture.end_run(run)
                self.assertFalse(held(fixture))

    def test_a_red_mac_lint_step_after_a_passed_step_keeps_the_place(self) -> None:
        with PlacementFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            _ = first_step(fixture, unit_request(fixture, run, step="mend", episode="mend"), 0)
            request = mac_step(fixture, run)
            request = replace(request, profile=replace(request.profile, step="clippy"),
                              identity=replace(request.identity, step="clippy"))
            assignment, claim = start_on_mac(fixture, request)
            self.assertEqual(unit_place(fixture, run).reservations, 2)
            finish_on_mac(fixture, request, assignment, claim, 101)
            fixture.end_run(run)
            kept, = held(fixture)
            self.assertEqual(kept.ended, "failed")

    def test_a_run_that_ends_while_it_waits_keeps_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, run))
            fixture.end_run(run)
            self.assertFalse(held(fixture))

    def test_an_owner_that_dies_with_no_release_keeps_the_place_as_an_end_with_no_result(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            request = unit_request(fixture, run)
            _ = only_admitted(fixture.server.handle_request(request))
            fixture.end_owner(request.owner)
            fixture.end_run(run)
            kept, = held(fixture)
            self.assertEqual((kept.since, kept.replaces, kept.ended), (request.since, 1, "no_result"))
            new_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, new_run))
            self.assertEqual(run_since(fixture, new_run), request.since)
            self.assertEqual(unit_place(fixture, new_run).took_place, "failed")

    def test_a_waiting_run_takes_the_older_arrival_when_another_run_fails(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            failing = fixture.run_owner()
            first = unit_request(fixture, failing)
            grant = only_admitted(fixture.server.handle_request(first))
            fixture.clock.advance(10)
            waiting = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, waiting))
            self.assertEqual(fixture.server.handle_request(
                wire.ReleaseRequest("release-failing", grant.reservation, 1)), [wire.Ok()])
            fixture.end_run(failing)
            self.assertFalse(held(fixture))
            self.assertEqual(run_since(fixture, waiting), first.since)
            self.assertEqual(unit_place(fixture, waiting).took_place, "failed")

    def test_an_old_state_with_no_new_fields_reads(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, run))
            # List 590: the failing run replaces the waiting run, so it does not wait behind it.
            failing = fixture.run_owner()
            _ = first_step(fixture, replacing(unit_request(fixture, failing), run), 1)
            fixture.end_run(failing)
            fixture.server.persist()
            path = fixture.state_dir / "state.json"
            saved = cast(dict[str, object], json.loads(path.read_text()))
            del saved["held_places"]
            for place in cast(dict[str, dict[str, object]], saved["run_places"]).values():
                del place["unit_place"]
            _ = path.write_text(json.dumps(saved))
            self.assertEqual(service.state_check(fixture.state_dir), 0)
            state = admission_state.read_state(fixture.state_dir)
            self.assertFalse(state.held_places)
            self.assertTrue(all(isinstance(place.unit_place, status_wire.OutsideUnitRules)
                                for place in state.run_places.values()))

    def test_a_saved_unit_place_with_no_test_or_failed_step_fields_reads(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, run))
            fixture.server.persist()
            path = fixture.state_dir / "state.json"
            saved = cast(dict[str, object], json.loads(path.read_text()))
            for place in cast(dict[str, dict[str, dict[str, object]]], saved["run_places"]).values():
                del place["unit_place"]["tests_started"], place["unit_place"]["failed_step"]
            _ = path.write_text(json.dumps(saved))
            self.assertEqual(service.state_check(fixture.state_dir), 0)
            line = admission_state.read_state(fixture.state_dir).run_places[records.run_owner(run.pid, run.start_time)].unit_place
            assert isinstance(line, status_wire.UnitPlace)
            self.assertEqual((line.tests_started, line.failed_step), (False, ""))

    def test_another_units_new_run_does_not_take_the_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _ = failed_run(fixture)
            other = fixture.run_owner()
            request = unit_request(fixture, other, unit="other")
            wait_in_line(fixture, request)
            self.assertEqual(run_since(fixture, other), request.since)
            self.assertEqual(len(held(fixture)), 1)

    def test_a_reload_keeps_the_held_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _, request = failed_run(fixture)
            kept = held(fixture)
            fixture.restart()
            self.assertEqual(held(fixture), kept)
            self.assertEqual(admission_state.read_state(fixture.state_dir).held_places, kept)
            new_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, new_run))
            self.assertEqual(run_since(fixture, new_run), request.since)

    def test_the_time_limit_ends_the_held_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture, minutes=30)
            _, request = failed_run(fixture)
            fixture.clock.advance(30 * 60 + 1)
            _ = fixture.run_pass()
            self.assertFalse(held(fixture))
            with (fixture.state_dir / "queue_times.jsonl").open("rb") as stream:
                ended = [row for row in gate.queue_times_backward(stream) if row.get("kind") == "held_place_ended"]
            self.assertEqual(len(ended), 1)
            self.assertEqual((ended[0]["unit"], ended[0]["job"], ended[0]["since"], ended[0]["ended"]),
                             (UNIT, JOB, request.since, "failed"))
            new_run = fixture.run_owner()
            later = unit_request(fixture, new_run)
            wait_in_line(fixture, later)
            self.assertEqual(run_since(fixture, new_run), later.since)

    def test_only_the_unit_can_withdraw_its_kept_place_once(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run, _ = failed_run(fixture)
            kept, = held(fixture)
            name = run_number(run).text
            self.assertEqual(kept.number, run_number(run))
            withdraw = wire.RunWithdrawRequest("own", run_number(run), UNIT)
            other = replace(withdraw, request_id="other", unit="other")
            self.assertEqual(fixture.server.handle_request(other),
                             [wire.Refused(f"run {name} is not a run of unit other in the line")])
            self.assertEqual(held(fixture), (kept,))
            self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
            self.assertFalse(held(fixture))
            self.assertEqual(admission_state.read_state(fixture.state_dir).held_places, ())
            self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
            self.assertIsInstance(fixture.server.handle_request(replace(withdraw, request_id="ended"))[0], wire.Refused)
            with (fixture.state_dir / "queue_times.jsonl").open("rb") as stream:
                ended = [row for row in gate.queue_times_backward(stream) if row.get("kind") == "held_place_ended"]
            self.assertEqual([(row["killed_by"], row["words"]) for row in ended],
                             [(UNIT, f"queue_place.py withdraw {name}")])

    def test_a_kept_place_and_a_waiting_run_with_one_number_leave_together(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            failed, _ = failed_run(fixture)
            waiting = fixture.run_owner()
            step = unit_request(fixture, waiting, repository="other")
            show_number(fixture, waiting, run_number(failed))
            wait_in_line(fixture, step)
            self.assertEqual(len(held(fixture)), 1)
            withdraw = wire.RunWithdrawRequest("both", run_number(failed), UNIT)
            self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
            self.assertEqual(admission_state.read_state(fixture.state_dir).held_places, ())
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [])

    def test_a_kill_ends_the_kept_place_and_records_who_ended_it(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _ = failed_run(fixture)
            kept, = held(fixture)
            no_words = wire.KeptPlaceEndRequest("kill-0", records.kept_id(kept), "nate", " ")
            self.assertEqual(fixture.server.handle_request(no_words),
                             [wire.Refused("an actor and words are required; the kept place stays")])
            self.assertEqual(held(fixture), (kept,))
            kill = wire.KeptPlaceEndRequest("kill-1", records.kept_id(kept), "nate", "Kill on the Builds page")
            self.assertEqual(fixture.server.handle_request(kill), [wire.Ok()])
            self.assertFalse(held(fixture))
            self.assertEqual(admission_state.read_state(fixture.state_dir).held_places, ())
            with (fixture.state_dir / "queue_times.jsonl").open("rb") as stream:
                ended = [row for row in gate.queue_times_backward(stream) if row.get("kind") == "held_place_ended"]
            self.assertEqual([(row["unit"], row["killed_by"], row["words"]) for row in ended],
                             [(UNIT, "nate", "Kill on the Builds page")])
            self.assertEqual(fixture.server.handle_request(kill), [wire.Ok()])
            self.assertEqual(fixture.server.handle_request(replace(kill, request_id="kill-2")),
                             [wire.Refused("the kept place is gone")])
            new_run = fixture.run_owner()
            later = unit_request(fixture, new_run)
            wait_in_line(fixture, later)
            self.assertEqual(run_since(fixture, new_run), later.since)

    def test_a_hold_tool_that_ends_a_first_step_keeps_the_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _, request = failed_run(fixture, status=143)
            kept, = held(fixture)
            self.assertEqual((kept.since, kept.ended), (request.since, "failed"))

    def test_a_held_place_keeps_both_named_machines_and_the_new_run_stands_in_both_lines(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            machines = ("natedev", "mini")
            failing = fixture.run_owner()
            failing_request = self.placement(fixture, failing, machines)
            fixture.free(60 * GIB)
            fixture.allow_next_start()
            # The first step holds its grant while the run also asks for placement on both machines.
            grant = only_admitted(fixture.server.handle_request(unit_request(fixture, failing)))
            fixture.free(0)
            fixture.hold_starts()
            _ = fixture.server.handle_request(failing_request)
            _ = fixture.run_pass()
            self.assertLessEqual(set(machines), set(unit_place(fixture, failing).machines))
            self.assertEqual(fixture.server.handle_request(
                wire.ReleaseRequest("release-failing", grant.reservation, 1)), [wire.Ok()])
            fixture.end_run(failing)
            kept, = held(fixture)
            self.assertLessEqual(set(machines), set(kept.machines))
            fixture.clock.advance(60)
            new_run = fixture.run_owner()
            new = self.placement(fixture, new_run, machines)
            _ = fixture.server.handle_request(new)
            _ = fixture.run_pass()
            self.assertEqual(run_since(fixture, new_run), failing_request.since)
            self.assertLessEqual(set(machines), set(unit_place(fixture, new_run).machines))
            reply, = fixture.server.handle_request(wire.ViewRequest())
            assert isinstance(reply, wire.ViewReply)
            row, = (row for _, row in reply.reading.ordered if row["pid"] == new.owner.pid)
            assert "order_since" in row
            self.assertEqual(row["order_since"], failing_request.since)

    @staticmethod
    def placement(fixture: AdmissionFixture, run: wire.RunIdentity, machines: tuple[str, ...]) -> wire.PlacementRequest:
        local = unit_request(fixture, run)
        destinations = (placement.PlacementDestination("local", machines[0], fixture.server.host, WholeMacScope()),
                        placement.PlacementDestination("mac", machines[1], machines[1], WholeMacScope()))
        constraints = placement.PlacementConstraints(execution_identity.SourceKeyKnown("private-source"),
            local.argv, "fixture", "fixture", OwningSession("caller"),
            tuple(placement.PlacementCandidate(destination) for destination in destinations))
        return wire.PlacementRequest(local.episode,
            placement.SubmittingOwner(fixture.server.host, local.owner.pid, local.owner.start_time), local.since,
            local.profile, constraints, identity=local.identity, run=run,
            local=wire.LocalAdmissionContext(local.argv, local.cwd, local.sidecar, local.call, local.test_width,
                                             local.fresh_test), code_version=local.code_version)


class BothSourcesTests(unittest.TestCase):
    def test_a_new_run_takes_the_older_of_a_held_place_and_a_waiting_run_and_both_end(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            held_since = fixture.clock.now()
            fixture.clock.advance(10)
            waiting_run = fixture.run_owner()
            waiting = unit_request(fixture, waiting_run)
            wait_in_line(fixture, waiting)
            # The service never makes both at once; the test writes the held place beside the waiting run.
            fixture.server.held_places = (records.HeldPlace(UNIT, "fixture", JOB, held_since, held_since,
                held_since + 1800, "1-2", ("natedev",), 1, "failed"),)
            fixture.clock.advance(10)
            new_run = fixture.run_owner()
            wait_in_line(fixture, replacing(unit_request(fixture, new_run), waiting_run))
            self.assertEqual(run_since(fixture, new_run), min(held_since, waiting.since))
            self.assertFalse(held(fixture))
            self.assertEqual(unit_place(fixture, waiting_run).replaced_by, new_run)
            self.assertEqual(unit_place(fixture, new_run).took_place, "failed")

    def test_an_older_service_reads_a_run_place_with_the_new_fields(self) -> None:
        @dataclass(frozen=True)
        class RunPlace:
            run: wire.RunIdentity
            since: float
            first_owner: wire.Owner
            unit: str = ""

        place = wire.RunPlace(wire.RunIdentity(1, "2"), 3.0, wire.Owner(1, "2"), UNIT,
                              unit_place=status_wire.UnitPlace("fixture", JOB, ("natedev",), reservations=2,
                                  first_step="step", first_status=0, tests_started=True, failed_step="lint",
                                  replaces=1))
        older = wire.parse_record(wire.encode_record(place), RunPlace)
        self.assertEqual((older.run, older.since, older.unit), (place.run, place.since, UNIT))
        self.assertEqual(wire.parse_record(wire.encode_record(place), wire.RunPlace), place)


class KeptPlaceMoveTests(unittest.TestCase):
    """List 835: a kept place moves like a waiting step, and the next run of its unit takes the moved place."""

    def test_a_moved_kept_place_keeps_its_new_place_for_the_next_run(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _, failed = failed_run(fixture)
            kept, = held(fixture)
            self.assertEqual((kept.session_id, kept.folder), (failed.identity.session_id, failed.identity.folder))
            kept_id = records.kept_id(kept)
            fixture.clock.advance(60)
            fixture.free(0)
            fixture.hold_starts()
            waiting = [fixture.request(since=fixture.clock.now() - age) for age in (20, 10)]
            for request in waiting:
                reply, = fixture.server.handle_request(request)
                self.assertIsInstance(reply, wire.Wait)
            first, second = (fixture.server.waiters[request.episode].row.get("move_id", "") for request in waiting)
            _ = fixture.run_pass()
            line = queue_line(fixture)
            self.assertEqual(queue_ids(line), [kept_id, first, second])
            moved, = fixture.server.handle_request(wire.QueueMoveRequest(
                "move-kept", kept_id, line.revision, wire.QueueDrop(second, "after")))
            assert isinstance(moved, wire.QueueMoved), moved
            self.assertEqual((queue_ids(moved.line), moved.old_place, moved.new_place), ([first, second, kept_id], 1, 3))
            _ = fixture.run_pass()
            self.assertEqual(queue_ids(queue_line(fixture)), [first, second, kept_id])
            reading = queue_snapshot.read_view_snapshot(fixture.state_dir).reading
            self.assertEqual([place.position for place in reading.held_places], [3])
            for name, approval in (("move", approved_moves.WordsApproval()),
                                   ("refuse", approved_moves.GrantApproval("missing"))):
                approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction(name,
                    approved_moves.MoveRun(kept_id, 3, approval, 3), UNIT, "actor", "", fixture.clock.now(), "keep third"))
            _ = fixture.run_pass()
            note = fixture.server.moves.moves[kept_id]
            self.assertEqual([item.step_key for item in fixture.server.moves.refusals], [kept_id])
            new_run = fixture.run_owner()
            new = unit_request(fixture, new_run)
            wait_in_line(fixture, new)
            _ = fixture.run_pass()
            self.assertFalse(held(fixture))
            self.assertEqual(run_since(fixture, new_run), failed.since)
            taker = fixture.server.waiters[new.episode].row.get("move_id", "")
            self.assertEqual(queue_ids(queue_line(fixture)), [first, second, taker])
            saved = admission_state.read_state(fixture.state_dir).moves
            self.assertEqual(saved.moves, {taker: note})
            self.assertEqual(saved.refusals, ())


def queue_line(fixture: AdmissionFixture) -> records.QueueMoveLine:
    reply, = fixture.server.handle_request(wire.ViewRequest())
    assert isinstance(reply, wire.ViewReply)
    line = reply.reading.view.move_line
    assert isinstance(line, records.QueueMoveLine)
    return line


def queue_ids(line: records.QueueMoveLine) -> list[str]:
    return [member.row_id for member in line.order()]


class JobKeyTests(unittest.TestCase):
    """The key has the job kind: the test jobs are one kind, and every other job is its own kind."""

    def replaces(self, old_job: str, new_job: str, *, named: bool) -> bool:
        """Start a waiting run with one job and a new run with the other; tell if the new run took the place."""
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            old = unit_request(fixture, old_run, job=old_job)
            wait_in_line(fixture, old)
            fixture.clock.advance(5)
            new_run = fixture.run_owner()
            new = unit_request(fixture, new_run, job=new_job)
            wait_in_line(fixture, replacing(new, old_run) if named else new)
            replaced = old.episode not in fixture.server.waiters
            self.assertEqual(run_since(fixture, new_run) == old.since, replaced)
            return replaced

    def test_each_test_job_that_replaces_takes_the_place_of_a_waiting_test_affected(self) -> None:
        for job in sorted(records.TEST_JOB_FAMILY):
            with self.subTest(job):
                self.assertTrue(self.replaces("test-affected", job, named=True))

    def test_a_replace_takes_the_place_of_any_job_and_no_job_takes_a_place_without_a_replace(self) -> None:
        jobs = (("verify-check", "verify-check"), ("verify-lint", "verify-lint"), ("verify-check", "verify-lint"),
                ("verify-doc", "verify-test"), ("test-all", "test-nightly"), ("integrate", "test-all"),
                ("test-affected", "test-affected"))
        for old_job, new_job in jobs:
            with self.subTest(old=old_job, new=new_job):
                self.assertTrue(self.replaces(old_job, new_job, named=True))
                self.assertFalse(self.replaces(old_job, new_job, named=False))

    def test_a_run_with_no_job_neither_takes_nor_gives_a_place(self) -> None:
        for old_job, new_job in (("", JOB), (JOB, "")):
            with self.subTest(old=old_job, new=new_job):
                self.assertFalse(self.replaces(old_job, new_job, named=False))
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            _ = first_step(fixture, unit_request(fixture, run, job=""), 1)
            place = fixture.server.run_places[records.run_owner(run.pid, run.start_time)]
            self.assertIsInstance(place.unit_place, status_wire.OutsideUnitRules)
            fixture.end_run(run)
            self.assertFalse(held(fixture))

    def test_a_held_place_goes_only_to_a_new_run_of_the_same_job_kind(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _, request = failed_run(fixture, job="test-affected")
            fixture.clock.advance(60)
            lint_run = fixture.run_owner()
            lint = unit_request(fixture, lint_run, job="verify-lint")
            wait_in_line(fixture, lint)
            self.assertEqual(run_since(fixture, lint_run), lint.since)
            self.assertEqual(len(held(fixture)), 1)
            test_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, test_run, job="test-all"))
            self.assertEqual(run_since(fixture, test_run), request.since)
            self.assertFalse(held(fixture))

    def test_a_pre_merge_test_and_a_test_run_take_each_other_held_place(self) -> None:
        for old_job, new_job in (("test-all", "pre-merge-test"), ("pre-merge-test", "test-affected")):
            with self.subTest(old=old_job, new=new_job), AdmissionFixture() as fixture:
                place_rules(fixture)
                _, request = failed_run(fixture, job=old_job)
                fixture.clock.advance(60)
                run = fixture.run_owner()
                wait_in_line(fixture, unit_request(fixture, run, job=new_job))
                self.assertEqual(run_since(fixture, run), request.since)
                self.assertFalse(held(fixture))

    def test_the_job_name_reads_the_step_job_then_the_verify_call(self) -> None:
        cases = {(StepJob("test-all"), NotVerifyCall()): "test-all",
                 (StepJob("lint"), NotVerifyCall()): "verify-lint",
                 (GATE_JOB_NOT_RECORDED, VerifyCall("test", "call", 1, 3)): "verify-test",
                 (GATE_JOB_NOT_RECORDED, NotVerifyCall()): ""}
        for (job, verify), name in cases.items():
            with self.subTest(name):
                self.assertEqual(records.run_job_name(job, verify), name)
        self.assertEqual({records.place_kind(job) for job in records.TEST_JOB_FAMILY}, {"test"})
        self.assertEqual(records.place_kind("verify-lint"), "verify-lint")


class ReplaceTests(unittest.TestCase):
    """List 590: a unit can have more than one waiting run, and --replace combines them."""

    def test_a_new_run_with_no_replace_waits_beside_the_waiting_run_of_its_unit(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            old = unit_request(fixture, old_run)
            wait_in_line(fixture, old)
            fixture.clock.advance(10)
            new_run = fixture.run_owner()
            new = unit_request(fixture, new_run)
            wait_in_line(fixture, new)
            self.assertEqual(fixture.queue_pids(), [old.owner.pid, new.owner.pid])
            self.assertEqual(run_since(fixture, new_run), new.since)
            self.assertIsInstance(unit_place(fixture, old_run).replaced_by, status_wire.NotReplaced)
            self.assertEqual(unit_place(fixture, new_run).took_place, "")

    def test_a_replace_takes_the_earliest_place_of_the_runs_it_names_and_leaves_the_others(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            first_run, second_run, third_run = fixture.run_owner(), fixture.run_owner(), fixture.run_owner()
            first = unit_request(fixture, first_run)
            wait_in_line(fixture, first)
            fixture.clock.advance(10)
            second = unit_request(fixture, second_run, job="verify-lint")
            wait_in_line(fixture, second)
            fixture.clock.advance(10)
            third = unit_request(fixture, third_run)
            wait_in_line(fixture, third)
            fixture.clock.advance(10)
            new_run = fixture.run_owner()
            wait_in_line(fixture, replacing(unit_request(fixture, new_run), second_run, third_run))
            self.assertEqual(run_since(fixture, new_run), second.since)
            self.assertEqual(unit_place(fixture, second_run).replaced_by, new_run)
            self.assertEqual(unit_place(fixture, third_run).replaced_by, new_run)
            self.assertIsInstance(unit_place(fixture, first_run).replaced_by, status_wire.NotReplaced)
            self.assertEqual(run_since(fixture, first_run), first.since)

    def test_a_run_with_no_job_takes_the_place_that_its_replace_names_and_keeps_no_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run, new_run = fixture.run_owner(), fixture.run_owner()
            old = unit_request(fixture, old_run)
            wait_in_line(fixture, old)
            fixture.clock.advance(10)
            new = replacing(unit_request(fixture, new_run, job=""), old_run)
            wait_in_line(fixture, new)
            self.assertEqual(run_since(fixture, new_run), old.since)
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)
            self.assertEqual(fixture.server.handle_request(old), [REPLACED])
            fixture.end_run(old_run)
            # The service ignores the numbers of a run that has its place, also after the old run ended.
            wait_in_line(fixture, replacing(unit_request(fixture, new_run, job=""), old_run))
            self.assertEqual(run_since(fixture, new_run), old.since)
            _ = first_step(fixture, new, 1)
            fixture.end_run(new_run)
            self.assertFalse(held(fixture))

    def test_a_direct_mac_run_takes_the_place_that_its_replace_names_and_stays_off_this_machine(self) -> None:
        # The client pins the Mac. The live service reads the macos fact and selects only the Mac.
        for selection in (placement.PinnedHost("mac"), placement.MacOnlyHost()):
            with self.subTest(selection=selection), PlacementFixture() as fixture:
                old_run = fixture.run_owner()
                sent: list[wire.PlacementRequest] = []

                class Sent(Exception):
                    """The client sent its request."""

                def send(request: wire.PlacementRequest) -> None:
                    sent.append(request)
                    raise Sent

                start = records.process_start_time(os.getpid())
                assert start is not None
                owner = wire.Owner(os.getpid(), start)
                fixture.proc.register(owner)
                new_run = wire.RunIdentity(owner.pid, owner.start_time)
                mac = placement_request(fixture).constraints
                # The local candidate shows that the selection, not a short list, keeps the run off this machine.
                constraints = replace(mac, candidates=(*mac.candidates, local_candidate(fixture)),
                                      selection=selection)
                pending = pending_replacement.save(fixture.root / "pending.json",
                                                   pending_replacement.PendingReplacement(new_run, (run_number(old_run),)))
                unit = {records.BUILDLOG_UNIT: UNIT}
                settings = eligibility.read_config(conf.path("mac_test"))
                direct = offload.OffloadRequest(fixture.root, "hana", "call", offload.NO_RESULT_FILE, ("sample",),
                                                owner="verify", holder_session="fixture-session")
                with (mock.patch("scripts.build_targets.build_targets.fixed_placement_constraints", return_value=constraints),
                      mock.patch.object(admission_client, "request_placement", send)):
                    for environment in (unit, {**unit, **pending}):
                        with mock.patch.dict(os.environ, environment), self.assertRaises(Sent):
                            _ = offload.submit_direct_placement(direct, fixture.clock.now(), settings)
                plain, new = sent
                self.assertIsInstance(plain.local, wire.LocalAdmissionUnavailable)
                self.assertEqual(new.identity.replaces, (run_number(old_run),))
                # The private folder is no Git checkout, so the fixture names its repository.
                new = replace(new, profile=replace(new.profile, repo="fixture"))
                old = unit_request(fixture, old_run, since=fixture.clock.now() - 60)
                wait_in_line(fixture, old)
                _ = publish_candidate(fixture, new, placement.TemporaryExclusion("busy"))
                self.assertIsInstance(fixture.server.handle_request(new)[0], wire.PlacementWait)
                _ = fixture.run_pass()
                self.assertEqual(run_since(fixture, new_run), old.since)
                self.assertEqual(fixture.server.handle_request(old), [REPLACED])
                fixture.end_run(old_run)
                # Memory is free on this machine, but the run waits for the Mac.
                fixture.free(60 * GIB)
                _ = write_pressure_reading(fixture.readings.pressure_path)
                for _ in range(2):
                    fixture.clock.advance(10)
                    _ = publish_candidate(fixture, new, placement.TemporaryExclusion("busy"))
                    _ = fixture.run_pass()
                    self.assertIsInstance(fixture.server.handle_request(new)[0], wire.PlacementWait)
                    self.assertFalse(fixture.server.reservations)
                fixture.clock.advance(10)
                _ = publish_candidate(fixture, new)
                self.assertEqual(assignment_for(fixture, new).destination.target, "mac")

    def test_the_saved_request_of_a_waiting_cargo_step_keeps_its_numbers_and_takes_the_place(self) -> None:
        with PlacementFixture() as fixture:
            old_run, new_run = fixture.run_owner(), fixture.run_owner()
            pending = pending_replacement.save(fixture.root / "pending.json",
                                               pending_replacement.PendingReplacement(new_run, (run_number(old_run),)))
            mac = placement_request(fixture).constraints
            with (mock.patch.dict(os.environ, {records.BUILDLOG_UNIT: UNIT, **pending}),
                  mock.patch("scripts.build_targets.build_targets.fixed_placement_constraints",
                             return_value=replace(mac, candidates=(local_candidate(fixture),)))):
                step = admission_client.step_request(["cargo", "nextest", "run"], str(fixture.root), fixture.proc.spawn(),
                                                     fixture.clock.now(), "", "cargo-step")
                placed = queue_place.local_placement_request(step, fixture.root)
            # The private folder is no Git checkout, so the fixture names its repository.
            placed = replace(placed, profile=replace(placed.profile, repo="fixture"))
            files = queue_place.PlaceOnceFiles(fixture.root / "request", fixture.root / "assignment")
            _ = queue_place.placement_wait_command(files, placed, "the step left", "finish")
            # place-once reads the request from this file at each check.
            new = wire.parse_request(files.request.read_text())
            assert isinstance(new, wire.PlacementRequest)
            self.assertEqual(new.identity.replaces, (run_number(old_run),))
            self.assertEqual(records.run_job_name(new.identity.job, new.identity.verify), "")
            old = unit_request(fixture, old_run, since=fixture.clock.now() - 60)
            wait_in_line(fixture, old)
            for _ in range(2):
                self.assertIsInstance(fixture.server.handle_request(new)[0], wire.PlacementWait)
                self.assertEqual(run_since(fixture, new_run), old.since)
                self.assertEqual(fixture.server.handle_request(old), [REPLACED])
            # Each later check sends the same numbers, also after the old run ended.
            fixture.end_run(old_run)
            fixture.clock.advance(10)
            self.assertIsInstance(fixture.server.handle_request(new)[0], wire.PlacementWait)
            self.assertEqual(run_since(fixture, new_run), old.since)

    def test_a_replace_of_a_missing_running_or_foreign_run_is_refused_and_the_run_does_not_enter(self) -> None:
        cases = ("missing", "running", "another unit", "another repository")
        for case in cases:
            with self.subTest(case), AdmissionFixture() as fixture:
                place_rules(fixture)
                other_run = fixture.run_owner()
                other = unit_request(fixture, other_run, unit="other" if case == "another unit" else UNIT,
                                     repository="other" if case == "another repository" else "fixture")
                if case == "running":
                    _ = only_admitted(fixture.server.handle_request(other))
                elif case != "missing":
                    wait_in_line(fixture, other)
                pids = fixture.queue_pids()
                named = wire.RunIdentity(other_run.pid + 1000, "1") if case == "missing" else other_run
                new = replacing(unit_request(fixture, fixture.run_owner()), named)
                reply, = fixture.server.handle_request(new)
                assert isinstance(reply, wire.Refused), reply
                what = "a command that has a grant" if case == "running" else f"no waiting run of unit {UNIT} in fixture"
                self.assertEqual(reply.reason, f"--replace {run_number(named).text} names {what}; " +
                                 "this run did not enter the line")
                self.assertEqual(fixture.queue_pids(), pids)

    def test_two_waiting_runs_with_one_number_give_no_place_and_leave_together(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            first, second = fixture.run_owner(), fixture.run_owner()
            number = run_number(first)
            for run in (first, second):
                request = unit_request(fixture, run)
                show_number(fixture, run, number)
                wait_in_line(fixture, request)
            pids = fixture.queue_pids()
            self.assertEqual(fixture.server.handle_request(replacing(unit_request(fixture, fixture.run_owner()), first)),
                [wire.Refused(f"--replace {number.text} names more than one waiting run of unit {UNIT} in fixture; " +
                              "this run did not enter the line")])
            self.assertEqual(fixture.queue_pids(), pids)
            for run in (first, second):
                self.assertIsInstance(unit_place(fixture, run).replaced_by, status_wire.NotReplaced)
            self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("withdraw-both", number, UNIT)), [wire.Ok()])
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [])
            for run in (first, second):
                self.assertEqual(unit_place(fixture, run).replaced_by, run)

    def test_a_number_of_a_started_run_takes_no_waiting_run_of_the_same_command(self) -> None:
        for command, repository in (("replace", "fixture"), ("replace", "other"), ("withdraw", "fixture"), ("withdraw", "other")):
            with self.subTest(command=command, started_in=repository), AdmissionFixture() as fixture:
                place_rules(fixture)
                started, waiting, new_run = fixture.run_owner(), fixture.run_owner(), fixture.run_owner()
                number = run_number(started)
                fixture.free(60 * GIB)
                fixture.allow_next_start()
                _ = only_admitted(fixture.server.handle_request(unit_request(fixture, started, repository=repository)))
                request = unit_request(fixture, waiting)
                show_number(fixture, waiting, number)
                wait_in_line(fixture, request)
                owner = records.run_owner(waiting.pid, waiting.start_time)
                place = fixture.server.run_places[owner]
                new = unit_request(fixture, new_run)
                command_request, refusal = (
                    (replacing(new, started), f"--replace {number.text} names a command that has a grant; "
                                              + "this run did not enter the line") if command == "replace" else
                    (wire.RunWithdrawRequest("shared", number, UNIT),
                     f"run {number.text} works now or has ended; withdraw takes only a waiting run"))
                replies = fixture.server.handle_request(command_request)
                self.assertEqual(fixture.server.run_places[owner], place)
                self.assertEqual(replies, [wire.Refused(refusal)])
                self.assertEqual(fixture.queue_pids(), [request.owner.pid])

                # The hint does not offer the number that the service refuses.
                wait_in_line(fixture, unit_request(fixture, new_run, episode="hint"))
                viewed, = fixture.server.handle_request(wire.ViewRequest())
                assert isinstance(viewed, wire.ViewReply)
                lines = admission_client.team_runs_lines(viewed.reading.view, new_run, fixture.proc.path)
                self.assertEqual(lines[1], f"  Run {number.text}: {JOB}, place 1.")

                # An older client names one process, so the started run of the command does not count.
                self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("older", waiting, UNIT)), [wire.Ok()])

    def test_the_request_and_the_pending_file_of_an_older_client_name_a_run_by_its_process(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run, new_run, other = fixture.run_owner(), fixture.run_owner(), fixture.run_owner()
            old = unit_request(fixture, old_run)
            wait_in_line(fixture, old)
            wait_in_line(fixture, unit_request(fixture, other))
            file = fixture.root / "pending.json"
            environment = pending_replacement.save(file, pending_replacement.PendingReplacement(new_run, ()))
            saved = cast(dict[str, object], json.loads(file.read_text()))
            saved["replaces"] = [{"kind": "RunIdentity", "pid": old_run.pid, "start_time": old_run.start_time}]
            _ = file.write_text(json.dumps(saved))
            with mock.patch.dict(os.environ, environment):
                replaces = pending_replacement.runs_to_replace(new_run)
            self.assertEqual(replaces, (old_run,))
            fixture.clock.advance(10)
            new = unit_request(fixture, new_run)
            new = wire.parse_request(wire.encode_request(replace(new, identity=replace(new.identity, replaces=replaces))))
            assert isinstance(new, wire.AdmitRequest)
            wait_in_line(fixture, new)
            self.assertEqual(run_since(fixture, new_run), old.since)
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)
            withdraw = wire.parse_request(wire.encode_request(wire.RunWithdrawRequest("older", other, UNIT)))
            self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
            _ = fixture.run_pass()
            self.assertEqual(fixture.queue_pids(), [new.owner.pid])

    def test_a_waiting_run_from_a_state_with_no_numbers_gets_the_number_of_its_process(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            _ = failed_run(fixture, job="verify-lint")
            old_run = fixture.run_owner()
            old = unit_request(fixture, old_run)
            wait_in_line(fixture, old)
            fixture.server.persist()
            fixture.server.close()
            path = fixture.state_dir / "state.json"
            saved = cast(dict[str, object], json.loads(path.read_text()))
            for place in (*cast(dict[str, dict[str, object]], saved["run_places"]).values(),
                          *cast(list[dict[str, object]], saved["held_places"])):
                del place["number"]
            _ = path.write_text(json.dumps(saved))
            fixture.server = fixture.new_server()
            self.assertEqual([place.number for place in held(fixture)], [NO_RUN_NUMBER])
            self.assertEqual(fixture.server.run_places[records.run_owner(old_run.pid, old_run.start_time)].number,
                             run_number(old_run))
            wait_in_line(fixture, old)
            fixture.clock.advance(10)
            new_run = fixture.run_owner()
            wait_in_line(fixture, replacing(unit_request(fixture, new_run), old_run))
            self.assertEqual(run_since(fixture, new_run), old.since)
            self.assertEqual(unit_place(fixture, old_run).replaced_by, new_run)

    def test_a_replace_from_a_step_with_no_run_is_refused(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            old_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, old_run))
            request = replacing(replace(unit_request(fixture, old_run), run=wire.NO_RUN), old_run)
            request = replace(request, owner=fixture.proc.spawn(), episode="no-run")
            self.assertEqual(fixture.server.handle_request(request), [wire.Refused(
                "--replace needs a build run; this step names none, so it did not enter the line")])


    def test_two_replacements_in_one_pass_take_the_place_only_once(self) -> None:
        with PlacementFixture() as fixture:
            fixture.configure(min_pass_gap_seconds=0.25)
            shared, other = fixture.run_owner(), fixture.run_owner()
            for run in (shared, other):
                wait_in_line(fixture, unit_request(fixture, run))
            first, second = fixture.run_owner(), fixture.run_owner()
            one, two = mac_step(fixture, first), mac_step(fixture, second)
            one = replace(one, identity=replace(one.identity, replaces=(run_number(shared),)))
            two = replace(two, identity=replace(two.identity, replaces=(run_number(other), run_number(shared))))
            _ = fixture.run_pass()
            peers = [fixture.connect(request) for request in (one, two)]
            self.assertEqual(peers[0].replies(), [])
            self.assertEqual([item.request.episode for item in fixture.server.parked_placements],
                             [one.episode, two.episode])
            fixture.clock.advance(0.25)
            winner, = peers[0].replies()
            loser, = peers[1].replies()
            self.assertIsInstance(winner, wire.PlacementWait | wire.Assignment)
            self.assertEqual(loser, wire.Refused(f"--replace {run_number(shared).text} names no waiting run " +
                                                f"of unit {UNIT} in fixture; this run did not enter the line"))
            self.assertEqual(unit_place(fixture, shared).replaced_by, first)
            self.assertIsInstance(unit_place(fixture, other).replaced_by, status_wire.NotReplaced)
            self.assertNotIn(records.run_owner(second.pid, second.start_time), fixture.server.run_places)
            self.assertNotIn(two.episode, fixture.server.placement_requests)
            self.assertNotIn(two.episode, fixture.server.waiters)
            self.assertFalse(any(place.episode == two.episode for place in fixture.server.places.values()))
            following = mac_step(fixture, first)
            reply, = fixture.server.handle_request(replace(following, identity=one.identity))
            self.assertIsInstance(reply, wire.PlacementWait | wire.Assignment)

    def test_a_machine_step_that_replaces_a_missing_run_is_refused(self) -> None:
        with PlacementFixture() as fixture:
            request = mac_step(fixture, fixture.run_owner())
            assert isinstance(request.run, wire.RunIdentity)
            missing = run_number(wire.RunIdentity(request.run.pid + 1000, "1"))
            reply, = fixture.server.handle_request(replace(request, identity=replace(request.identity, replaces=(missing,))))
            assert isinstance(reply, wire.Refused), reply
            self.assertIn(f"--replace {missing.text} names no waiting run of unit {UNIT} in ", reply.reason)
            self.assertNotIn(request.episode, fixture.server.placement_requests)

class WithdrawTests(unittest.TestCase):
    """List 590: a unit removes one of its own waiting runs from the line."""

    def test_a_withdrawn_run_gets_the_withdrawn_answer_now_and_at_its_next_request(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart), AdmissionFixture() as fixture:
                place_rules(fixture)
                fixture.free(0)
                fixture.hold_starts()
                run = fixture.run_owner()
                request = unit_request(fixture, run)
                peer = fixture.connect(request)
                self.assertIsInstance(peer.replies()[0], wire.Wait)
                _ = fixture.approve_move(request.owner.pid)
                progress = fixture.approve_move(request.owner.pid, approval=approved_moves.GrantApproval("missing"))
                key, = progress.moves
                self.assertEqual([item.step_key for item in progress.refusals], [key])
                if restart:
                    fixture.restart()
                    self.assertNotIn(request.episode, fixture.server.waiters)
                    self.assertEqual(fixture.server.moves, progress)
                withdraw = wire.RunWithdrawRequest("withdraw-1", run_number(run), UNIT)
                self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
                if not restart:
                    self.assertEqual(peer.replies(), [WITHDRAWN])
                saved = admission_state.read_state(fixture.state_dir)
                self.assertEqual(saved.moves.moves, {})
                self.assertEqual(saved.moves.refusals, ())
                self.assertNotIn(key, [place.move_id for place in saved.places.values()])
                approved_moves.save_action(fixture.state_dir, approved_moves.PersonAction("late",
                    approved_moves.MoveRun(key, 1, approved_moves.WordsApproval(), 1),
                    UNIT, "actor", "", fixture.clock.now(), "move first"))
                _ = fixture.run_pass()
                self.assertEqual(fixture.server.moves.moves, {})
                self.assertEqual(fixture.server.moves.refusals, ())
                self.assertEqual(fixture.queue_pids(), [])
                self.assertEqual(fixture.server.handle_request(unit_request(fixture, run)), [WITHDRAWN])
                # The same request answers the same way; a run that left the line is not withdrawn again.
                self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
                fixture.end_run(run)
                self.assertFalse(held(fixture))

    def test_a_withdrawn_step_that_waits_for_an_absent_mac_does_not_come_back(self) -> None:
        for restart in (False, True):
            with self.subTest(restart=restart), PlacementFixture() as fixture:
                run = fixture.run_owner()
                step = mac_step(fixture, run)
                step = replace(step, constraints=replace(step.constraints, selection=placement.PinnedHost("mac")))
                _ = publish_candidate(fixture, step, placement.TemporaryExclusion("unreachable"))
                reply, = fixture.server.handle_request(step)
                assert isinstance(reply, wire.PlacementWait), reply
                _ = fixture.run_pass()
                path = fixture.state_dir / "episodes" / step.episode
                self.assertEqual(path.read_text(), "waiting mac\n")
                if restart:
                    fixture.restart()
                self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("withdraw-mac", run_number(run), UNIT)), [wire.Ok()])
                self.assertFalse(path.exists())
                _ = publish_candidate(fixture, step)
                for _index in range(2):
                    _ = fixture.run_pass()
                    self.assertEqual(fixture.server.handle_request(step), [WITHDRAWN])
                self.assertNotIn(step.episode, fixture.server.placement_requests)
                self.assertNotIn(step.episode, fixture.server.current_assignments)

    def test_withdraw_refuses_a_running_run_a_run_of_another_unit_and_an_unknown_run(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            running = fixture.run_owner()
            _ = only_admitted(fixture.server.handle_request(unit_request(fixture, running)))
            waiting = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, waiting))
            unknown = wire.RunIdentity(waiting.pid + 1000, "1")
            cases = {"running": (running, UNIT, f"run {run_number(running).text} works now or has ended; " +
                                                "withdraw takes only a waiting run"),
                     "another unit": (waiting, "other", f"run {run_number(waiting).text} is not a run of unit " +
                                                        "other in the line"),
                     "unknown": (unknown, UNIT, f"run {run_number(unknown).text} is not a run of unit " +
                                                f"{UNIT} in the line")}
            for name, (run, unit, reason) in cases.items():
                with self.subTest(name):
                    reply, = fixture.server.handle_request(wire.RunWithdrawRequest(f"withdraw-{name}", run_number(run), unit))
                    self.assertEqual(reply, wire.Refused(reason))
            self.assertIsInstance(unit_place(fixture, waiting).replaced_by, status_wire.NotReplaced)
            self.assertIsInstance(unit_place(fixture, running).replaced_by, status_wire.NotReplaced)

    def test_a_run_between_two_steps_leaves_and_its_memory_is_free_at_once(self) -> None:
        for name, job, plan, status, restart in (
                ("passed", JOB, records.NoStepPlan(), 0, False), ("failed", JOB, records.NoStepPlan(), 1, False),
                ("planned", JOB, records.StepPlan(1, 2), 0, False), ("restart", JOB, records.StepPlan(1, 2), 1, True),
                ("plain", "", records.StepPlan(1, 2), 0, False), ("plain restart", "", records.StepPlan(1, 2), 0, True)):
            with self.subTest(name), AdmissionFixture() as fixture:
                place_rules(fixture)
                run, other = fixture.run_owner(), fixture.run_owner()
                _ = first_step(fixture, replace(unit_request(fixture, run, job=job), plan=plan), status)
                _ = first_step(fixture, replace(unit_request(fixture, other), plan=plan), 0)
                self.assertEqual(len(fixture.server.slots), 2)
                if restart:
                    fixture.restart()
                # --replace still names only a run that never started.
                refused, = fixture.server.handle_request(replacing(unit_request(fixture, fixture.run_owner()), run))
                self.assertIsInstance(refused, wire.Refused)
                foreign, = fixture.server.handle_request(wire.RunWithdrawRequest("foreign", run_number(run), "other"))
                self.assertEqual(foreign, wire.Refused(f"run {run_number(run).text} is not a run of unit other in the line"))
                self.assertEqual(len(fixture.server.slots), 2)

                self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("between", run_number(run), UNIT)), [wire.Ok()])
                if restart:
                    fixture.restart()
                kept, = fixture.server.slots.values()
                self.assertEqual(gate.between_steps(kept).run.pid, other.pid)
                self.assertEqual(fixture.server.handle_request(unit_request(fixture, run, job=job, step="next")), [WITHDRAWN])
                self.assertFalse(fixture.server.reservations)
                fixture.end_run(run)
                self.assertFalse(held(fixture))

    def test_a_run_that_waits_for_its_second_step_leaves_with_the_memory_that_the_step_claimed(self) -> None:
        for job, plan, following in ((JOB, records.NoStepPlan(), records.NoStepPlan()),
                                     ("", records.StepPlan(1, 3), records.StepPlan(2, 3))):
            with self.subTest(job=job), AdmissionFixture() as fixture:
                place_rules(fixture)
                run, other = fixture.run_owner(), fixture.run_owner()
                request = unit_request(fixture, run, job=job)
                first = only_admitted(fixture.server.handle_request(replace(request, plan=plan)))
                fixture.allow_next_start()
                second = only_admitted(fixture.server.handle_request(unit_request(fixture, other)))
                fixture.release(first)
                fixture.release(second)
                fixture.free(11 * GIB)
                step = unit_request(fixture, run, job=job, step="next", owner=wire.Owner(run.pid, run.start_time))
                waiting, = fixture.server.handle_request(replace(step, plan=following, profile=fixture.request(need=40 * GIB).profile))
                self.assertIsInstance(waiting, wire.Wait)
                self.assertIsInstance(fixture.server.slots[first.reservation], records.ContinuationSlot)
                self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("second", run_number(run), UNIT)), [wire.Ok()])
                self.assertEqual(list(fixture.server.slots), [second.reservation])
                _ = fixture.run_pass()
                self.assertEqual(fixture.queue_pids(), [])

    def test_a_run_between_two_steps_stays_while_a_plain_step_of_its_command_works(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run, plain = fixture.run_owner(), fixture.run_owner()
            _ = first_step(fixture, unit_request(fixture, run), 0)
            step = unit_request(fixture, plain, job="", owner=wire.Owner(plain.pid, plain.start_time))
            show_number(fixture, plain, run_number(run))
            fixture.allow_next_start()
            grant = only_admitted(fixture.server.handle_request(step))
            withdraw = wire.RunWithdrawRequest("works", run_number(run), UNIT)
            self.assertEqual(fixture.server.handle_request(withdraw), [wire.Refused(
                f"run {run_number(run).text} works now or has ended; withdraw takes only a waiting run")])
            fixture.release(grant)
            self.assertEqual(fixture.server.handle_request(replace(withdraw, request_id="idle")), [wire.Ok()])

    def test_a_waiting_plain_cargo_step_leaves_by_the_number_of_its_command(self) -> None:
        for kind, has_run in (("direct", False), ("direct", True), ("placement", False), ("placement", True),
                              ("launch", False)):
            with self.subTest(kind=kind, has_run=has_run), PlacementFixture() as fixture:
                place_rules(fixture)
                command, other = fixture.run_owner(), fixture.run_owner()
                steps: list[wire.AdmitRequest | wire.LaunchRequest | wire.PlacementRequest] = []
                fixture.free(0)
                fixture.hold_starts()
                for run in (command, other):
                    local = replace(unit_request(fixture, run, job="", owner=wire.Owner(run.pid, run.start_time)),
                                    run=run if has_run else wire.NO_RUN)
                    if kind == "placement":
                        template = placement_request(fixture)
                        steps.append(replace(template, owner=replace(template.owner, pid=run.pid, start_time=run.start_time),
                            constraints=replace(template.constraints, candidates=(local_candidate(fixture),)),
                            identity=local.identity, run=local.run, local=replace(queue_place.local_context(local), admit_only=True)))
                    elif kind == "launch":
                        steps.append(wire.LaunchRequest(local.episode, local.owner, local.since, local.identity, local.profile))
                    else:
                        steps.append(local)
                    reply, = fixture.server.handle_request(steps[-1])
                    self.assertIsInstance(reply, wire.PlacementWait if kind == "placement" else wire.Wait)
                foreign, = fixture.server.handle_request(wire.RunWithdrawRequest("foreign", run_number(command), "other"))
                self.assertEqual(foreign, wire.Refused(f"run {run_number(command).text} is not a run of unit other in the line"))
                self.assertEqual(len(fixture.server.waiters), 2)

                withdraw = wire.RunWithdrawRequest("plain", run_number(command), UNIT)
                self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])
                self.assertEqual(list(fixture.server.waiters), [steps[1].episode])
                self.assertEqual(fixture.server.handle_request(steps[0]), [WITHDRAWN])
                self.assertEqual(fixture.server.handle_request(withdraw), [wire.Ok()])

                fixture.restart()
                self.assertEqual(fixture.server.handle_request(steps[0]), [WITHDRAWN])

    def test_a_waiting_plain_step_stays_while_another_step_of_its_command_works(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            command, second = fixture.run_owner(), fixture.run_owner()
            works, waits = (replace(unit_request(fixture, run, job="", owner=wire.Owner(run.pid, run.start_time)),
                                    run=wire.NO_RUN) for run in (command, second))
            show_number(fixture, second, run_number(command))
            _ = only_admitted(fixture.server.handle_request(works))
            wait_in_line(fixture, waits)
            reply, = fixture.server.handle_request(wire.RunWithdrawRequest("works", run_number(command), UNIT))
            self.assertEqual(reply, wire.Refused(
                f"run {run_number(command).text} works now or has ended; withdraw takes only a waiting run"))
            self.assertEqual(list(fixture.server.waiters), [waits.episode])

    def test_a_run_that_starts_its_next_step_first_keeps_the_step(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            run = fixture.run_owner()
            _ = first_step(fixture, unit_request(fixture, run), 0)
            fixture.allow_next_start()
            grant = only_admitted(fixture.server.handle_request(unit_request(fixture, run, step="next")))
            place = fixture.server.run_places[records.run_owner(run.pid, run.start_time)]
            withdraw = wire.RunWithdrawRequest("late", run_number(run), UNIT)
            self.assertEqual(fixture.server.handle_request(withdraw), [wire.Refused(
                f"run {run_number(run).text} works now or has ended; withdraw takes only a waiting run")])
            self.assertEqual(fixture.server.run_places[records.run_owner(run.pid, run.start_time)], place)
            self.assertEqual([record.reservation_id for record in fixture.server.reservations.values()], [grant.reservation])

    def test_a_run_leaves_after_its_mac_step_ends_and_not_before(self) -> None:
        with PlacementFixture() as fixture:
            run = fixture.run_owner()
            step = mac_step(fixture, run)
            assignment, claim = start_on_mac(fixture, step)
            reply, = fixture.server.handle_request(wire.RunWithdrawRequest("early", run_number(run), UNIT))
            self.assertIsInstance(reply, wire.Refused)
            self.assertIn(step.episode, fixture.server.current_assignments)
            finish_on_mac(fixture, step, assignment, claim, 0)
            self.assertNotIn(step.episode, fixture.server.current_assignments)
            self.assertEqual(fixture.server.handle_request(wire.RunWithdrawRequest("after", run_number(run), UNIT)), [wire.Ok()])
            self.assertEqual(fixture.server.handle_request(mac_step(fixture, run)), [WITHDRAWN])


class OldestTakesFailedPlaceTests(unittest.TestCase):
    def test_only_the_oldest_waiting_run_of_the_key_takes_a_failed_place(self) -> None:
        with AdmissionFixture() as fixture:
            place_rules(fixture)
            failing = fixture.run_owner()
            first = unit_request(fixture, failing)
            grant = only_admitted(fixture.server.handle_request(first))
            fixture.clock.advance(10)
            older_run = fixture.run_owner()
            wait_in_line(fixture, unit_request(fixture, older_run))
            fixture.clock.advance(10)
            newer_run = fixture.run_owner()
            newer = unit_request(fixture, newer_run)
            wait_in_line(fixture, newer)
            self.assertEqual(fixture.server.handle_request(
                wire.ReleaseRequest("release-failing", grant.reservation, 1)), [wire.Ok()])
            fixture.end_run(failing)
            self.assertEqual(run_since(fixture, older_run), first.since)
            self.assertEqual(unit_place(fixture, older_run).took_place, "failed")
            self.assertEqual(run_since(fixture, newer_run), newer.since)
            self.assertEqual(unit_place(fixture, newer_run).took_place, "")
            self.assertFalse(held(fixture))


if __name__ == "__main__":
    _ = unittest.main()
