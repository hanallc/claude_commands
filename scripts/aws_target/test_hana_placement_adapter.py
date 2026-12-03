"""Check the evidence for an assigned Hana GPU result."""

from dataclasses import replace
import unittest
from unittest import mock

from scripts.aws_target import test_hana_placement
from scripts.build_queue import admission_protocol as wire, admission_records as records
from scripts.build_queue import execution_identity, placement
from scripts.build_queue.placement_test_support import PlacementFixture, coordinator_holder, placement_request


class HanaPlacementAdapterTests(unittest.TestCase):
    def test_queue_keeps_the_spot_reason_until_the_claim_is_released(self) -> None:
        fixture = test_hana_placement.HanaGpuPlacementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reason = 'Spot reclaimed: Spot capacity was reclaimed'
        status, _, _, report = fixture.run_fake_gpu(reason, confirm_cleanup=False)
        self.assertEqual(status, 125)
        self.assertEqual(report.path, placement.DispatchPathPending(reason))

        with PlacementFixture() as queue:
            request = placement_request(queue)
            assignment = replace(report.assignment, episode=request.episode, owner=request.owner, since=request.since)
            claim = placement.assigned_claim_reference(assignment)
            key = execution_identity.attempt_key(assignment.episode, assignment.attempt)
            saved = records.SavedPlacementAssignment(assignment, placement.CurrentAssignment(),
                placement.PermissionConsumed(queue.clock.now()), claim, coordinator_holder(assignment))
            queue.server.placement_requests[request.episode] = request
            queue.server.assignments[key] = saved
            queue.server.current_assignments[request.episode] = key
            with mock.patch.object(queue.server, '_start_pending', return_value=True) as pending:
                _ = queue.server.handle_request(replace(report, assignment=assignment, claim=claim))
                stored = queue.server.assignments[key].terminal_report
                assert isinstance(stored, placement.TerminalAttemptReport), stored
                self.assertEqual(stored.outcome, placement.AttemptDeclined(reason))
                self.assertEqual(stored.path, placement.DispatchPathPending(reason))

                queue.proc.kill(wire.Owner(request.owner.pid, request.owner.start_time))
                _ = queue.run_pass()
                self.assertEqual(queue.server.assignments[key].state, placement.CurrentAssignment())
                pending.return_value = False
                _ = queue.run_pass()

            ended = queue.server.assignments[key]
            self.assertEqual(ended.state, placement.ClosedAssignment(reason))
            self.assertEqual(ended.retry, placement.DoNotRetry(reason))

    def test_reclaimed_gpu_releases_the_claim_after_cleanup(self) -> None:
        fixture = test_hana_placement.HanaGpuPlacementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reason = 'Spot reclaimed: Spot capacity was reclaimed'

        status, _, errors, report = fixture.run_fake_gpu(reason)

        self.assertEqual(status, 125)
        self.assertIn(reason, errors)
        self.assertEqual(report.outcome, placement.AttemptDeclined(reason))
        self.assertEqual(report.path, placement.DispatchPathSettled())
        self.assertEqual(placement.retry_decision(fixture.assignment.destination, reason, 0, 60),
                         placement.DoNotRetry(reason))

    def test_gpu_completion_reports_machine_end_only_after_confirmation(self) -> None:
        fixture = test_hana_placement.HanaGpuPlacementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        for confirmed, message in (
            (True, 'The GPU box has terminated'),
            (False, 'The GPU command ended; the end of the machine is not yet confirmed'),
        ):
            with self.subTest(confirmed=confirmed):
                fixture.assignment = replace(fixture.assignment, attempt=f'end-{confirmed}')
                status, _, _, report = fixture.run_fake_gpu(100, confirm_cleanup=confirmed)
                self.assertEqual(status, 100)
                self.assertEqual(report.outcome, placement.AttemptCompleted(100))
                assert isinstance(report.evidence, execution_identity.ExecutionEvidenceUnavailable)
                self.assertEqual(report.evidence.reason, message)
