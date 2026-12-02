"""Check the evidence for an assigned Hana GPU result."""

from dataclasses import replace
import unittest

from scripts.aws_target import test_hana_placement
from scripts.build_queue import execution_identity, placement


class HanaPlacementAdapterTests(unittest.TestCase):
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
