"""Two Macs leave and return independently (List 2782)."""
from __future__ import annotations

from dataclasses import replace
import threading
import unittest
from unittest import mock

from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import admission_protocol as wire, admission_service as service, execution_identity, placement
from scripts.build_queue.placement_test_support import (
    ManualEvidenceWorker, PlacementFixture, adopt_assignment, assignment_for, authorize_mac, coordinator_holder,
    mac_outage_report, placement_request, publish_candidate,
)
from scripts.lint.memory_test_support import (
    UNREACHABLE_WAIT_FIXTURE, UNREACHABLE_WAIT_FIXTURE_SECONDS, write_config_fixture,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test.claim_state import RepositoryScope
from scripts.message.session_send_test_support import forbid_real_sender


MACS = ("max", "mac")
UNREACHABLE = placement.TemporaryExclusion("unreachable")


def setUpModule() -> None:
    forbid_real_sender()


def configure_two_macs(fixture: PlacementFixture) -> None:
    _ = write_config_fixture(fixture.root / "max_test.conf", "host=fixture-max\n", template="mac_test")
    _ = write_config_fixture(fixture.root / "build_targets.conf",
        "targets=max,mac,natedev\nkind.max=ssh\nplatform.max=macos\nsettings.max=max_test.conf\nenabled.max=on\n"
        + "enabled.mac=on\nlanes.max.hana=1\nlanes.max.other=1\n" + UNREACHABLE_WAIT_FIXTURE)


def request_on(fixture: PlacementFixture, *targets: str, session: str = "run",
               repository: str = "hana") -> wire.PlacementRequest:
    """Ask for the first free Mac of these targets."""
    scope = RepositoryScope(repository)
    request = placement_request(fixture, session=OwningSession(session), scope=scope)
    candidates = tuple(placement.PlacementCandidate(placement.PlacementDestination(
        "mac", target, f"fixture-{target}", scope)) for target in targets)
    return replace(request, constraints=replace(request.constraints, candidates=candidates))


def only(request: wire.PlacementRequest, target: str) -> wire.PlacementRequest:
    """Give the request with one Mac, so the fixture helpers write the evidence of that Mac."""
    candidates = tuple(candidate for candidate in request.constraints.candidates
                       if candidate.destination.target == target)
    return replace(request, constraints=replace(request.constraints, candidates=candidates))


class TwoMacPlacementTests(unittest.TestCase):
    def report_loss(self, fixture: PlacementFixture, authorized: wire.FirstAuthorization, since: float) -> None:
        closed, = fixture.server.handle_request(mac_outage_report(authorized, since))
        assert isinstance(closed, wire.DispatchStatus), closed
        self.assertEqual((closed.state, closed.reason), (placement.ClosedAssignment("lost"), ""))

    def assert_waits_for_an_answer(self, fixture: PlacementFixture, request: wire.PlacementRequest) -> None:
        waiting, = fixture.server.handle_request(request)
        assert isinstance(waiting, wire.PlacementWait), waiting
        self.assertEqual([row.eligibility for row in waiting.eligibility],
                         [placement.TemporaryExclusion(placement.MAC_OUTAGE_WAIT)])

    def test_a_run_lost_on_one_mac_does_not_close_the_other_mac(self) -> None:
        for lost, open_mac in (MACS, MACS[::-1]):
            with (self.subTest(lost=lost), PlacementFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                configure_two_macs(fixture)
                gone = authorize_mac(fixture, request_on(fixture, lost, session="gone"))
                kept = authorize_mac(fixture, request_on(fixture, open_mac, session="kept"))
                since = fixture.clock.now()
                fixture.clock.advance(UNREACHABLE_WAIT_FIXTURE_SECONDS)
                # Both readings are older than the loss. Only the lost Mac needs a new answer.
                blocked = request_on(fixture, lost, session="blocked", repository="other")
                following = request_on(fixture, open_mac, session="following", repository="other")
                for request in (blocked, following):
                    _ = publish_candidate(fixture, request)
                self.report_loss(fixture, gone, since)

                key = execution_identity.attempt_key(kept.assignment.episode, kept.assignment.attempt)
                self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())
                self.assert_waits_for_an_answer(fixture, blocked)
                self.assertEqual(assignment_for(fixture, following).destination.target, open_mac)

    def test_a_run_lost_on_one_mac_starts_on_the_other_and_only_the_new_result_counts(self) -> None:
        for lost, other in (MACS, MACS[::-1]):
            with (self.subTest(lost=lost), PlacementFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                configure_two_macs(fixture)
                request = request_on(fixture, lost, other)
                _ = publish_candidate(fixture, only(request, other), placement.TemporaryExclusion("busy"))
                old = authorize_mac(fixture, request)
                self.assertEqual(old.assignment.destination.target, lost)
                since = fixture.clock.now()
                fixture.clock.advance(UNREACHABLE_WAIT_FIXTURE_SECONDS)
                self.report_loss(fixture, old, since)
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, only(request, lost), UNREACHABLE)
                _ = publish_candidate(fixture, only(request, other))
                new = assignment_for(fixture, request)
                self.assertEqual((new.destination.target, new.episode), (other, request.episode))
                claim = adopt_assignment(fixture, only(request, other), new)
                started, = fixture.server.handle_request(wire.ConsumePermission(
                    "second-launch", new, claim, holder=coordinator_holder(new)))
                assert isinstance(started, wire.FirstAuthorization), started

                # The first Mac returns with the claim and the processes of the lost attempt.
                fixture.clock.advance(1)
                returned = placement.AdoptedProviderClaim(old.claim, coordinator_holder(old.assignment),
                    old.assignment.session, old.assignment.destination.host, "host-generation-a")
                _ = publish_candidate(fixture, only(request, lost), claims=(returned,))
                _ = fixture.run_pass()
                late, = fixture.server.handle_request(self.completed(old, 0))
                assert isinstance(late, wire.DispatchStatus), late
                self.assertEqual(late.state, placement.ClosedAssignment("lost"))
                key = execution_identity.attempt_key(new.episode, new.attempt)
                self.assertEqual(fixture.server.assignments[key].state, placement.CurrentAssignment())

                ended, = fixture.server.handle_request(self.completed(started, 1))
                assert isinstance(ended, wire.DispatchStatus), ended
                self.assertEqual(ended.state, placement.ClosedAssignment("completed"))
                terminal = fixture.server.assignments[key].terminal_report
                assert isinstance(terminal, placement.TerminalAttemptReport)
                self.assertEqual(terminal.outcome, placement.AttemptCompleted(1))

    def completed(self, authorized: wire.FirstAuthorization, code: int) -> wire.ExecutionReport:
        execution = execution_identity.ProcessExecution(authorized.assignment.destination.host, "host-generation-a",
                                                        700001, "start")
        return wire.ExecutionReport("completed", authorized.assignment, authorized.claim,
            execution_identity.ObservedExecution(execution), placement.AttemptCompleted(code),
            placement.DispatchPathSettled())

    def test_a_mac_that_gives_no_answer_does_not_delay_the_probe_of_the_other_mac(self) -> None:
        for silent, answering in (MACS, MACS[::-1]):
            with self.subTest(silent=silent), PlacementFixture() as fixture:
                configure_two_macs(fixture)
                asked, answered, release = threading.Event(), threading.Event(), threading.Event()

                def probe(key: placement.HostEvidenceKey, silent: str = silent, answered: threading.Event = answered,
                          asked: threading.Event = asked, release: threading.Event = release,
                          fixture: PlacementFixture = fixture) -> placement.HostEvidence:
                    if key.destination.target == silent:
                        asked.set()
                        _ = release.wait(TEST_HANG_GUARD_SECS)
                        return placement.HostEvidenceUnavailable(key, fixture.clock.now(), "no answer")
                    if asked.wait(TEST_HANG_GUARD_SECS):
                        answered.set()
                    return placement.FreshHostEvidence(key, fixture.clock.now(), "host-generation-a",
                                                       placement.AllowedHost(), probe_answered=True)

                fixture.server.host_probe = probe
                try:
                    _ = fixture.server.handle_request(request_on(fixture, silent, answering))
                    self.assertTrue(answered.wait(TEST_HANG_GUARD_SECS))
                    self.assertFalse(release.is_set())
                finally:
                    release.set()

    def test_each_mac_opens_by_its_own_answer_after_a_restart_of_the_queue(self) -> None:
        for first, second in (MACS, MACS[::-1]):
            with (self.subTest(first=first), PlacementFixture() as fixture,
                  mock.patch.object(service, "HostEvidenceWorker", ManualEvidenceWorker)):
                configure_two_macs(fixture)
                requests = {target: request_on(fixture, target, session=target) for target in MACS}
                authorized = [authorize_mac(fixture, request) for request in requests.values()]
                since = fixture.clock.now()
                fixture.clock.advance(UNREACHABLE_WAIT_FIXTURE_SECONDS)
                for run in authorized:
                    self.report_loss(fixture, run, since)
                fixture.provider_evidence.clear()
                fixture.restart()
                fixture.clock.advance(1)
                for request in requests.values():
                    _ = publish_candidate(fixture, request, UNREACHABLE)
                    self.assert_waits_for_an_answer(fixture, request)
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, requests[first])
                self.assertEqual(assignment_for(fixture, requests[first]).destination.target, first)
                self.assert_waits_for_an_answer(fixture, requests[second])
                fixture.clock.advance(1)
                _ = publish_candidate(fixture, requests[second])
                self.assertEqual(assignment_for(fixture, requests[second]).destination.target, second)
