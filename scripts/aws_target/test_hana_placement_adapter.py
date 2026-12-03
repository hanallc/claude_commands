"""Check the evidence for an assigned Hana GPU result."""

from dataclasses import replace
import unittest

from scripts.aws_target import test_hana_placement
from scripts.aws_target.gate_pin import gate_pin
from scripts.build_queue import execution_identity, placement
from scripts.mac_test import claim_state


class HanaPlacementAdapterTests(unittest.TestCase):
    def fixture(self, runs_per_region: int = 1) -> test_hana_placement.HanaGpuPlacementTests:
        fixture = test_hana_placement.HanaGpuPlacementTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        _ = (fixture.root / 'build_admission.conf').write_text('# whole: 1..\ngpu_test_slots=2\n')
        with fixture.gpu_settings.open('a') as config:
            _ = config.write(f'# whole: 1..\nhana_gpu_runs_per_region={runs_per_region}\n')
        return fixture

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
