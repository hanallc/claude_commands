"""Test the small wait program of an AWS gate controller (List 2697).

Each run here is one real process that replaces its program two times: controller, wait program, controller.
"""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from decimal import Decimal
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from typing import cast, override
import unittest
from unittest import mock

from scripts.aws_target import cloud_gate, gate_wait, gate_wait_test_support as fixture, ledger, s3_presign
from scripts.aws_target.aws_cli import AwsCli
from scripts.aws_target.box_log import BoxPage
from scripts.aws_target.cloud_gate_test_support import (FakeGateAws, FixtureArtifacts, fixture_deployment, fixture_pack, fixture_request,
    fixture_result)
from scripts.aws_target.controller_lock import LEDGER_MIGRATION_PENDING
from scripts.aws_target.ledger_test_support import CostFixture, numeric_settings, override_fixture_settings
from scripts.build_queue import remote_use
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.file_lock import LockAvailability, probe_existing_exclusive
from scripts.lib.process_start import Started, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

REPOSITORY = Path(__file__).resolve().parents[2]
WAIT_MEMORY_LIMIT_KB = 30 * 1024


class GateWaitTests(CostFixture):
    folder: Path = Path()
    result: str = ''
    book: ledger.CostLedger = ledger.CostLedger(Path())

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            'BUILDLOG_DIR': str(self.root / 'buildlog'), 'XDG_STATE_HOME': str(self.root / 'state-home'),
            'BUILD_TARGETS_STATE_DIR': str(self.root / 'build-targets'), fixture.FOLDER_ENV: str(self.root)})))
        override_fixture_settings(self.root / 'gate.conf', 'gate_time_limit_factor=2\nwhole_machine_jobs_per_cpu=1.0')
        override_fixture_settings(self.root / 'cloud_gate.conf',
            'machines=m7a.8xlarge cpu 32\nattempt_allowance_usd=0.02\nlaunch_reply_tries=2\n')
        numeric_settings(self.root / 'cloud_gate.conf', {'result_poll_s': '0.05'})
        override_fixture_settings(self.root / 'cloud_gate.conf', 'instance_check_s=2')
        now = time.time()
        self.book = ledger.CostLedger(self.state)
        self.book.record_inventory(ledger.ResourceInventory(int(now) - 1,
            (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        self.book.observe(ledger.InstanceObservation(int(now) - 1, 'stopped', 'fixture'))
        self.folder = self.root / 'attempt'
        self.folder.mkdir()
        _ = (self.folder / 'source.bundle').write_bytes(b'private bundle')
        _ = fixture_pack(self.state)
        cloud_gate.save(self.folder / 'request.json', fixture_request(now))
        cloud_gate.save(self.folder / 'deployment.json', fixture_deployment())
        self.result = json.dumps(fixture_result(now))

    def controller_arguments(self, operation: str) -> list[str]:
        return [sys.executable, '-m', fixture.MODULE, operation, str(self.folder), '--directory', str(self.state),
                '--sidecar', str(self.folder / 'reservation.cgroup'), '--settings', str(self.settings)]

    @contextmanager
    def controller(self, plan: fixture.Plan) -> Generator[tuple[subprocess.Popen[str], int]]:
        """Start one controller. Give its process and the read end of its status pipe."""
        fixture.write_plan(self.root, plan)
        reader, writer = os.pipe()
        with subprocess.Popen([*self.controller_arguments('--worker'), str(writer)], cwd=REPOSITORY, pass_fds=(writer,),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
            os.close(writer)
            try:
                yield process, reader
            finally:
                process.kill()
                os.close(reader)

    def finished(self, plan: fixture.Plan) -> tuple[int, bytes, str]:
        """Run one controller to its end. Return its exit code, its status bytes and its output."""
        with self.controller(plan) as (process, reader):
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            return process.returncode, os.read(reader, 8), output

    def parts(self) -> list[str]:
        """Name each program that called AWS, in order, without the repeats."""
        parts: list[str] = []
        for call in fixture.read_calls(self.root):
            if parts[-1:] != [call.part]:
                parts.append(call.part)
        return parts

    def reservation(self) -> ledger.GateReservation:
        reservation, = self.book.read_snapshot().gate_reservations
        return reservation

    def booking(self) -> object:
        return self.reservation().state

    def instance_checks(self, part: fixture.Part) -> int:
        return sum((call.part, call.operation) == (part, 'describe-instances') for call in fixture.read_calls(self.root))

    def assert_complete(self, run: tuple[int, bytes, str]) -> None:
        code, status, output = run
        self.assertEqual((code, status), (0, b'\0'), output)
        self.assertEqual(cloud_gate.read(self.folder / 'outcome.json')['status'], 'complete', output)
        self.assertEqual(cloud_gate.read(self.folder / cloud_gate.RESULT_FILE), json.loads(self.result))
        self.assertIsInstance(self.booking(), ledger.GateTerminated)

    def wait_for_part(self, process: subprocess.Popen[str], part: str) -> None:
        wait_until(lambda: part in self.parts() or process.poll() is not None, self.root, TEST_HANG_GUARD_SECS / 2,
                   watch_writes=True)
        if process.poll() is not None:
            self.fail(process.communicate()[0])

    def test_one_process_keeps_its_start_time_and_locks_in_each_program(self) -> None:
        with self.controller(fixture.Plan()) as (process, reader):
            started = process_start(process.pid)
            self.assertIsInstance(started, Started)
            self.wait_for_part(process, 'wait')
            self.assertEqual(process_start(process.pid), started)
            # The wait program holds both locks of the controller.
            self.assertEqual(probe_existing_exclusive(self.folder / 'controller.lock'), LockAvailability.HELD)
            self.assertIsInstance(self.booking(), ledger.GateRunning)
            fixture.write_plan(self.root, fixture.Plan(result=self.result))
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assert_complete((process.returncode, os.read(reader, 8), output))
        self.assertEqual(self.parts(), ['start', 'wait', 'end'])
        calls = fixture.read_calls(self.root)
        self.assertEqual({call.pid for call in calls}, {process.pid})
        self.assertEqual(sum(call.operation == 'run-instances' for call in calls), 1)
        self.assertEqual(probe_existing_exclusive(self.folder / 'controller.lock'), LockAvailability.AVAILABLE)

    def test_the_ledger_keeps_the_first_time_that_the_box_ran(self) -> None:
        with self.controller(fixture.Plan(state='pending')) as (process, reader):
            wait_until(lambda: self.instance_checks('start') > 1, self.root, TEST_HANG_GUARD_SECS / 2, watch_writes=True)
            self.assertIsNone(self.reservation().running_started_at)
            # The controller does not hand over a box that did not run yet.
            self.assertEqual(self.parts(), ['start'])
            fixture.write_plan(self.root, fixture.Plan())
            self.wait_for_part(process, 'wait')
            started_at = self.reservation().running_started_at
            self.assertIsNotNone(started_at)
            # The wait program checks the box again at a later second.
            wait_until(lambda: self.instance_checks('wait') > 1, self.root, TEST_HANG_GUARD_SECS / 2, watch_writes=True)
            fixture.write_plan(self.root, fixture.Plan(result=self.result))
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assert_complete((process.returncode, os.read(reader, 8), output))
        self.assertEqual(self.reservation().running_started_at, started_at)

    def test_a_migration_that_starts_during_the_wait_waits_for_the_end(self) -> None:
        with self.controller(fixture.Plan()) as (process, reader):
            self.wait_for_part(process, 'wait')
            # The marker of a migration refuses each new writer. The resumed controller is not a new writer.
            marker = self.state / LEDGER_MIGRATION_PENDING
            marker.touch()
            fixture.write_plan(self.root, fixture.Plan(result=self.result))
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            marker.unlink()
            self.assert_complete((process.returncode, os.read(reader, 8), output))

    def test_a_result_before_the_wait_starts_ends_the_run(self) -> None:
        self.assert_complete(self.finished(fixture.Plan(result=self.result, result_at='start exec')))
        self.assertEqual(self.parts(), ['start', 'wait', 'end'])

    def test_a_result_at_the_first_read_starts_no_wait(self) -> None:
        self.assert_complete(self.finished(fixture.Plan(result=self.result)))
        self.assertEqual(self.parts(), ['start'])
        self.assertFalse((self.folder / gate_wait.RECORD_FILE).exists())

    def assert_a_stop_ends_the_box(self, point: fixture.Point, result_at: fixture.Point = 'end') -> None:
        """The process ends by the signal. The cleanup of the run unit then ends the box and closes its booking."""
        code, status, output = self.finished(fixture.Plan(result=self.result, result_at=result_at, stop_at=point))
        self.assertEqual((code, status), (-signal.SIGTERM, b''), output)
        self.assertFalse((self.root / 'terminated').exists())
        self.assertIsInstance(self.booking(), ledger.GateRunning)
        self.assertIsNotNone(self.reservation().running_started_at)
        # systemd runs this command as ExecStopPost of the run unit.
        cleanup = subprocess.run(self.controller_arguments('--cleanup'), cwd=REPOSITORY, capture_output=True, text=True,
                                 check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(cleanup.returncode, 0, cleanup.stderr)
        self.assertTrue((self.root / 'terminated').exists())
        self.assertIsInstance(self.booking(), ledger.GateTerminated)

    def test_a_stop_of_the_first_controller_ends_the_box(self) -> None:
        self.assert_a_stop_ends_the_box('start')

    def test_a_stop_during_the_change_to_the_wait_program_ends_the_box(self) -> None:
        self.assert_a_stop_ends_the_box('start exec')
        self.assertEqual(self.parts(), ['start', 'cleanup'])

    def test_a_stop_of_the_wait_program_ends_the_box(self) -> None:
        self.assert_a_stop_ends_the_box('wait')

    def test_a_stop_during_the_change_to_the_last_controller_ends_the_box(self) -> None:
        self.assert_a_stop_ends_the_box('wait exec', 'start exec')
        self.assertEqual(self.parts(), ['start', 'wait', 'cleanup'])

    def test_a_stop_of_the_last_controller_ends_the_box(self) -> None:
        self.assert_a_stop_ends_the_box('end', 'start exec')
        self.assertEqual(self.parts(), ['start', 'wait', 'end', 'cleanup'])

    def test_a_lost_box_returns_to_the_controller(self) -> None:
        with self.controller(fixture.Plan()) as (process, reader):
            self.wait_for_part(process, 'wait')
            fixture.write_plan(self.root, fixture.Plan(state='terminated'))
            output, _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual((process.returncode, os.read(reader, 8)), (0, b'\0'), output)
        self.assertEqual(self.parts(), ['start', 'wait', 'end'])
        self.assertEqual(cloud_gate.read(self.folder / 'outcome.json')['status'], 'machine-lost')
        self.assertIsInstance(self.booking(), ledger.GateTerminated)

    def test_an_s3_refusal_returns_to_the_controller(self) -> None:
        run = self.finished(fixture.Plan(result=self.result, result_at='wait exec', s3_error='AccessDenied: fixture'))
        self.assert_complete(run)
        self.assertIn('Cloud gate wait: the controller continues after this S3 failure: AccessDenied: fixture', run[2])

    def assert_the_controller_adopts_the_box(self, damage_record_at: fixture.Point) -> None:
        run = self.finished(fixture.Plan(result=self.result, result_at='start exec', damage_record_at=damage_record_at))
        self.assert_complete(run)
        self.assertIn('Cloud gate wait: the saved wait is not readable', run[2])
        self.assertEqual(sum(call.operation == 'run-instances' for call in fixture.read_calls(self.root)), 1)

    def test_an_unreadable_record_lets_the_last_controller_adopt_the_box(self) -> None:
        self.assert_the_controller_adopts_the_box('wait exec')
        self.assertEqual(self.parts(), ['start', 'wait', 'end'])

    def test_a_wait_program_that_cannot_read_its_record_starts_the_controller(self) -> None:
        self.assert_the_controller_adopts_the_box('start exec')
        self.assertEqual(self.parts(), ['start', 'end'])

    def test_a_refused_exec_keeps_the_wait_in_the_controller(self) -> None:
        run = self.finished(fixture.Plan(result=self.result, result_at='start exec', refuse_exec_at='start exec'))
        self.assert_complete(run)
        self.assertIn('Cloud gate wait: the small program did not start (fixture exec refusal)', run[2])
        self.assertEqual(self.parts(), ['start'])

    def test_a_paired_trial_keeps_the_wait_in_its_worker(self) -> None:
        class Paused(BaseException):
            pass

        fake = FakeGateAws()
        fake.has_result = False
        request = {**cloud_gate.read(self.folder / 'request.json'), 'task': 'paired', 'rounds': 1, 'module': 'fixture/test_ok.py',
                   'base': {'commit': 'base', 'tree': 'base-tree'}, 'changed': {'commit': 'commit', 'tree': 'tree'}}
        with mock.patch.object(s3_presign, 'Reader', FixtureArtifacts):
            worker = cloud_gate.GateWorker(AwsCli('build-scaler', 'fixture-region', 1, execute=fake), self.book, self.settings,
                self.folder / 'reservation.cgroup', pause=mock.Mock(side_effect=Paused), handoff=gate_wait.Handoff(1, ()))
        with (mock.patch.object(gate_wait, 'replace_program', side_effect=AssertionError('The worker started the wait program')),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()), self.assertRaises(Paused)):
            _ = worker.execute(self.folder, request, fixture_deployment())
        self.assertEqual(len(fake.launches), 1)


class WaitProgramTests(unittest.TestCase):
    def test_the_wait_program_reads_the_credentials_and_the_box_state(self) -> None:
        fake = FakeGateAws()
        fake.state = 'terminated'
        now = time.time()
        watch = gate_wait.BoxWatch(instance='i-fixture', region='fixture-box-region', zone='a', bucket='fixture-bucket',
                                   unreachable_wait_s=60, next_instance_check=0, last_answer=time.monotonic())
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            page = BoxPage(str(folder / 'reservation.cgroup'), 32, watch.region, watch.zone, remote_use.NoSpotRetry(), 0)
            record = gate_wait.WaitRecord(1, '1', 'attempt', now + 600, 0, 'build-scaler', 'fixture-region', 1, watch, page,
                                          (), 0, '')
            with mock.patch.object(gate_wait, 'AwsCli', partial(AwsCli, execute=fake)):
                box = gate_wait.BoxWait(folder, record)
                self.assertEqual(box.credentials(), s3_presign.SigningKey('fixture-access', 'fixture-secret', 'fixture-token'))
                self.assertTrue(box.controller_needed())
        self.assertEqual([(call.service, call.operation) for call in box.calls],
                         [('configure', 'export-credentials'), ('ec2', 'describe-instances')])

    def test_the_wait_program_loads_no_ledger_and_stays_small(self) -> None:
        program = ('import json, os, sys; import scripts.aws_target.gate_wait; loaded = sorted(sys.modules); '
                   + 'from scripts.lib import module_budget; memory = module_budget.process_memory(os.getpid()); '
                   + 'print(json.dumps([loaded, memory.pss_kb + memory.swap_kb]))')
        reply = subprocess.run([sys.executable, '-c', program], cwd=REPOSITORY, capture_output=True, text=True, check=True,
                               timeout=TEST_HANG_GUARD_SECS)
        loaded, memory_kb = cast(tuple[list[str], int], tuple(cast(list[object], json.loads(reply.stdout))))
        self.assertEqual({'scripts.aws_target.ledger', 'scripts.aws_target.cloud_gate', 'scripts.aws_target.gate_box',
                          'sqlite3', 'decimal'} & set(loaded), set())
        self.assertLess(memory_kb, WAIT_MEMORY_LIMIT_KB)


if __name__ == '__main__':
    _ = unittest.main()
