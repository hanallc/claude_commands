"""Check the evidence for an assigned Hana GPU result."""

from dataclasses import replace
from datetime import UTC, datetime
import json
import unittest
from unittest import mock

from scripts.aws_target import gpu_size_trial, hana_placement_adapter as adapter, ledger, test_hana_placement
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.gate_pin import Pinned, gate_pin
from scripts.build_queue import admission_protocol as wire, admission_records as records, execution_identity, placement
from scripts.build_queue.placement_test_support import PlacementFixture, coordinator_holder, placement_request
from scripts.build_targets import target_config
from scripts.build_targets.execution_transport import HanaGpuNextestTransport
from scripts.lib import process_start
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state


class HanaPlacementAdapterTests(unittest.TestCase):
    def fixture(self, runs_per_region: int = 1) -> test_hana_placement.HanaGpuPlacementTests:
        fixture = test_hana_placement.HanaGpuPlacementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = write_config_fixture(fixture.root / 'build_targets.conf', 'lanes.hana-gpu.hana=2\n')
        with fixture.gpu_settings.open('a') as config:
            _ = config.write(f'# whole: 1..\nhana_gpu_runs_per_region={runs_per_region}\n')
        return fixture

    def test_queue_keeps_the_spot_reason_until_the_claim_is_released(self) -> None:
        fixture = self.fixture()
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
        fixture = self.fixture()
        reason = 'Spot reclaimed: Spot capacity was reclaimed'

        status, _, errors, report = fixture.run_fake_gpu(reason)

        self.assertEqual(status, 125)
        self.assertIn(reason, errors)
        self.assertEqual(report.outcome, placement.AttemptDeclined(reason))
        self.assertEqual(report.path, placement.DispatchPathSettled())
        self.assertEqual(placement.retry_decision(fixture.assignment.destination, reason, 0, 60),
                         placement.DoNotRetry(reason))

    def test_gpu_completion_reports_machine_end_only_after_confirmation(self) -> None:
        fixture = self.fixture()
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

    def test_claims_in_two_regions_keep_their_own_release(self) -> None:
        fixture = self.fixture()
        first = fixture.assignment
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=gate_pin('', 'us-east-1'))
        self.assertEqual(status, 0)
        fixture.assignment = replace(first, episode='second')
        status, _, _, _ = fixture.run_fake_gpu(0, pin=gate_pin('', 'us-east-2'))
        self.assertEqual(status, 0)
        remaining, = claim_state.read_claims(claim_state.state_paths('hana-gpu'))
        self.assertEqual(remaining.record['claim_id'], placement.assigned_claim_reference(first).claim_id)
        self.assertEqual(remaining.record.get('gpu_region'), 'us-east-1')
        self.assertEqual(remaining.record.get('gpu_region_pin'), 'us-east-1')

    def gpu_evidence(self, fixture: test_hana_placement.HanaGpuPlacementTests) -> placement.HanaGpuHostEvidence:
        assignment = fixture.assignment
        constraints = placement.PlacementConstraints(assignment.source_key, fixture.command, str(fixture.root),
            fixture.package, assignment.session, (placement.PlacementCandidate(assignment.destination),),
            placement.PinnedHost('hana-gpu'), command_kind='test')
        profile = records.StepProfile('hana', 'nextest', 'fixture', records.ExpectedPeak(1024, 'fallback', 0))
        request = wire.PlacementRequest(assignment.episode, assignment.owner, assignment.since, profile, constraints)
        key = placement.HostEvidenceKey(assignment.destination, assignment.session, fixture.command, 'fixture',
            str(fixture.root), fixture.package, command_kind='test')
        target = target_config.configured_ssh_target('hana-gpu')
        transport = adapter.read_execution_transport(target)
        assert isinstance(transport, HanaGpuNextestTransport), transport
        evidence = adapter.read_gpu_evidence(transport, key, request)
        assert isinstance(evidence, placement.HanaGpuHostEvidence), evidence
        return evidence

    def test_an_unpinned_claim_reports_its_region_after_selection(self) -> None:
        fixture = self.fixture()
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False)
        self.assertEqual(status, 0)
        held, = claim_state.read_claims(claim_state.state_paths('hana-gpu'))
        self.assertEqual(held.record.get('gpu_region_pin'), '')
        self.assertEqual(self.gpu_evidence(fixture).claim_regions, ())
        _ = held.path.write_text(json.dumps({**held.record, 'gpu_region': 'eu-north-1'}))
        evidence = self.gpu_evidence(fixture)
        retained, = evidence.cleanup_claims
        self.assertEqual(retained.reference.claim_id, held.record['claim_id'])
        self.assertEqual(evidence.claim_regions, ((retained.reference.claim_id, Pinned('eu-north-1')),))

    def test_dead_legacy_claim_without_a_booking_stops_blocking_other_regions(self) -> None:
        fixture = self.fixture()
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False)
        self.assertEqual(status, 0)
        held, = claim_state.read_claims(claim_state.state_paths('hana-gpu'))
        _ = held.path.write_text(json.dumps({key: value for key, value in held.record.items()
                                            if key not in ('gpu_region', 'gpu_region_pin')}))
        book = ledger.CostLedger(fixture.account_dir)
        book.record_inventory(ledger.ResourceInventory(int(datetime.now(UTC).timestamp()), (), 'fixture', builder_removed=True))
        controller = fixture.account_dir / 'gpu-size-trial'
        with mock.patch.object(gpu_size_trial, 'trial_root', return_value=fixture.trials):
            self.assertEqual(self.gpu_evidence(fixture).eligibility, placement.TemporaryExclusion('busy'))
            with mock.patch.object(process_start, 'process_start', return_value=process_start.Gone()):
                with control_lock(controller):
                    self.assertEqual(self.gpu_evidence(fixture).eligibility, placement.TemporaryExclusion('busy'))
                (controller / 'controller.lock').unlink()
                evidence = self.gpu_evidence(fixture)
        self.assertEqual(evidence.eligibility, placement.AllowedHost())
        self.assertEqual(evidence.cleanup_claims, ())
        self.assertFalse(held.path.exists())

    def test_a_busy_region_refuses_a_pinned_run(self) -> None:
        fixture = self.fixture()
        pin = gate_pin('', 'us-east-1')
        status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=pin)
        self.assertEqual(status, 0)
        fixture.assignment = replace(fixture.assignment, episode='second')
        status, _, errors, _ = fixture.run_fake_gpu(0, pin=pin)
        self.assertEqual(status, 75)
        self.assertIn('The Hana GPU region us-east-1 is busy', errors)
        self.assertEqual(len(claim_state.read_claims(claim_state.state_paths('hana-gpu'))), 1)

    def test_the_region_limit_uses_the_configured_value(self) -> None:
        fixture = self.fixture(2)
        pin = gate_pin('', 'us-east-1')
        for episode in ('first', 'second'):
            fixture.assignment = replace(fixture.assignment, episode=episode)
            status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=pin)
            self.assertEqual(status, 0)
        self.assertEqual(len(claim_state.read_claims(claim_state.state_paths('hana-gpu'))), 2)

    def test_the_total_claim_limit_accepts_two_and_refuses_a_third(self) -> None:
        fixture = self.fixture()
        for region in ('us-east-1', 'us-east-2'):
            fixture.assignment = replace(fixture.assignment, episode=region)
            status, _, _, _ = fixture.run_fake_gpu(0, confirm_cleanup=False, pin=gate_pin('', region))
            self.assertEqual(status, 0)
        fixture.assignment = replace(fixture.assignment, episode='third')
        status, _, errors, _ = fixture.run_fake_gpu(0, pin=gate_pin('', 'us-west-2'))
        self.assertEqual(status, 75)
        self.assertIn('All Hana GPU claims are in use', errors)
        self.assertEqual(len(claim_state.read_claims(claim_state.state_paths('hana-gpu'))), 2)
