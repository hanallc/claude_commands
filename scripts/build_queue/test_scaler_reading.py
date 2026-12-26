"""The AWS availability reading runs in a child process, and status reads get their answers while it runs.

This module is also the fake provider that the child imports, so its top level imports only light modules.
"""
from __future__ import annotations

from collections.abc import Callable
import sys
import threading
import time
import unittest

from scripts.aws_target.daily_limit import DailyLimitScope, OutsideDailyLimit
from scripts.aws_target.gate_pin import GatePin, gate_pin
from scripts.build_queue import placement
from scripts.build_queue.scaler_reading import UNAVAILABLE_PROVIDER, ScalerChild, ScalerReadingFailed, no_answer_in
from scripts.production.gate_routes import SuiteMode

# The live reading costs about 0.7 s of CPU time for each mode.
READING_CPU_SECONDS = 0.3
TARGETED_FULL = "the AWS test slots are full"
VIEW_ANSWER_SECONDS = 0.5
# A live view makes about ten times the blocking calls of a fixture view. After each call, the loop thread waits for
# the Python lock up to one switch interval. Ten times the default interval gives the fixture view the live wait.
LIVE_SWITCH_INTERVAL = 0.05
# A child gets the time limit of one AWS call for each answer.
ANSWER_LIMIT_SECONDS = 30.0
# The fake provider never answers a run outside the daily limit, so its child ends at this limit.
SHORT_ANSWER_LIMIT_SECONDS = 0.5


def availability(*, mode: SuiteMode, daily_limit: DailyLimitScope, pin: GatePin
                 ) -> placement.Available | placement.Unavailable:
    """Use CPU time without a pause, as the ledger reading of the real provider does."""
    if isinstance(daily_limit, OutsideDailyLimit):
        time.sleep(3600)
    if pin.pinned:
        return placement.Unavailable(pin.words())
    if mode is SuiteMode.TARGETED:
        return placement.Unavailable(TARGETED_FULL)
    end = time.process_time() + READING_CPU_SECONDS
    while time.process_time() < end:
        pass
    return placement.Available()


