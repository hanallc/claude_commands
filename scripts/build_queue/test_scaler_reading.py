"""The AWS availability reading runs in a child process, and status reads get their answers while it runs.

This module is also the fake provider that the child imports, so its top level imports only light modules.
"""
from __future__ import annotations

import sys
import threading
import time
import unittest

from scripts.build_queue import placement
from scripts.build_queue.scaler_reading import UNAVAILABLE_PROVIDER, ScalerChild, ScalerReadingFailed
from scripts.production.gate_routes import SuiteMode

# The live reading costs about 0.7 s of CPU time for each mode.
READING_CPU_SECONDS = 0.3
TARGETED_FULL = "the AWS test slots are full"
VIEW_ANSWER_SECONDS = 0.5
# A live view makes about ten times the blocking calls of a fixture view. After each call, the loop thread waits for
# the Python lock up to one switch interval. Ten times the default interval gives the fixture view the live wait.
LIVE_SWITCH_INTERVAL = 0.05


def availability(*, mode: SuiteMode) -> placement.Available | placement.Unavailable:
    """Use CPU time without a pause, as the ledger reading of the real provider does."""
    if mode is SuiteMode.TARGETED:
        return placement.Unavailable(TARGETED_FULL)
    end = time.process_time() + READING_CPU_SECONDS
    while time.process_time() < end:
        pass
    return placement.Available()


class ScalerChildTests(unittest.TestCase):
    def test_child_gives_each_answer_starts_again_and_ends_on_close(self) -> None:
        child = ScalerChild(__name__)
        try:
            self.assertEqual(child.read(SuiteMode.TARGETED), placement.TemporaryExclusion(TARGETED_FULL))
            first = child.availability.process
            assert first is not None
            _ = first.kill()
            _ = first.wait()
            self.assertEqual(child.read(SuiteMode.GATE), placement.AllowedHost())
            self.assertIsNot(child.availability.process, first)
        finally:
            child.close()
        assert child.availability.process is not None
        self.assertIsNotNone(child.availability.process.poll())
        with self.assertRaises(ScalerReadingFailed):
            _ = child.read(SuiteMode.GATE)

    def test_provider_without_availability_is_a_temporary_exclusion(self) -> None:
        child = ScalerChild("scripts.production.gate_routes")
        try:
            self.assertEqual(child.read(SuiteMode.GATE), placement.TemporaryExclusion(UNAVAILABLE_PROVIDER))
        finally:
            child.close()

    def test_spending_child_uses_a_rewritten_ledger(self) -> None:
        import os
        from decimal import Decimal
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest import mock

        from scripts.aws_target import ledger
        from scripts.aws_target.ledger_test_support import install_aws_fixture_settings, numeric_settings
        from scripts.build_queue.scaler_reading import aws_gate_spending
        from scripts.lint.memory_test_support import config_environment

        now = 1768471200
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / 'aws_target.conf'
            install_aws_fixture_settings(root)
            numeric_settings(settings, {'daily_limit_usd': '1', 'limit_reserve_usd': '0'})
            book = ledger.CostLedger(root / 'aws')
            book.record_inventory(ledger.ResourceInventory(now - 3600, (), 'fixture', builder_removed=True))
            book.observe(ledger.InstanceObservation(now - 3600, 'terminated', 'fixture'))
            # The account settings live under HOME; the child process reads the same private file.
            home = root / 'home'
            (home / '.claude').mkdir(parents=True)
            (home / '.claude/config').symlink_to(root, target_is_directory=True)
            with mock.patch.dict(os.environ, {
                    **config_environment(root), 'HOME': str(home), 'BUILD_TARGETS_STATE_DIR': str(root)}):
                child = ScalerChild(__name__)
                try:
                    expected = aws_gate_spending((), now)
                    self.assertEqual(expected, placement.AllowedHost())
                    self.assertEqual(child.spending((), now, lambda: None).result(timeout=10), expected)
                    with book.transaction() as state:
                        state.gate_reservations.append(ledger.GateReservation('open', now, now + 3600,
                            Decimal(2), Decimal(0), instance_type='c7a.4xlarge'))
                    expected = aws_gate_spending((), now)
                    self.assertEqual(expected, placement.TemporaryExclusion('daily_limit'))
                    self.assertEqual(child.spending((), now, lambda: None).result(timeout=10), expected)
                finally:
                    child.close()

    def test_status_reads_answer_in_time_while_the_aws_reading_runs(self) -> None:
        from scripts.build_queue import admission_client as client
        from scripts.build_queue.admission_test_support import AdmissionFixture

        child = ScalerChild(__name__)
        stop = threading.Event()
        readings: list[placement.AllowedHost | placement.TemporaryExclusion] = []

        def read_aws() -> None:
            while not stop.is_set():
                readings.append(child.read(SuiteMode.GATE))

        answer_seconds: list[float] = []
        switch_interval = sys.getswitchinterval()
        self.addCleanup(sys.setswitchinterval, switch_interval)
        sys.setswitchinterval(LIVE_SWITCH_INTERVAL)
        with AdmissionFixture() as fixture:
            fixture.server.scaler_reader = child
            # Start the child before the status reads, as the first waiting AWS run does.
            _ = child.read(SuiteMode.TARGETED)
            reader = threading.Thread(target=read_aws, name="aws-reading")
            reader.start()
            try:
                with fixture.serving():
                    for _ in range(50):
                        started = time.monotonic()
                        _ = client.view()
                        answer_seconds.append(time.monotonic() - started)
            finally:
                stop.set()
                reader.join(timeout=READING_CPU_SECONDS * 10)
        self.assertFalse(reader.is_alive())
        self.assertEqual([seconds for seconds in answer_seconds if seconds >= VIEW_ANSWER_SECONDS], [])
        self.assertIn(placement.AllowedHost(), readings)


if __name__ == "__main__":
    _ = unittest.main()