class ScalerChildTests(unittest.TestCase):
    def test_child_gives_each_answer_starts_again_and_ends_on_close(self) -> None:
        child = ScalerChild(__name__, answer_limit=lambda: ANSWER_LIMIT_SECONDS)
        try:
            self.assertEqual(child.read(SuiteMode.TARGETED), placement.TemporaryExclusion(TARGETED_FULL))
            # The child gets the pin of the run (List 931).
            self.assertEqual(child.read(SuiteMode.GATE, pin=gate_pin("c7a.8xlarge", "")),
                             placement.TemporaryExclusion("--box-type c7a.8xlarge"))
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

    def test_a_child_without_an_answer_in_the_limit_ends_and_the_next_reading_starts_a_new_child(self) -> None:
        # Only the silent request gets the short limit: under load, a new child can take longer than it to start.
        limit = [ANSWER_LIMIT_SECONDS]
        child = ScalerChild(__name__, answer_limit=lambda: limit[0])
        try:
            self.assertEqual(child.read(SuiteMode.TARGETED), placement.TemporaryExclusion(TARGETED_FULL))
            silent = child.availability.process
            assert silent is not None
            limit[0] = SHORT_ANSWER_LIMIT_SECONDS
            started = time.monotonic()
            with self.assertRaises(ScalerReadingFailed) as failed:
                _ = child.read(SuiteMode.GATE, OutsideDailyLimit("nate: test"))
            self.assertLess(time.monotonic() - started, SHORT_ANSWER_LIMIT_SECONDS * 10)
            self.assertEqual(str(failed.exception), no_answer_in(SHORT_ANSWER_LIMIT_SECONDS))
            self.assertIsNotNone(silent.poll())
            limit[0] = ANSWER_LIMIT_SECONDS
            self.assertEqual(child.read(SuiteMode.TARGETED), placement.TemporaryExclusion(TARGETED_FULL))
            self.assertIsNot(child.availability.process, silent)
        finally:
            child.close()

    def test_provider_without_availability_is_a_temporary_exclusion(self) -> None:
        child = ScalerChild("scripts.production.gate_routes", answer_limit=lambda: ANSWER_LIMIT_SECONDS)
        try:
            self.assertEqual(child.read(SuiteMode.GATE), placement.TemporaryExclusion(UNAVAILABLE_PROVIDER))
        finally:
            child.close()

    def test_spending_child_delivers_a_saved_refusal_in_the_parent_after_midnight(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        import os
        from decimal import Decimal
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest import mock

        from scripts.aws_target import ledger
        from scripts.aws_target.ledger_test_support import (
            account_fixture_path, install_aws_fixture_settings, instant, numeric_settings,
        )
        from scripts.lint.memory_test_support import config_environment

        midnight = instant('2026-01-16T00:00:00+00:00')
        now = midnight - 1
        timers: list[threading.Timer] = []
        real_timer = threading.Timer

        def track_timer(seconds: float, expire: Callable[[], None]) -> threading.Timer:
            timer = real_timer(seconds, expire)
            timers.append(timer)
            return timer

        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / 'aws_target.conf'
            install_aws_fixture_settings(root)
            numeric_settings(settings, {'daily_limit_usd': '1'})
            account = account_fixture_path(root)
            account.parent.mkdir(parents=True)
            _ = account.write_bytes(settings.read_bytes())
            book = ledger.CostLedger(root / 'aws')
            book.record_inventory(ledger.ResourceInventory(now - 3600, (), 'fixture', builder_removed=True))
            book.observe(ledger.InstanceObservation(now - 3600, 'terminated', 'fixture'))
            child = ScalerChild(__name__, answer_limit=lambda: ANSWER_LIMIT_SECONDS)
            awake, sending, release = threading.Event(), threading.Event(), threading.Event()
            sends: list[tuple[ledger.LimitEvent, bool, bool, bool, str]] = []
            senders: list[threading.Thread] = []

            def sender(*, target: Callable[[Path, float, Callable[[ledger.LimitEvent], bool]], None],
                       args: tuple[Path, float, Callable[[ledger.LimitEvent], bool]],
                       name: str, daemon: bool) -> threading.Thread:
                worker = threading.Thread(target=target, args=args, name=name, daemon=daemon)
                senders.append(worker)
                return worker

            def notify(event: ledger.LimitEvent) -> bool:
                sends.append((event, timers[-1].finished.is_set(), child.spending_child.lock.locked(),
                              awake.is_set(), threading.current_thread().name))
                sending.set()
                return release.wait(timeout=20)

            with (mock.patch.dict(os.environ, {
                    **config_environment(root), 'HOME': str(root), 'BUILD_TARGETS_STATE_DIR': str(root)}),
                  mock.patch.object(time, 'time', return_value=midnight),
                  mock.patch.object(threading, 'Timer', side_effect=track_timer),
                  mock.patch.object(ledger, 'Thread', side_effect=sender),
                  ThreadPoolExecutor(max_workers=1) as reloader,
                  mock.patch.object(ledger, 'send_limit_event', side_effect=notify)):
                try:
                    self.assertEqual(child.spending((), now, lambda: None).result(timeout=10), placement.AllowedHost())
                    with book.transaction() as state:
                        state.gate_reservations.append(ledger.GateReservation('open', now - 3600, now + 3600,
                            Decimal(2), Decimal(0), instance_type='c7a.4xlarge'))
                    answer = child.spending((), now, awake.set)
                    self.assertTrue(sending.wait(timeout=10))
                    self.assertTrue(answer.done())
                    self.assertEqual(answer.result(), placement.TemporaryExclusion('daily_limit'))
                    event, = book.read_snapshot().events
                    self.assertIs(event.delivery, ledger.DeliveryState.PENDING)
                    with book.transaction() as state:
                        state.gate_reservations.clear()
                    self.assertEqual(child.spending((), now, lambda: None).result(timeout=10), placement.AllowedHost())
                    reloader.submit(child.close).result(timeout=5)
                finally:
                    release.set()
                    child.close()
                    for worker in senders:
                        worker.join(timeout=5)
                        self.assertFalse(worker.is_alive())

            (notice, deadline_cancelled, child_lock_held, woke_before_send, thread_name), = sends
            self.assertEqual((notice.event_id, notice.at), ('daily:2026-01-15', now))
            self.assertTrue(deadline_cancelled)
            self.assertFalse(child_lock_held)
            self.assertTrue(woke_before_send)
            self.assertEqual(thread_name, 'aws-limit-notices')
            event, = book.read_snapshot().events
            self.assertEqual(event.event_id, notice.event_id)
            self.assertIs(event.delivery, ledger.DeliveryState.DELIVERED)

    def test_queue_spending_holds_both_locks_while_a_peer_waits_to_publish_spot_prices(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest import mock

        from scripts.aws_target import ledger
        from scripts.aws_target.ledger_test_support import account_fixture_path, install_aws_fixture_settings
        from scripts.build_queue.scaler_reading import aws_gate_spending
        from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive
        from scripts.lint.memory_test_support import config_environment

        now = 1768471200
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / 'aws_target.conf'
            install_aws_fixture_settings(root)
            account = account_fixture_path(root)
            account.parent.mkdir(parents=True)
            _ = account.write_bytes(settings.read_bytes())
            source = ledger.CostLedger(root / 'source')
            source.record_inventory(ledger.ResourceInventory(now, (), 'fixture', builder_removed=True))
            source.observe(ledger.InstanceObservation(now, 'terminated', 'fixture'))
            aws = root / 'aws'
            reader = ledger.GateSpendingReader(aws)
            read = reader.read_snapshot
            check = reader.gate_booking_refusal
            release_writer, checked_locks, published = threading.Event(), threading.Event(), threading.Event()
            locks = (aws / 'cost-ledger.lock', aws / ledger.LAUNCH_JOURNAL_LOCK)
            held = (LockAvailability.HELD, LockAvailability.HELD)

            def write_spot() -> tuple[LockAvailability, ...]:
                self.assertTrue(release_writer.wait(timeout=5))
                available = tuple(probe_existing_exclusive(path) for path in locks)
                checked_locks.set()
                ledger.publish_spot_snapshot(aws, '{}\n')
                published.set()
                return available

            def read_with_peer() -> ledger.GateSpendingSnapshot:
                snapshot = read()
                release_writer.set()
                self.assertTrue(checked_locks.wait(timeout=5))
                return snapshot

            def check_with_peer(snapshot: ledger.GateSpendingSnapshot, settings_path: Path,
                                request: ledger.GateReservation, *, ledger_locked: bool = False,
                                added: tuple[ledger.GateReservation, ...] | None = None) -> str:
                self.assertEqual(tuple(probe_existing_exclusive(path) for path in locks), held)
                self.assertFalse(published.is_set())
                return check(snapshot, settings_path, request, ledger_locked=ledger_locked, added=added)

            with mock.patch.dict(os.environ, {**config_environment(root), 'HOME': str(root)}):
                source.stage_gate_start(aws, settings, now)
                ledger.publish_spot_snapshot(aws, '{}')
                with (mock.patch.object(reader, 'read_snapshot', read_with_peer),
                      mock.patch.object(reader, 'gate_booking_refusal', check_with_peer),
                      ThreadPoolExecutor(max_workers=1) as executor):
                    peer = executor.submit(write_spot)
                    self.assertEqual(aws_gate_spending((), now, spending_reader=reader), placement.AllowedHost())
                    self.assertEqual(peer.result(timeout=5), held)
                self.assertEqual((aws / 'spot-prices.json').read_text(), '{}\n')

    def test_a_hana_step_needs_room_for_its_own_booking(self) -> None:
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest import mock

        from scripts.aws_target import ledger
        from scripts.aws_target.ledger_test_support import account_fixture_path, install_aws_fixture_settings, numeric_settings
        from scripts.build_queue.scaler_reading import aws_gate_spending
        from scripts.lint.memory_test_support import config_environment

        now = 1768471200
        # A gate books 0.8 USD an hour for 20 minutes. A Hana step books 0.25 USD an hour for 157 minutes.
        for daily_limit, hana in (('0.5', placement.TemporaryExclusion('daily_limit')), ('10', placement.AllowedHost())):
            with self.subTest(daily_limit=daily_limit), TemporaryDirectory() as directory:
                root = Path(directory)
                settings = root / 'aws_target.conf'
                install_aws_fixture_settings(root)
                numeric_settings(settings, {'daily_limit_usd': daily_limit})
                account = account_fixture_path(root)
                account.parent.mkdir(parents=True)
                _ = account.write_bytes(settings.read_bytes())
                book = ledger.CostLedger(root / 'aws')
                book.record_inventory(ledger.ResourceInventory(now - 3600, (), 'fixture', builder_removed=True))
                book.observe(ledger.InstanceObservation(now - 3600, 'terminated', 'fixture'))
                with mock.patch.dict(os.environ, {
                        **config_environment(root), 'HOME': str(root), 'BUILD_TARGETS_STATE_DIR': str(root)}):
                    self.assertEqual(aws_gate_spending((), now), placement.AllowedHost())
                    self.assertEqual(aws_gate_spending((), now, run=placement.SpendingRun.HANA), hana)

    def test_a_cost_file_change_during_the_check_gives_no_answer_and_keeps_the_limit(self) -> None:
        import os
        from decimal import Decimal
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest import mock

        from scripts.aws_target import ledger
        from scripts.aws_target.ledger_test_support import account_fixture_path, install_aws_fixture_settings, numeric_settings
        from scripts.build_queue.scaler_reading import aws_gate_spending
        from scripts.buildlog import store
        from scripts.lint.memory_test_support import config_environment

        now = 1768471200
        changed = placement.EvidenceNeeded('Cost files changed during the spending check')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / 'aws_target.conf'
            install_aws_fixture_settings(root)
            numeric_settings(settings, {'daily_limit_usd': '1'})
            account = account_fixture_path(root)
            account.parent.mkdir(parents=True)
            _ = account.write_bytes(settings.read_bytes())
            book = ledger.CostLedger(root / 'aws')
            book.record_inventory(ledger.ResourceInventory(now - 3600, (), 'fixture', builder_removed=True))
            book.observe(ledger.InstanceObservation(now - 3600, 'terminated', 'fixture'))
            reader = ledger.GateSpendingReader(book.directory)
            check = ledger.GateSpendingReader.gate_booking_refusal
            writes: list[int] = []

            def write_during_check(self: ledger.GateSpendingReader, snapshot: ledger.GateSpendingSnapshot,
                                   settings_path: Path, request: ledger.GateReservation, *,
                                   ledger_locked: bool = False,
                                   added: tuple[ledger.GateReservation, ...] | None = None) -> str:
                # Append a launch row without the journal lock to exercise the version guard.
                store.append_line(book.launch_history_path, {'time': now, 'attempt': f'other-{len(writes)}'})
                writes.append(now)
                return check(self, snapshot, settings_path, request, ledger_locked=ledger_locked, added=added)

            with mock.patch.dict(os.environ, {
                    **config_environment(root), 'HOME': str(root), 'BUILD_TARGETS_STATE_DIR': str(root)}):
                with mock.patch.object(ledger.GateSpendingReader, 'gate_booking_refusal', write_during_check):
                    for _ in range(3):
                        self.assertEqual(aws_gate_spending((), now, spending_reader=reader), changed)
                    self.assertEqual(aws_gate_spending((), now), changed)
                self.assertEqual(len(writes), 4)
                self.assertEqual(aws_gate_spending((), now, spending_reader=reader), placement.AllowedHost())
                with book.transaction() as state:
                    state.gate_reservations.append(ledger.GateReservation('open', now, now + 3600,
                        Decimal(2), Decimal(0), instance_type='c7a.4xlarge'))
                # A change during a check over the limit gives no answer, never an allowed AWS gate.
                with mock.patch.object(ledger.GateSpendingReader, 'gate_booking_refusal', write_during_check):
                    self.assertEqual(aws_gate_spending((), now, spending_reader=reader), changed)
                self.assertEqual(aws_gate_spending((), now, spending_reader=reader),
                                 placement.TemporaryExclusion('daily_limit'))

    def test_status_reads_answer_in_time_while_the_aws_reading_runs(self) -> None:
        from scripts.build_queue import admission_client as client
        from scripts.build_queue.admission_test_support import AdmissionFixture

        child = ScalerChild(__name__, answer_limit=lambda: ANSWER_LIMIT_SECONDS)
        stop = threading.Event()
        readings: list[placement.AllowedHost | placement.TemporaryExclusion | placement.EvidenceNeeded] = []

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

    def test_an_aws_reading_stuck_in_the_pipe_read_does_not_block_the_service_close(self) -> None:
        from scripts.build_queue.admission_test_support import AdmissionFixture

        child = ScalerChild(__name__, answer_limit=lambda: ANSWER_LIMIT_SECONDS)
        failures: list[ScalerReadingFailed] = []

        def read_stuck() -> None:
            try:
                # The fake provider never answers a run outside the daily limit.
                _ = child.read(SuiteMode.GATE, OutsideDailyLimit("nate: test"))
            except ScalerReadingFailed as error:
                failures.append(error)

        with AdmissionFixture() as fixture:
            fixture.server.scaler_reader = child
            reader = threading.Thread(target=read_stuck, name="placement-evidence-aws", daemon=True)
            reader.start()
            deadline = time.monotonic() + READING_CPU_SECONDS * 10
            while child.availability.process is None or not child.availability.lock.locked():
                self.assertLess(time.monotonic(), deadline, "the AWS reading did not start")
                time.sleep(0.01)
            process = child.availability.process
            started = time.monotonic()
            fixture.server.close()
            seconds = time.monotonic() - started
            reader.join(timeout=READING_CPU_SECONDS * 10)
        self.assertLess(seconds, READING_CPU_SECONDS * 10)
        self.assertFalse(reader.is_alive())
        self.assertIsNotNone(process.poll())
        self.assertEqual(len(failures), 1)


if __name__ == "__main__":
    _ = unittest.main()
